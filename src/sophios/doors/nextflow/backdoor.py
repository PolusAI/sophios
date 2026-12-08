"""Nextflow DSL2 (v26+) back door with 64-bit exact codecs, capability audit, and service form."""
from collections.abc import Mapping
from dataclasses import dataclass
import json
import math
import re
from typing import Any, assert_never

from sophios import diagnostics
from sophios.doors.protocols import Artifact, Lowered, Refused, TargetReport, sanitize_ident
from sophios.kernel import abt, statics, types
from .audit import (
    OPAQUE_PROC_RE,
    OPAQUE_WF_RE,
    any_container,
    audit_workflow,
    find_service_output_folders,
    writable_output_dir_ports,
)
from .codec import (
    GROOVY_RUNTIME_HELPERS,
    NF_MAX_SAFE_INT,
    NfIntOverflowError,
    check_nf_type,
    decode_nextflow,
    dumps_nextflow_params,
    encode_nextflow,
    nf_diag,
    type_spec,
)

__all__ = [
    "NF_ENGINE_CONFIG",
    "NF_MAX_SAFE_INT",
    "NF_OUTPUT_MARKER",
    "NEXTFLOW_CONFIG",
    "NEXTFLOW_PARAMS",
    "NEXTFLOW_SCRIPT",
    "NextflowBackdoor",
    "NfIntOverflowError",
    "ServiceBundle",
    "decode_nextflow",
    "dumps_nextflow_params",
    "encode_nextflow",
    "find_service_output_folders",
    "groovy_single_quote",
    "writable_output_dir_ports",
]

NEXTFLOW_SCRIPT = "workflow.nf"
NEXTFLOW_CONFIG = "nextflow.config"
NEXTFLOW_PARAMS = "nextflow_params.json"
NF_OUTPUT_MARKER = "sophios-output"
NF_ENGINE_CONFIG = ("docker", "singularity")


def groovy_single_quote(text: str) -> str:
    """Format `text` as a single-quoted Groovy literal without GString interpolation."""
    escaped = (
        text.replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f"'{escaped}'"


_NF_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NF_RESERVED = frozenset({
    "abstract", "as", "assert", "boolean", "break", "byte", "case", "catch", "char", "class", "const",
    "continue", "def", "default", "do", "double", "else", "emit", "enum", "extends", "false", "final",
    "finally", "float", "for", "goto", "if", "implements", "import", "in", "input", "instanceof", "int",
    "interface", "long", "main", "native", "new", "null", "output", "package", "path", "private",
    "process", "protected", "public", "publish", "return", "script", "short", "static", "strictfp",
    "stub", "super", "switch", "synchronized", "take", "this", "throw", "throws", "trait", "transient",
    "true", "try", "tuple", "val", "void", "volatile", "when", "while", "workflow",
})
_GROOVY_ESCAPES = {
    ord("\\"): "\\\\",
    ord('"'): '\\"',
    ord("$"): "\\$",
    ord("\n"): "\\n",
    ord("\r"): "\\r",
    ord("\t"): "\\t",
    ord("\b"): "\\b",
    ord("\f"): "\\f",
}
_NF_PARSER_MSG = "Sophios-generated Nextflow needs the v2 script parser: unset NXF_SYNTAX_PARSER or set it to v2"
_NF_STUB_MSG = "Sophios-generated Nextflow does not support dry runs (-stub-run)"
_NF_ENTRYPOINT_READ = (
    "__sophios_entrypoint=(); while IFS= read -r -d '' _ep_w; do "
    '__sophios_entrypoint+=("$_ep_w"); done < .sophios_entrypoint'
)
_NF_RUNSCRIPT_READ = (
    "export SINGULARITY_NO_EVAL=1; __sophios_entrypoint=(); "
    "if [ -x /.singularity.d/runscript ]; then __sophios_entrypoint=(/.singularity.d/runscript); fi"
)


@dataclass(frozen=True, slots=True)
class ServiceBundle:
    """Single-file Nextflow service pipeline, parameter JSON, and writable output folder names."""

    script: str
    params: dict[str, Any]
    output_folders: frozenset[str]


def _is_valid_nf_output_name(name: str) -> bool:
    return bool(_NF_IDENT_RE.fullmatch(name)) and name not in _NF_RESERVED


def _g_str(text: str) -> str:
    escaped = "".join(
        _GROOVY_ESCAPES.get(ord(ch), f"\\u{ord(ch):04x}" if ord(ch) < 32 else ch)
        for ch in text
    )
    return f'"{escaped}"'


def _g_lit(obj: Any) -> str:
    if obj is None:
        return "null"
    if isinstance(obj, bool):
        return "true" if obj else "false"
    if isinstance(obj, int):
        return f"{obj}L"
    if isinstance(obj, float):
        return f"Double.valueOf({repr(obj)}d)"
    if isinstance(obj, str):
        return _g_str(obj)
    if isinstance(obj, (list, tuple)):
        return "[" + ", ".join(_g_lit(x) for x in obj) + "]"
    if isinstance(obj, Mapping):
        if not obj:
            return "[:]"
        return "[" + ", ".join(f"{_g_lit(str(k))}: {_g_lit(v)}" for k, v in obj.items()) + "]"
    raise TypeError(f"Unsupported Groovy literal object: {obj!r}")


def _val_groovy(val: abt.Val, typ: types.Type | None = None) -> str:
    match val:
        case abt.BoolVal(b):
            return "true" if b else "false"
        case abt.IntVal(n):
            return f"Long.valueOf({n}L)"
        case abt.FloatVal(f):
            return f"Double.valueOf({repr(f)}d)"
        case abt.StringVal(s):
            return _g_str(s)
        case abt.FileVal(loc, bn, _, fmt, enc, comps):
            c_expr = "[" + ", ".join(f"[{_g_str(sfx)}, {_val_groovy(cf)}]" for sfx, cf in comps) + "]"
            bname = bn or loc.rstrip("/").rsplit("/", 1)[-1]
            return (
                f"['__kind__': 'File', 'path': {_g_str(loc)}, 'basename': {_g_str(bname)}, "
                f"'fmt': {_g_lit(fmt)}, 'enc': {_g_lit(enc)}, 'companions': {c_expr}]"
            )
        case abt.DirVal(loc, _, fmt):
            trimmed = loc.rstrip("/") or loc
            bname = trimmed.rsplit("/", 1)[-1]
            return (
                f"['__kind__': 'Directory', 'path': {_g_str(loc)}, "
                f"'basename': {_g_str(bname)}, 'fmt': {_g_lit(fmt)}]"
            )
        case abt.ListVal(items):
            elem_t = typ.elem if isinstance(typ, types.ListT) else None
            return "[" + ", ".join(_val_groovy(it, elem_t) for it in items) + "]"
        case abt.MapVal(items):
            vt = typ.value if isinstance(typ, types.MapT) else None
            entries = "[:]" if not items else "[" + \
                ", ".join(f"{_g_str(k)}: {_val_groovy(v, vt)}" for k, v in items) + "]"
            return f"['__kind__': 'Map', 'entries': {entries}]"
        case abt.RecordVal(items):
            tmap = dict(typ.items) if isinstance(typ, types.RecordT) else {}
            fields = "[:]" if not items else "[" + \
                ", ".join(f"{_g_str(k)}: {_val_groovy(v, tmap.get(k))}" for k, v in items) + "]"
            return f"['__kind__': 'Record', 'fields': {fields}]"
        case abt.InjVal(lbl, payload):
            arm_t = typ.arms.get(lbl) if isinstance(typ, types.SumT) else None
            return f"['__tag__': {_g_str(lbl)}, '__val__': {_val_groovy(payload, arm_t)}]"
        case abt.DynVal(payload):
            pt = abt.runtime_val_type(payload)
            return f"['__kind__': 'Dyn', 'spec': {_g_lit(type_spec(pt))}, '__val__': {_val_groovy(payload, pt)}]"
        case _:
            assert_never(val)


def _tmpl_spec(tmpl: abt.Template) -> list[Any]:
    return [[p.port, p.field] if isinstance(p, abt.PortRef) else p for p in tmpl]


def _word_spec(word: abt.Word) -> dict[str, Any]:
    match word:
        case abt.LitWord(text):
            return {"k": "Lit", "t": text}
        case abt.HoleWord(ref):
            return {"k": "Hole", "p": ref.port, "f": ref.field}
        case abt.JoinWord(parts):
            return {"k": "Join", "parts": [_word_spec(p) for p in parts]}
        case abt.FlagWord(src, words):
            return {"k": "Flag", "p": src.port, "f": src.field, "ws": [_word_spec(w) for w in words]}
        case abt.OptWord(src, binder, words):
            return {"k": "Opt", "p": src.port, "f": src.field, "b": binder, "ws": [_word_spec(w) for w in words]}
        case abt.RepeatWord(src, binder, words):
            return {"k": "Rep", "p": src.port, "f": src.field, "b": binder, "ws": [_word_spec(w) for w in words]}
        case _:
            assert_never(word)


def _render_pred_groovy(pred: abt.Pred, var_map: Mapping[str, str]) -> str:
    match pred:
        case abt.PLit(val, of):
            lt = of if of is not None else abt.runtime_val_type(val)
            return f"_nf_typed({_val_groovy(val, lt)}, {_g_lit(type_spec(lt))})"
        case abt.PVar(name):
            return var_map[name]
        case abt.PField(target, fld):
            return f"({_render_pred_groovy(target, var_map)}.fields[{_g_str(fld)}])"
        case abt.PIndex(target, idx):
            return f"_nf_index({_render_pred_groovy(target, var_map)}, {_render_pred_groovy(idx, var_map)})"
        case abt.PIsTag(target, lbl):
            return f"({_render_pred_groovy(target, var_map)}.__tag__ == {_g_str(lbl)})"
        case abt.PNot(op):
            return f"(!({_render_pred_groovy(op, var_map)}))"
        case abt.PAnd(l, r):
            return f"({_render_pred_groovy(l, var_map)} && {_render_pred_groovy(r, var_map)})"
        case abt.POr(l, r):
            return f"({_render_pred_groovy(l, var_map)} || {_render_pred_groovy(r, var_map)})"
        case abt.PCmp(op, l, r):
            return f"_nf_cmp({_g_str(op)}, {_render_pred_groovy(l, var_map)}, {_render_pred_groovy(r, var_map)})"
        case _:
            assert_never(pred)


class _NfEmitter:
    """Stateful Nextflow DSL2 compiler emitting self-contained `workflow.nf`."""

    def __init__(self, *, engine: str = "docker", service: bool = False, record: bool = True) -> None:
        self._engine = engine
        self._service = service
        self._record = record
        self._counter = 0
        self._proc_seq = 0
        self._wf_seq = 0
        self._include_lines: list[str] = []
        self._proc_blocks: list[str] = []
        self._wf_blocks: list[str] = []
        self._extra_files: dict[str, str] = {}
        self._config_rules: list[str] = []
        self.process_names: dict[str, str] = {}
        self.process_containers: dict[str, str] = {}
        self._cur_step_label: str = ""
        self._notes: list[diagnostics.Diagnostic] = []

    def _fresh(self, prefix: str = "v") -> str:
        self._counter += 1
        return f"_{prefix}_{self._counter}"

    @staticmethod
    def _stage_specs(stages: tuple[abt.Stage, ...]) -> list[dict[str, Any]]:
        specs: list[dict[str, Any]] = []
        for st in stages:
            if isinstance(st, abt.StageInput):
                specs.append({"sk": "Input",
                              "port": st.port,
                              "as_name": _tmpl_spec(st.as_name),
                              "writable": st.writable})
            else:
                specs.append({"sk": "Text", "name": _tmpl_spec(st.name), "content": _tmpl_spec(st.content)})
        return specs

    @staticmethod
    def _out_specs(task: abt.ExecTask | abt.ScriptTask) -> tuple[list[dict[str, Any]], bool, bool]:
        stdout_tmpl: abt.Template = (
            task.stdout if isinstance(task, abt.ExecTask) and task.stdout is not None else ("stdout",)
        )
        stderr_tmpl: abt.Template = (
            task.stderr if isinstance(task, abt.ExecTask) and task.stderr is not None else ("stderr",)
        )
        specs: list[dict[str, Any]] = []
        needs_stdout = False
        needs_stderr = False
        for out in task.outputs:
            ts = type_spec(out.typ)
            match out.capture:
                case abt.StdoutCapture():
                    needs_stdout = True
                    specs.append({"name": out.name, "ck": "Stdout", "tmpl": _tmpl_spec(stdout_tmpl), "tspec": ts})
                case abt.StderrCapture():
                    needs_stderr = True
                    specs.append({"name": out.name, "ck": "Stderr", "tmpl": _tmpl_spec(stderr_tmpl), "tspec": ts})
                case abt.PathCapture(tmpl):
                    specs.append({"name": out.name, "ck": "Path", "tmpl": _tmpl_spec(tmpl), "tspec": ts})
                case abt.GlobCapture(tmpl):
                    specs.append({"name": out.name, "ck": "Glob", "tmpl": _tmpl_spec(tmpl), "tspec": ts})
                case abt.TextOfCapture(src):
                    if isinstance(src, abt.StdoutCapture):
                        needs_stdout = True
                        specs.append(
                            {"name": out.name, "ck": "TextOf", "tmpl": _tmpl_spec(stdout_tmpl), "tspec": ts}
                        )
                    elif isinstance(src, abt.StderrCapture):
                        needs_stderr = True
                        specs.append(
                            {"name": out.name, "ck": "TextOf", "tmpl": _tmpl_spec(stderr_tmpl), "tspec": ts}
                        )
                    else:
                        specs.append({"name": out.name, "ck": "TextOf", "tmpl": _tmpl_spec(src), "tspec": ts})
                case None:
                    raise AssertionError(f"Output {out.name!r} missing capture")
                case _:
                    assert_never(out.capture)
        return specs, needs_stdout, needs_stderr

    def _note_gpu_scheduler(self, task: abt.ExecTask | abt.ScriptTask) -> None:
        needs = task.needs
        if needs.gpu_runtime is None and needs.gpu_capability is None:
            return
        count = needs.gpus if needs.gpus is not None else 0
        noun = "GPU" if count == 1 else "GPUs"
        self._notes.append(
            diagnostics.Diagnostic(
                diagnostics.Severity.NOTE,
                diagnostics.Code.E303,
                (
                    f"Ignoring GPU runtime or capability on {task.name!r}: "
                    "Nextflow has nothing native to say about them. "
                    f"The process asks for {count} {noun} and does not check them."
                ),
                target="nextflow",
            )
        )

    def _emit_task(
        self, task: abt.ExecTask | abt.ScriptTask, tol_codes: frozenset[int]
    ) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
        self._note_gpu_scheduler(task)
        self._proc_seq += 1
        pname = f"PROC_{sanitize_ident(task.name)}_{self._proc_seq}"
        sh_fn = f"_nf_sh_{pname}"

        stage_specs = self._stage_specs(task.stage)
        out_specs, needs_out, needs_err = self._out_specs(task)
        env_specs = [[k, _tmpl_spec(v)] for k, v in task.needs.env]
        container = task.cmd.container if isinstance(task, abt.ExecTask) else task.container
        self.process_names[pname] = self._cur_step_label or task.name
        if container is not None:
            self.process_containers[pname] = container
        is_sing = self._engine == "singularity"
        is_ep = isinstance(task, abt.ExecTask) and isinstance(task.cmd, abt.Entrypoint)

        directives: list[str] = []
        if container is not None:
            directives.append(f"    container {_g_str(container)}")
            has_gpu = (task.needs.gpus or 0) > 0
            if is_sing:
                if has_gpu:
                    directives.append("    containerOptions '--nv'")
            elif is_ep:
                gpu_opt = " --gpus all" if has_gpu else ""
                directives.append(f"    containerOptions \"--entrypoint ''{gpu_opt}\"")
                q_img = "'" + container.replace("'", "'\"'\"'") + "'"
                ep_fmt = "'{{range .Config.Entrypoint}}{{.}}{{\"\\x00\"}}{{end}}'"
                bscript = (
                    f"docker image inspect {q_img} > /dev/null 2>&1 || docker pull -q {q_img} > /dev/null; "
                    f"docker image inspect --format {ep_fmt} {q_img} > .sophios_entrypoint"
                )
                directives.append(f"    beforeScript {_g_str(bscript)}")
            elif has_gpu:
                directives.append("    containerOptions '--gpus all'")
        if task.needs.cores is not None:
            directives.append(f"    cpus {task.needs.cores}")
        if task.needs.memory_bytes is not None:
            mb = max(1, math.ceil(task.needs.memory_bytes / (1024 * 1024)))
            directives.append(f'    memory "{mb} MB"')
        if task.needs.time_seconds is not None:
            directives.append(f'    time "{task.needs.time_seconds} s"')
        if (task.needs.gpus or 0) > 0:
            directives.append(f"    accelerator {task.needs.gpus}")

        port_specs = [[p.name, type_spec(p.typ)] for p in task.inputs]
        helper_lines = [
            f"def {sh_fn}(rawMeta, rawFiles, taskObj) {{",
            f"    def portSpecs = {_g_lit(port_specs)}",
            "    def shLines = ['#!/usr/bin/env bash', 'set -euo pipefail']",
            "    def env = _nf_rehydrate(rawMeta, rawFiles)",
            "    env = _nf_stage_companions(env, shLines, [0])",
            f"    def stageSpecs = {_g_lit(stage_specs)}",
            "    stageSpecs.each { st ->",
            "        if( st.sk == 'Input' ) {",
            "            def tgt = _nf_tmpl(st.as_name, env, taskObj)",
            "            def cur = env[st.port]",
            "            def srcPath = cur.path.toString()",
            "            def qt = _nf_sh(tgt)",
            "            shLines.add('if [ -e ' + qt + ' ] || [ -L ' + qt + ' ]; then echo StageInput_exists:' + qt + ' >&2; exit 1; fi')",
            "            shLines.add('mkdir -p \"$(dirname -- ' + qt + ')\"')",
            "            if( st.writable ) {",
            "                if( cur.missing )",
            "                    shLines.add('mkdir -p -- ' + qt)",
            "                else",
            "                    shLines.add('cp -RL -- ' + _nf_sh(srcPath) + ' ' + qt)",
            "            } else {",
            "                def linkSrc = srcPath.startsWith('/') ? _nf_sh(srcPath) : '\"$PWD\"/' + _nf_sh(srcPath)",
            "                shLines.add('ln -s -- ' + linkSrc + ' ' + qt)",
            "            }",
            "            env = env + [(st.port): (cur + ['path': tgt])]",
            "        } else {",
            "            def tgt = _nf_tmpl(st.name, env, taskObj)",
            "            def txt = _nf_tmpl(st.content, env, taskObj)",
            "            def qt = _nf_sh(tgt)",
            "            shLines.add('mkdir -p \"$(dirname -- ' + qt + ')\"')",
            "            shLines.add('printf \\'%s\\' ' + _nf_sh(txt) + ' > ' + qt)",
            "        }",
            "    }",
        ]
        if is_sing and container is not None:
            helper_lines.append("    shLines.add('export HOME=\"$PWD\"')")
        if env_specs:
            helper_lines.extend([
                f"    def envSpecs = {_g_lit(env_specs)}",
                "    envSpecs.each { pair ->",
                "        shLines.add('export ' + pair[0] + '=' + _nf_sh(_nf_tmpl(pair[1], env, taskObj)))",
                "    }",
            ])

        if isinstance(task, abt.ExecTask):
            words = (
                [_word_spec(task.cmd.program), *(_word_spec(a) for a in task.cmd.args)]
                if isinstance(task.cmd, abt.Command)
                else [_word_spec(a) for a in task.cmd.args]
            )
            helper_lines.append(f"    def wordSpecs = {_g_lit(words)}")
            helper_lines.append("    def argv = wordSpecs.collectMany { ws -> _nf_words(ws, env, taskObj) }")
            helper_lines.append("    def cmdStr = argv.collect { a -> _nf_sh(a) }.join(' ')")
            if is_ep:
                ep_read = _NF_RUNSCRIPT_READ if is_sing else _NF_ENTRYPOINT_READ
                helper_lines.append(f"    shLines.add({_g_str(ep_read)})")
                helper_lines.append(
                    "    cmdStr = '${__sophios_entrypoint[@]+\"${__sophios_entrypoint[@]}\"}' + (cmdStr ? ' ' + cmdStr : '')"
                )
            redirs: list[str] = []
            if task.stdin is not None:
                redirs.append(
                    f"' < ' + _nf_sh(_nf_ref_str(env, {_g_str(task.stdin.port)}, {_g_lit(task.stdin.field)}, taskObj))"
                )
            if task.stdout is not None:
                redirs.append(f"' > ' + _nf_sh(_nf_tmpl({_g_lit(_tmpl_spec(task.stdout))}, env, taskObj))")
            elif needs_out:
                redirs.append("' > stdout'")
            if task.stderr is not None:
                redirs.append(f"' 2> ' + _nf_sh(_nf_tmpl({_g_lit(_tmpl_spec(task.stderr))}, env, taskObj))")
            elif needs_err:
                redirs.append("' 2> stderr'")
            redir_expr = (" + " + " + ".join(redirs)) if redirs else ""
            helper_lines.append(f"    def execLine = '( ' + cmdStr + ' )'{redir_expr}")
        else:
            interp_q = " ".join("'" + tok.replace("'", "'\"'\"'") + "'" for tok in task.interp)
            redirs_s = (" > stdout" if needs_out else "") + (" 2> stderr" if needs_err else "")
            helper_lines.extend([
                f"    def bodyTxt = {_g_str(task.body)}",
                "    shLines.add('printf \\'%s\\' ' + _nf_sh(bodyTxt) + ' > .sophios_script')",
                f"    def execLine = {_g_str(interp_q + ' .sophios_script' + redirs_s)}",
            ])

        if tol_codes:
            pat = "|".join(str(c) for c in sorted(tol_codes))
            helper_lines.extend([
                "    shLines.add('set +e')",
                "    shLines.add(execLine)",
                "    shLines.add('__sophios_rc=$?')",
                "    shLines.add('set -e')",
                f"    shLines.add('if [ \"$__sophios_rc\" -ne 0 ]; then case \"$__sophios_rc\" in {pat}) printf \\'%s\\' \"$__sophios_rc\" > .sophios_tolerated_rc ;; *) exit \"$__sophios_rc\" ;; esac; fi')",
            ])
        else:
            helper_lines.append("    shLines.add(execLine)")
        helper_lines.extend(["    return shLines.join('\\n') + '\\n'", "}"])

        proc_lines = [
            "\n".join(helper_lines),
            "",
            f"process {pname} {{",
            *directives,
            "",
            "    input:",
            "    tuple val(_cid), val(_meta), path(_files, arity: '0..*', stageAs: '_sophios_in_?/*')",
            "",
            "    output:",
            "    tuple val(_cid), path('.command.sh', hidden: true), val(_meta), val(_files), "
            "val(['cpus': task.cpus, 'memory_mb': task.memory ? task.memory.toMega() : null]), emit: out",
            "",
            "    script:",
            f"    {sh_fn}(_meta, _files, task)",
            "",
            "    stub:",
            '    """',
            f"    echo '{_NF_STUB_MSG}' >&2",
            "    exit 1",
            '    """',
            "}",
        ]
        self._proc_blocks.append("\n".join(proc_lines))
        return pname, stage_specs, out_specs

    def _emit_opaque(self, task: abt.OpaqueTask) -> str:
        assert isinstance(task.payload, Mapping)
        payload = task.payload
        is_wf = bool(payload.get("is_workflow"))
        self._proc_seq += 1
        if (
            isinstance(payload.get("entry_rel"), str)
            and isinstance(payload.get("entry_name"), str)
            and isinstance(payload.get("module_files"), Mapping)
        ):
            entry_name = str(payload["entry_name"])
            entry_rel = str(payload["entry_rel"])
            alias = f"OPAQUE_{sanitize_ident(entry_name)}_{self._proc_seq}"
            for rel_p, txt in payload["module_files"].items():
                self._extra_files[str(rel_p)] = str(txt)
            if isinstance(bin_files := payload.get("bin_files"), Mapping):
                for rel_b, btxt in bin_files.items():
                    self._extra_files[str(rel_b)] = str(btxt)
            inc_path = "./" + entry_rel.removesuffix(".nf")
            self._include_lines.append(f"include {{ {entry_name} as {alias} }} from {_g_str(inc_path)}")
            pcont = payload.get("process_container")
            if not is_wf:
                self.process_names[alias] = self._cur_step_label or entry_name
                if isinstance(pcont, str) and pcont:
                    self.process_containers[alias] = pcont
                elif task.container is not None:
                    self.process_containers[alias] = task.container
            cfg_items: list[str] = []
            if not is_wf and payload.get("scatter_safe", True):
                cfg_items.append("fair = true")
            if isinstance(pcont, str) and pcont:
                cfg_items.append(f"container = {_g_str(pcont)}")
            if cfg_items:
                sel = f"(.+:)?{alias}(:.*)?" if is_wf else f"(.+:)?{alias}"
                self._config_rules.append(f"    withName: {_g_str(sel)} {{ {'; '.join(cfg_items)} }}")
            return alias

        raw_text = str(payload["text"]).strip()
        if is_wf:
            mw = OPAQUE_WF_RE.search(raw_text)
            assert mw is not None
            orig_wf = mw.group(1) or sanitize_ident(task.name)
            wname = f"OPAQUE_{sanitize_ident(orig_wf)}_{self._proc_seq}"
            self._wf_blocks.append(OPAQUE_WF_RE.sub(f"workflow {wname} {{", raw_text, count=1))
            return wname

        m = OPAQUE_PROC_RE.search(raw_text)
        assert m is not None
        orig_name = m.group(1)
        pname = f"OPAQUE_{sanitize_ident(orig_name)}_{self._proc_seq}"
        self.process_names[pname] = self._cur_step_label or orig_name
        if task.container is not None:
            self.process_containers[pname] = task.container
        rewritten = OPAQUE_PROC_RE.sub(f"process {pname}", raw_text, count=1)
        if payload.get("scatter_safe", True) and not re.search(r"(?m)^\s*fair\b", rewritten):
            rewritten = re.sub(rf"(process\s+{re.escape(pname)}\s*\{{)", r"\1\n    fair true", rewritten, count=1)
        self._proc_blocks.append(rewritten)
        return pname

    def _gather_vars(
        self, lines: list[str], ch_active: str, var_names: list[str], cur_chs: Mapping[str, str]
    ) -> str:
        acc = self._fresh("gv")
        lines.append(f"    {acc} = {ch_active}.map {{ _cid -> [_cid, []] }}")
        for vn in var_names:
            nxt = self._fresh("gv")
            lines.append(
                f"    {nxt} = {acc}.join({cur_chs[vn]}).map {{ _cid, _arr, _v -> [_cid, _arr + [_v]] }}"
            )
            acc = nxt
        return acc

    def _emit_workflow_def(self, wf: abt.Workflow, *, is_root: bool = False) -> str:
        if is_root:
            wf_ident = f"_wf_{sanitize_ident(wf.name)}"
        else:
            self._wf_seq += 1
            wf_ident = f"_subwf_{sanitize_ident(wf.name)}_{self._wf_seq}"

        checked = statics.check_workflow(wf)
        assert checked.ok
        lines = [f"workflow {wf_ident} {{", "    take:", "    _ch_active_in"]
        cur_env: dict[str, types.Type] = {}
        cur_chs: dict[str, str] = {}
        for inp in wf.inputs:
            t_in = f"_in_{sanitize_ident(inp.name)}"
            lines.append(f"    {t_in}")
            cur_env[inp.name] = inp.typ
            cur_chs[inp.name] = t_in
        lines.append("    main:")
        if not is_root:
            sub_specs = [[p.name, type_spec(p.typ)] for p in wf.inputs]
            lines.append(f"    _sub_ports = _nf_typed(true, {_g_lit(sub_specs)})")

        def lower_expr(
            expr: abt.Expr,
            ch_active: str,
            env_t: Mapping[str, types.Type],
            env_c: Mapping[str, str],
        ) -> tuple[str, types.Type]:
            match expr:
                case abt.Var(name):
                    out_ch = self._fresh("var")
                    lines.append(
                        f"    {out_ch} = {ch_active}.map {{ _cid -> [_cid, true] }}"
                        f".join({env_c[name]}).map {{ _cid, _t, _v -> [_cid, _v] }}"
                    )
                    return out_ch, env_t[name]
                case abt.Lit(val, of):
                    lt = of if of is not None else abt.runtime_val_type(val)
                    out_ch = self._fresh("lit")
                    lines.append(
                        f"    {out_ch} = {ch_active}.map {{ _cid -> "
                        f"[_cid, _nf_typed({_val_groovy(val, lt)}, {_g_lit(type_spec(lt))})] }}"
                    )
                    return out_ch, lt
                case abt.WidenExpr(inner, to_t):
                    ich, _ = lower_expr(inner, ch_active, env_t, env_c)
                    out_ch = self._fresh("wid")
                    lines.append(f"    {out_ch} = _nf_widen({ich}, {_g_lit(type_spec(to_t))})")
                    return out_ch, to_t
                case abt.BoxExpr(inner):
                    ich, it = lower_expr(inner, ch_active, env_t, env_c)
                    out_ch = self._fresh("box")
                    lines.append(
                        f"    {out_ch} = {ich}.map {{ _cid, _v -> "
                        f"[_cid, ['__kind__': 'Dyn', 'spec': {_g_lit(type_spec(it))}, '__val__': _v]] }}"
                    )
                    return out_ch, types.ANY
                case abt.UnboxExpr(inner, to_t):
                    ich, _ = lower_expr(inner, ch_active, env_t, env_c)
                    out_ch = self._fresh("unbox")
                    lines.append(
                        f"    {out_ch} = {ich}.map {{ _cid, _v -> [_cid, _nf_unbox(_v, {_g_lit(type_spec(to_t))})] }}"
                    )
                    return out_ch, to_t
                case abt.FieldExpr(target, fld):
                    tch, tt = lower_expr(target, ch_active, env_t, env_c)
                    assert isinstance(tt, types.RecordT)
                    out_ch = self._fresh("fld")
                    lines.append(f"    {out_ch} = {tch}.map {{ _cid, _r -> [_cid, _r.fields[{_g_str(fld)}]] }}")
                    return out_ch, tt.fields[fld]
                case abt.InjExpr(lbl, payload, as_t):
                    pch, _ = lower_expr(payload, ch_active, env_t, env_c)
                    out_ch = self._fresh("inj")
                    lines.append(
                        f"    {out_ch} = {pch}.map {{ _cid, _v -> "
                        f"[_cid, _nf_typed(['__tag__': {_g_str(lbl)}, '__val__': _v], {_g_lit(type_spec(as_t))})] }}"
                    )
                    return out_ch, as_t
                case abt.RecordExpr(f_exprs):
                    acc = self._fresh("rec")
                    lines.append(f"    {acc} = {ch_active}.map {{ _cid -> [_cid, [:]] }}")
                    ft_map: dict[str, types.Type] = {}
                    for fn, fe in f_exprs:
                        fch, ft = lower_expr(fe, ch_active, env_t, env_c)
                        ft_map[fn] = ft
                        nxt = self._fresh("rec")
                        lines.append(
                            f"    {nxt} = {acc}.join({fch}).map {{ _cid, _m, _v -> [_cid, _m + [{_g_str(fn)}: _v]] }}"
                        )
                        acc = nxt
                    out_ch = self._fresh("rec")
                    lines.append(
                        f"    {out_ch} = {acc}.map {{ _cid, _m -> [_cid, ['__kind__': 'Record', 'fields': _m]] }}")
                    return out_ch, types.RecordT(ft_map)
                case abt.ListExpr(items, elem_t):
                    acc = self._fresh("lst")
                    lines.append(
                        f"    {acc} = {ch_active}.map {{ _cid -> [_cid, _nf_typed([], {_g_lit(type_spec(elem_t))})] }}"
                    )
                    for item_expr in items:
                        ich, _ = lower_expr(item_expr, ch_active, env_t, env_c)
                        nxt = self._fresh("lst")
                        lines.append(f"    {nxt} = {acc}.join({ich}).map {{ _cid, _xs, _v -> [_cid, _xs + [_v]] }}")
                        acc = nxt
                    return acc, types.ListT(elem_t)
                case abt.AfterExpr(deps, body):
                    gated = self._fresh("aft")
                    lines.append(f"    {gated} = {ch_active}.map {{ _cid -> [_cid, true] }}")
                    for dep in deps:
                        nxt = self._fresh("aft")
                        lines.append(f"    {nxt} = {gated}.join({env_c[dep]}).map {{ _cid, _t, _dv -> [_cid, true] }}")
                        gated = nxt
                    act = self._fresh("aft_act")
                    lines.append(f"    {act} = {gated}.map {{ _cid, _t -> _cid }}")
                    return lower_expr(body, act, env_t, env_c)
                case abt.GuardExpr(pred, body):
                    fvs = sorted(abt.free_vars_pred(pred))
                    gv = self._gather_vars(lines, ch_active, fvs, env_c)
                    vmap = {fv: f"_vals[{idx}]" for idx, fv in enumerate(fvs)}
                    p_expr = _render_pred_groovy(pred, vmap)
                    gbr = self._fresh("gbr")
                    lines.extend([
                        f"    {gbr} = {gv}.branch {{ _cid, _vals ->",
                        f"        hit: {p_expr}",
                        "            return _cid",
                        "        miss: true",
                        "            return _cid",
                        "    }",
                    ])
                    bch, bt = lower_expr(body, f"{gbr}.hit", env_t, env_c)
                    out_ch = self._fresh("grd")
                    lines.append(
                        f"    {out_ch} = {bch}.map {{ _cid, _v -> [_cid, ['__tag__': 'Some', '__val__': _v]] }}"
                        f".mix({gbr}.miss.map {{ _cid -> [_cid, ['__tag__': 'Null', '__val__': ['__kind__': 'Record', 'fields': [:]]]] }})"
                    )
                    return out_ch, types.opt_t(bt)
                case abt.CaseExpr(scrut, arms):
                    sch, st = lower_expr(scrut, ch_active, env_t, env_c)
                    assert isinstance(st, types.SumT)
                    arm_outs: list[str] = []
                    res_t: types.Type | None = None
                    for arm in arms:
                        pt = st.arms[arm.label]
                        afilt = self._fresh("carm")
                        aact = self._fresh("cact")
                        abind = self._fresh("cbind")
                        lines.append(
                            f"    {afilt} = {sch}.filter {{ _cid, _sv -> _sv.__tag__ == {_g_str(arm.label)} }}")
                        lines.append(f"    {aact} = {afilt}.map {{ _cid, _sv -> _cid }}")
                        lines.append(f"    {abind} = {afilt}.map {{ _cid, _sv -> [_cid, _sv.__val__] }}")
                        ach, at = lower_expr(
                            arm.body, aact, dict(env_t) | {arm.binder: pt}, dict(env_c) | {arm.binder: abind}
                        )
                        arm_outs.append(ach)
                        res_t = at
                    assert res_t is not None and arm_outs
                    out_ch = self._fresh("case")
                    mix_tail = "".join(f".mix({c})" for c in arm_outs[1:])
                    lines.append(f"    {out_ch} = {arm_outs[0]}{mix_tail}")
                    return out_ch, res_t
                case abt.ChooseExpr(branches, default):
                    rem_act = ch_active
                    br_outs: list[str] = []
                    res_t = None
                    for br in branches:
                        fvs = sorted(abt.free_vars_pred(br.pred))
                        gv = self._gather_vars(lines, rem_act, fvs, env_c)
                        vmap = {fv: f"_vals[{idx}]" for idx, fv in enumerate(fvs)}
                        p_expr = _render_pred_groovy(br.pred, vmap)
                        bset = self._fresh("cbr")
                        lines.extend([
                            f"    {bset} = {gv}.branch {{ _cid, _vals ->",
                            f"        hit: {p_expr}",
                            "            return _cid",
                            "        miss: true",
                            "            return _cid",
                            "    }",
                        ])
                        bch, bt = lower_expr(br.body, f"{bset}.hit", env_t, env_c)
                        br_outs.append(bch)
                        res_t = bt
                        rem_act = f"{bset}.miss"
                    dch, dt = lower_expr(default, rem_act, env_t, env_c)
                    br_outs.append(dch)
                    res_t = res_t or dt
                    out_ch = self._fresh("choose")
                    mix_tail = "".join(f".mix({c})" for c in br_outs[1:])
                    lines.append(f"    {out_ch} = {br_outs[0]}{mix_tail}")
                    return out_ch, res_t
                case abt.TolerateExpr(codes, body):
                    assert isinstance(body, abt.CallExpr) and isinstance(body.target, (abt.ExecTask, abt.ScriptTask))
                    return self._lower_task_call(lines, body.target, body.args, codes,
                                                 ch_active, env_t, env_c, lower_expr)
                case abt.CallExpr(target, args):
                    if isinstance(target, abt.Workflow):
                        sub_name = self._emit_workflow_def(target, is_root=False)
                        sub_checked = statics.check_workflow(target)
                        arg_map = dict(args)
                        call_args = [ch_active]
                        for inp in target.inputs:
                            ach, _ = lower_expr(arg_map[inp.name], ch_active, env_t, env_c)
                            call_args.append(ach)
                        lines.append(f"    {sub_name}({', '.join(call_args)})")
                        out_ch = self._fresh("subout")
                        lines.append(f"    {out_ch} = {sub_name}.out.out")
                        return out_ch, types.RecordT(sub_checked.output_types)
                    if isinstance(target, abt.OpaqueTask):
                        return self._lower_opaque_call(lines, target, args, ch_active, env_t, env_c, lower_expr)
                    assert isinstance(target, (abt.ExecTask, abt.ScriptTask))
                    return self._lower_task_call(lines, target, args, frozenset(), ch_active, env_t, env_c, lower_expr)
                case abt.MapExpr(binder, body, over):
                    och, ot = lower_expr(over, ch_active, env_t, env_c)
                    assert isinstance(ot, types.ListT)
                    fvs = sorted(abt.free_vars_expr(body) - {binder})
                    gv = self._gather_vars(lines, ch_active, fvs, env_c)
                    joined = self._fresh("mjoin")
                    mbr = self._fresh("mbr")
                    lines.append(f"    {joined} = {och}.join({gv})")
                    lines.extend([
                        f"    {mbr} = {joined}.branch {{ _cid, _xs, _fvs ->",
                        "        empty: _xs.isEmpty()",
                        "        non_empty: true",
                        "    }",
                    ])
                    rows = self._fresh("mrows")
                    lines.append(
                        f"    {rows} = {mbr}.non_empty.flatMap {{ _cid, _xs, _fvs -> "
                        "(0..<_xs.size()).collect { _idx -> [_cid + [_idx], _xs[_idx], _fvs] } }"
                    )
                    c_act = self._fresh("mact")
                    c_bind = self._fresh("mbind")
                    lines.append(f"    {c_act} = {rows}.map {{ _ccid, _it, _fvs -> _ccid }}")
                    lines.append(f"    {c_bind} = {rows}.map {{ _ccid, _it, _fvs -> [_ccid, _it] }}")
                    sub_t = dict(env_t) | {binder: ot.elem}
                    sub_c = dict(env_c) | {binder: c_bind}
                    for idx, fv in enumerate(fvs):
                        fv_ch = self._fresh("mfv")
                        lines.append(f"    {fv_ch} = {rows}.map {{ _ccid, _it, _fvs -> [_ccid, _fvs[{idx}]] }}")
                        sub_c[fv] = fv_ch
                    bch, bt = lower_expr(body, c_act, sub_t, sub_c)
                    out_ch = self._fresh("map")
                    lines.append(
                        f"    {out_ch} = {bch}"
                        ".map { _ccid, _y -> [_ccid.take(_ccid.size() - 1), [_ccid.last(), _y]] }"
                        ".groupTuple()"
                        ".map { _cid, _pairs -> [_cid, _pairs.sort { _a, _b -> _a[0] <=> _b[0] }.collect { _r -> _r[1] }] }"
                        f".mix({mbr}.empty.map {{ _cid, _xs, _fvs -> [_cid, []] }})"
                    )
                    return out_ch, types.ListT(bt)
                case abt.FlattenExpr(inner):
                    ich, it = lower_expr(inner, ch_active, env_t, env_c)
                    assert isinstance(it, types.ListT) and isinstance(it.elem, types.ListT)
                    out_ch = self._fresh("flat")
                    lines.append(
                        f"    {out_ch} = {ich}.map {{ _cid, _xss -> [_cid, _xss.collectMany {{ _sub -> _sub }}] }}")
                    return out_ch, it.elem
                case abt.ZipExpr(lists):
                    acc = self._fresh("zip_in")
                    lines.append(f"    {acc} = {ch_active}.map {{ _cid -> [_cid, []] }}")
                    elem_fields: dict[str, types.Type] = {}
                    for idx, le in enumerate(lists):
                        lch, lt = lower_expr(le, ch_active, env_t, env_c)
                        assert isinstance(lt, types.ListT)
                        elem_fields[f"_{idx}"] = lt.elem
                        nxt = self._fresh("zip_in")
                        lines.append(f"    {nxt} = {acc}.join({lch}).map {{ _cid, _seqs, _s -> [_cid, _seqs + [_s]] }}")
                        acc = nxt
                    out_ch = self._fresh("zip")
                    lines.append(f"    {out_ch} = {acc}.map {{ _cid, _seqs -> [_cid, _nf_zip(_seqs)] }}")
                    return out_ch, types.ListT(types.RecordT(elem_fields))
                case abt.ProductExpr(lists):
                    acc = self._fresh("prod_in")
                    lines.append(f"    {acc} = {ch_active}.map {{ _cid -> [_cid, []] }}")
                    elem_fields = {}
                    for idx, le in enumerate(lists):
                        lch, lt = lower_expr(le, ch_active, env_t, env_c)
                        assert isinstance(lt, types.ListT)
                        elem_fields[f"_{idx}"] = lt.elem
                        nxt = self._fresh("prod_in")
                        lines.append(f"    {nxt} = {acc}.join({lch}).map {{ _cid, _seqs, _s -> [_cid, _seqs + [_s]] }}")
                        acc = nxt
                    out_ch = self._fresh("prod")
                    lines.append(f"    {out_ch} = {acc}.map {{ _cid, _seqs -> [_cid, _nf_product(_seqs)] }}")
                    return out_ch, types.ListT(types.RecordT(elem_fields))
                case abt.GroupByExpr(inner, key):
                    ich, it = lower_expr(inner, ch_active, env_t, env_c)
                    assert isinstance(it, types.ListT) and isinstance(it.elem, types.RecordT)
                    kt = it.elem.fields[key]
                    out_ch = self._fresh("grp")
                    lines.append(
                        f"    {out_ch} = {ich}.map {{ _cid, _rs -> [_cid, _nf_group_by(_rs, {_g_str(key)})] }}")
                    return out_ch, types.ListT(types.RecordT({"items": it, "key": kt}))
                case abt.JoinExpr(left, right, lk, rk):
                    lch, lt = lower_expr(left, ch_active, env_t, env_c)
                    rch, rt = lower_expr(right, ch_active, env_t, env_c)
                    assert isinstance(lt, types.ListT) and isinstance(lt.elem, types.RecordT)
                    assert isinstance(rt, types.ListT) and isinstance(rt.elem, types.RecordT)
                    kt = lt.elem.fields[lk]
                    out_ch = self._fresh("jn")
                    lines.append(
                        f"    {out_ch} = {lch}.join({rch})"
                        f".map {{ _cid, _ls, _rs -> [_cid, _nf_join_recs(_ls, _rs, {_g_str(lk)}, {_g_str(rk)})] }}"
                    )
                    return out_ch, types.ListT(types.RecordT({"key": kt, "left": lt.elem, "right": rt.elem}))
                case abt.LoopExpr():
                    raise AssertionError("LoopExpr rejected in Stage 3 audit")
                case _:
                    assert_never(expr)

        for b in wf.bindings:
            authored = getattr(b.meta.origin, "authored_name", None)
            prev_label = self._cur_step_label
            local_lbl = authored if isinstance(authored, str) else b.meta.step_id
            self._cur_step_label = f"{prev_label}~{local_lbl}" if prev_label else local_lbl
            bch, bt = lower_expr(b.expr, "_ch_active_in", cur_env, cur_chs)
            self._cur_step_label = prev_label
            cur_env[b.var] = bt
            cur_chs[b.var] = bch

        out_acc = self._fresh("wf_out")
        lines.append(f"    {out_acc} = _ch_active_in.map {{ _cid -> [_cid, [:]] }}")
        for oname, oexpr in wf.outputs:
            och, _ = lower_expr(oexpr, "_ch_active_in", cur_env, cur_chs)
            nxt = self._fresh("wf_out")
            lines.append(
                f"    {nxt} = {out_acc}.join({och}).map {{ _cid, _m, _v -> [_cid, _m + [{_g_str(oname)}: _v]] }}"
            )
            out_acc = nxt
        final_out = self._fresh("wf_rec")
        lines.append(f"    {final_out} = {out_acc}.map {{ _cid, _m -> [_cid, ['__kind__': 'Record', 'fields': _m]] }}")
        lines.extend(["    emit:", f"    out = {final_out}", "}"])
        self._wf_blocks.append("\n".join(lines))
        return wf_ident

    def _lower_task_call(
        self,
        lines: list[str],
        target: abt.ExecTask | abt.ScriptTask,
        args: tuple[tuple[str, abt.Expr], ...],
        tol_codes: frozenset[int],
        ch_active: str,
        env_t: Mapping[str, types.Type],
        env_c: Mapping[str, str],
        lower_expr: Any,
    ) -> tuple[str, types.Type]:
        pname, stage_specs, out_specs = self._emit_task(target, tol_codes)
        acc = self._fresh("tin")
        lines.append(f"    {acc} = {ch_active}.map {{ _cid -> [_cid, [:]] }}")
        for aname, aexpr in args:
            ach, _ = lower_expr(aexpr, ch_active, env_t, env_c)
            nxt = self._fresh("tin")
            lines.append(
                f"    {nxt} = {acc}.join({ach}).map {{ _cid, _m, _v -> [_cid, _m + [{_g_str(aname)}: _v]] }}"
            )
            acc = nxt
        wports_lit = _g_lit(sorted(writable_output_dir_ports(target)))
        packed = self._fresh("tpk")
        lines.append(
            f"    {packed} = {acc}.map {{ _cid, _m -> "
            f"def _dh = _nf_dehydrate(_m, ({wports_lit} as Set)); tuple(_cid, _dh[0], _dh[1]) }}"
        )
        lines.append(f"    {pname}({packed})")
        tol_lit = "true" if tol_codes else "false"
        out_ch = self._fresh("tout")
        lines.append(
            f"    {out_ch} = {pname}.out.out.map {{ _cid, _cmd_sh, _meta, _files, _tcfg -> "
            f"[_cid, _nf_finish_task(_cmd_sh.getParent(), _meta, _files, "
            f"{_g_lit(stage_specs)}, {_g_lit(out_specs)}, {tol_lit}, _tcfg)] }}"
        )
        rec_t = types.RecordT({o.name: o.typ for o in target.outputs})
        return out_ch, (types.opt_t(rec_t) if tol_codes else rec_t)

    def _lower_opaque_call(
        self,
        lines: list[str],
        target: abt.OpaqueTask,
        args: tuple[tuple[str, abt.Expr], ...],
        ch_active: str,
        env_t: Mapping[str, types.Type],
        env_c: Mapping[str, str],
        lower_expr: Any,
    ) -> tuple[str, types.Type]:
        pname = self._emit_opaque(target)
        payload = target.payload if isinstance(target.payload, Mapping) else {}
        arg_map = dict(args)

        in_acc = self._fresh("opin")
        lines.append(f"    {in_acc} = {ch_active}.map {{ _cid -> [_cid, [:]] }}")
        arg_refs: list[tuple[str, str]] = []
        for inp in target.inputs:
            ach, _ = lower_expr(arg_map[inp.name], ch_active, env_t, env_c)
            arg_refs.append((inp.name, ach))
            nxt_in = self._fresh("opin")
            lines.append(
                f"    {nxt_in} = {in_acc}.join({ach}).map {{ _cid, _m, _v -> [_cid, _m + [{_g_str(inp.name)}: _v]] }}"
            )
            in_acc = nxt_in

        sync_ch = self._fresh("opsync")
        cids_ch = self._fresh("opcids")
        lines.append(
            f"    {sync_ch} = {in_acc}.toList().map {{ _rows -> "
            "['v': _rows.sort { _a, _b -> _nf_cmp_cid(_a[0], _b[0]) }] }"
        )
        lines.append(f"    {cids_ch} = {sync_ch}.map {{ _box -> ['v': _box.v.collect {{ _r -> _r[0] }}] }}")

        raw_in_abi = payload.get("in_abi")
        if isinstance(raw_in_abi, (list, tuple)):
            in_abi: list[dict[str, Any]] = [dict(x) for x in raw_in_abi]
        else:
            in_abi = [
                {
                    "k": (
                        "path"
                        if isinstance(p.typ, (types.FileT, types.DirT))
                        or (isinstance(p.typ, types.ListT) and isinstance(p.typ.elem, (types.FileT, types.DirT)))
                        else "val"
                    ),
                    "port": p.name,
                }
                for p in target.inputs
            ]

        call_chs: list[str] = []
        for c_abi in in_abi:
            och = self._fresh("opch")
            lines.append(
                f"    {och} = {sync_ch}.flatMap {{ _box -> "
                f"_box.v.collect {{ _r -> _nf_to_opaque(_r[1], {_g_lit(c_abi)}) }} }}"
            )
            call_chs.append(och)
        lines.append(f"    {pname}({', '.join(call_chs)})")

        unnamed_outs = frozenset(payload.get("unnamed_outputs", ()))
        raw_out_abi = payload.get("out_abi")
        total_nf_outs = int(payload.get("total_nf_outputs", len(target.outputs)))
        if isinstance(raw_out_abi, (list, tuple)):
            out_abis: list[dict[str, Any]] = [dict(x) for x in raw_out_abi]
        else:
            out_abis = [
                {
                    "k": "auto",
                    "emit": (
                        None if (o.name in unnamed_outs or not _is_valid_nf_output_name(o.name)) else o.name
                    ),
                    "idx": idx,
                    "optional": False,
                }
                for idx, o in enumerate(target.outputs)
            ]

        acc = self._fresh("opout")
        lines.append(f"    {acc} = {ch_active}.map {{ _cid -> [_cid, [:]] }}")
        for out_idx, (out, o_abi) in enumerate(zip(target.outputs, out_abis, strict=False)):
            emit_name = o_abi.get("emit")
            pos_idx = int(o_abi.get("idx", out_idx))
            if isinstance(emit_name, str) and _is_valid_nf_output_name(emit_name):
                raw_ref = f"{pname}.out.{emit_name}"
            else:
                raw_ref = f"{pname}.out" if total_nf_outs == 1 else f"{pname}.out[{pos_idx}]"
            ts = _g_lit(type_spec(out.typ))
            conv = self._fresh("opcv")
            lines.append(
                f"    {conv} = {cids_ch}.combine({raw_ref}.toList().map {{ _xs -> ['v': _xs] }}).flatMap {{ _cb, _ob -> "
                f"_nf_pair_opaque_out(_cb.v, _ob.v, {_g_lit(o_abi)}, {ts}) }}"
            )
            nxt = self._fresh("opout")
            lines.append(
                f"    {nxt} = {acc}.join({conv}).map {{ _cid, _m, _v -> [_cid, _m + [{_g_str(out.name)}: _v]] }}"
            )
            acc = nxt

        slim_payload = {k: v for k, v in payload.items() if k not in ("module_files", "bin_files")}
        if isinstance(mfiles := payload.get("module_files"), Mapping):
            slim_payload["module_paths"] = sorted(str(k) for k in mfiles)
        if isinstance(bfiles := payload.get("bin_files"), Mapping):
            slim_payload["bin_paths"] = sorted(str(k) for k in bfiles)
        op_meta = {
            "name": target.name,
            "act": ch_active,
            "args": arg_refs,
            "inputs": [[p.name, type_spec(p.typ)] for p in target.inputs],
            "outputs": [[o.name, type_spec(o.typ)] for o in target.outputs],
            "payload": slim_payload,
        }
        meta_var = self._fresh("opmeta")
        lines.append(f"    {meta_var} = _nf_typed(true, {_g_lit(op_meta)})")
        final_ch = self._fresh("oprec")
        lines.append(f"    {final_ch} = {acc}.map {{ _cid, _m -> [_cid, ['__kind__': 'Record', 'fields': _m]] }}")
        return final_ch, types.RecordT({o.name: o.typ for o in target.outputs})

    def render_script(self, wf: abt.Workflow) -> str:
        root_wf = self._emit_workflow_def(wf, is_root=True)
        entry_lines = [
            "workflow {",
            "    main:",
            f"    if( !nextflow.NF.isSyntaxParserV2() )",
            f"        error {_g_str(_NF_PARSER_MSG)}",
            "    _ch_root_act = Channel.value([0L])",
        ]
        call_args = ["_ch_root_act"]
        for inp in wf.inputs:
            iname = inp.name
            vch = f"_root_in_{sanitize_ident(iname)}"
            ts = _g_lit(type_spec(inp.typ))
            if inp.default is not None:
                def_expr = _val_groovy(inp.default, inp.typ)
                val_expr = (
                    f"_nf_has_param(params, {_g_str(iname)}) ? "
                    f"_nf_in(_nf_get_param(params, {_g_str(iname)}), {ts}) : {def_expr}"
                )
            else:
                val_expr = (
                    f"_nf_has_param(params, {_g_str(iname)}) ? "
                    f"_nf_in(_nf_get_param(params, {_g_str(iname)}), {ts}) : "
                    f"error({_g_str('Missing required workflow parameter: ' + iname)})"
                )
            entry_lines.append(f"    {vch} = Channel.value([[0L], {val_expr}])")
            call_args.append(vch)
        entry_lines.append(f"    {root_wf}({', '.join(call_args)})")

        svc_lit = "true" if self._service else "false"
        rep_lit = "false" if self._service else "true"
        entry_lines.extend([
            f"    _sophios_wire = {root_wf}.out.out.map {{ _cid, _rec ->",
            "        def _copies = [:]",
            "        def _taken = [] as Set",
            "        def _allDirs = []",
            "        _nf_collect_dirs(_rec.fields, _allDirs)",
            "        _allDirs.findAll { _p -> !_allDirs.any { _h -> !_p.equals(_h) && _p.startsWith(_h) } }",
            f"            .each {{ _p -> _nf_publish_dir(_p, workflow.outputDir, _copies, _taken, {rep_lit}) }}",
            f"        return _nf_to_wire(_rec, workflow.outputDir, _copies, _taken, {svc_lit}, {rep_lit})",
            "    }",
        ])
        if self._record:
            entry_lines.extend([
                "    _sophios_wire.toList().subscribe { _wlist ->",
                "        if( _wlist.isEmpty() )",
                "            error('Sophios workflow produced no output record')",
                "        def _wmap = _wlist[0]",
                "        java.nio.file.Files.createDirectories(workflow.outputDir)",
                "        def _jsonTxt = groovy.json.JsonOutput.toJson(_wmap)",
                "        workflow.outputDir.resolve('_sophios_outputs.json').toFile().setText(_jsonTxt + '\\n', 'UTF-8')",
                "        println('sophios-output ' + _jsonTxt)",
                "    }",
            ])

        can_publish = bool(wf.outputs) and all(_is_valid_nf_output_name(on) for on, _ in wf.outputs)
        if can_publish:
            entry_lines.append("")
            entry_lines.append("    publish:")
            for oname, _ in wf.outputs:
                entry_lines.append(
                    f"    {oname} = _sophios_wire.filter {{ _w -> _w[{_g_str(oname)}] != null }}"
                    f".map {{ _w -> _w[{_g_str(oname)}] }}"
                )
        entry_lines.append("}")

        sections = [
            "nextflow.enable.dsl=2",
            *(["\n".join(self._include_lines)] if self._include_lines else []),
            GROOVY_RUNTIME_HELPERS,
            *self._proc_blocks,
            *self._wf_blocks,
            "\n".join(entry_lines),
        ]
        if can_publish:
            out_block = "output {\n" + "".join(f"    {oname} {{ }}\n" for oname, _ in wf.outputs) + "}"
            sections.append(out_block)
        return "\n\n".join(sections) + "\n"

    @property
    def extra_files(self) -> dict[str, str]:
        return dict(self._extra_files)

    @property
    def config_rules(self) -> tuple[str, ...]:
        return tuple(self._config_rules)


def _render_config(containers_enabled: bool, engine: str, rules: tuple[str, ...] = ()) -> str:
    enabled = "true" if containers_enabled else "false"
    base = (
        f"singularity {{ enabled = {enabled}; autoMounts = true }}\n"
        if engine == "singularity"
        else f"docker.enabled = {enabled}\n"
    )
    if not rules:
        return base
    return base + "process {\n" + "\n".join(rules) + "\n}\n"


class NextflowBackdoor:
    """Nextflow DSL2 (v26+) back door satisfying `doors.protocols.Backdoor`."""

    target: str = "nextflow"

    def __init__(self, *, engine: str = "docker") -> None:
        if engine not in ("docker", "singularity"):
            raise ValueError(f"Unsupported Nextflow container engine: {engine!r}")
        self._engine = engine

    def check_type(self, typ: types.Type) -> tuple[diagnostics.Diagnostic, ...]:
        """Verify Nextflow representation injectivity for `typ`."""
        return check_nf_type(typ)

    def compile(self, workflow: abt.Workflow) -> TargetReport:
        """Lower a statically checked Kernel `Workflow` into a Nextflow DSL2 artifact bundle."""
        diags: list[diagnostics.Diagnostic] = []
        audit_workflow(workflow, False, diags)
        if diags:
            return Refused(tuple(diags))
        emitter = _NfEmitter(engine=self._engine, service=False, record=True)
        script = emitter.render_script(workflow)
        config = _render_config(any_container(workflow), self._engine, emitter.config_rules)
        params = {
            inp.name: encode_nextflow(inp.default, inp.typ)
            for inp in workflow.inputs
            if inp.default is not None
        }
        params_txt = dumps_nextflow_params(params)
        names_txt = (
            json.dumps(
                {
                    "processes": emitter.process_names,
                    "outputs": {oname: oname for oname, _ in workflow.outputs},
                    "containers": emitter.process_containers,
                },
                indent=2,
            )
            + "\n"
        )
        files = {
            **emitter.extra_files,
            "workflow.nf": script,
            "nextflow.config": config,
            "nextflow_params.json": params_txt,
            "nextflow_names.json": names_txt,
        }
        return Lowered(Artifact("nextflow", "workflow.nf", files), tuple(emitter._notes))

    def compile_service(
        self,
        workflow: abt.Workflow,
        inputs: Mapping[str, abt.Val] | None = None,
        *,
        engine: str = "singularity",
    ) -> ServiceBundle | Refused:
        """Compile `workflow` into single-file Singularity compute-service form."""
        diags: list[diagnostics.Diagnostic] = []
        audit_workflow(workflow, False, diags, service=True)
        for oname, _ in workflow.outputs:
            if not _is_valid_nf_output_name(oname):
                suggested = sanitize_ident(oname)
                diags.append(
                    nf_diag(
                        diagnostics.Code.E303,
                        f"Workflow output {oname!r} is not a valid Nextflow published output identifier",
                        f"Rename the workflow output to a valid Nextflow identifier such as {suggested!r}.",
                    )
                )
        if diags:
            return Refused(tuple(diags))
        emitter = _NfEmitter(engine=engine, service=True, record=False)
        script = emitter.render_script(workflow)
        given = dict(inputs or {})
        params: dict[str, Any] = {}
        for inp in workflow.inputs:
            if inp.name in given:
                params[inp.name] = encode_nextflow(given[inp.name], inp.typ, service=True)
            elif inp.default is not None:
                params[inp.name] = encode_nextflow(inp.default, inp.typ, service=True)
        return ServiceBundle(script, params, find_service_output_folders(workflow))
