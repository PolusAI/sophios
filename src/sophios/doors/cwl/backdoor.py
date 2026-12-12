"""Standard CWL v1.2 back door lowering Kernel ABTs to multi-file CWL v1.2 bundles."""
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
import json
import math
from typing import Any, Final, assert_never

from sophios import diagnostics
from sophios.doors.protocols import Artifact, Lowered, Refused, TargetReport, sanitize_ident
from sophios.kernel import abt, statics, types
from .audit import audit_cwl_workflow
from .codec import (
    CWL_MAX_SAFE_INT,
    CwlIntOverflowError,
    check_cwl_type,
    decode_cwl,
    dump_cwl,
    encode_cwl,
    load_cwl_yaml,
    to_cwl_type,
    wire_test_js,
)
from .codec import EdamCodec

__all__ = ["CWL_MAX_SAFE_INT", "CwlBackdoor", "CwlIntOverflowError", "decode_cwl", "encode_cwl"]


class _PredJs:
    """Compile Kernel `abt.Pred` into exact-semantics CWL JavaScript expressions."""

    @classmethod
    def render(cls, pred: abt.Pred, env: Mapping[str, types.Type], js_vars: Mapping[str, str]) -> str:
        match pred:
            case abt.PLit(val):
                return cls._lit(val)
            case abt.PVar(name):
                return js_vars.get(name, f"inputs[{json.dumps(name)}]")
            case abt.PField(target, fld):
                return f"({cls.render(target, env, js_vars)}[{json.dumps(fld)}])"
            case abt.PIndex(target, idx):
                tt = cls._type(target, env)
                ts = cls.render(target, env, js_vars)
                is_ = cls.render(idx, env, js_vars)
                if isinstance(tt, types.MapT):
                    return (
                        f"(function(m,k){{var o=JSON.parse(m);"
                        f"if(!Object.prototype.hasOwnProperty.call(o,k))throw new Error('KEY_NOT_FOUND');"
                        f"return o[k];}})({ts},{is_})"
                    )
                return f"(function(a,i){{if(i<0||i>=a.length)throw new Error('INDEX_OUT_OF_BOUNDS');return a[i];}})({ts},{is_})"
            case abt.PIsTag(target, lbl):
                tt = cls._type(target, env)
                ts = cls.render(target, env, js_vars)
                if isinstance(tt, types.SumT) and types.is_opt(tt):
                    return f"({ts} === null)" if lbl == "Null" else f"({ts} !== null)"
                if isinstance(tt, types.SumT) and types.is_enum(tt):
                    return f"({ts} === {json.dumps(lbl)})"
                if isinstance(tt, types.SumT) and lbl in tt.arms:
                    return wire_test_js(ts, tt.arms[lbl])
                return "false"
            case abt.PNot(op):
                return f"(!({cls.render(op, env, js_vars)}))"
            case abt.PAnd(l, r):
                return f"({cls.render(l, env, js_vars)} && {cls.render(r, env, js_vars)})"
            case abt.POr(l, r):
                return f"({cls.render(l, env, js_vars)} || {cls.render(r, env, js_vars)})"
            case abt.PCmp(op, l, r):
                ls = cls.render(l, env, js_vars)
                rs = cls.render(r, env, js_vars)
                if op == "==":
                    return f"({ls} === {rs})"
                if op == "!=":
                    return f"({ls} !== {rs})"
                return f"({ls} {op} {rs})"
            case _:
                assert_never(pred)

    @classmethod
    def _type(cls, pred: abt.Pred, env: Mapping[str, types.Type]) -> types.Type | None:
        pt, _ = statics.check_pred(env, pred)
        return pt

    @classmethod
    def _lit(cls, val: abt.Val) -> str:
        match val:
            case abt.BoolVal(b):
                return "true" if b else "false"
            case abt.IntVal(n):
                return str(n)
            case abt.FloatVal(f):
                return repr(f)
            case abt.StringVal(s):
                return json.dumps(s)
            case abt.InjVal(lbl, _):
                return "null" if lbl == "Null" else json.dumps(lbl)
            case _:
                return "null"


@dataclass(slots=True)
class _BindingRef:
    """How a Kernel `let` binder is wired on the CWL workflow graph: one source, or a record (or a list of records)
    kept as its ports, one source per field, until something needs it whole."""

    typ: types.Type
    source: str | None = None
    step_ports: dict[str, str] | None = None

    def sources(self) -> list[str]:
        """Every CWL source this binder is wired from."""
        return [self.source] if self.source is not None else list((self.step_ports or {}).values())


#: A placeholder for an item of the list a map walks (`@loop0`), a column of it (`@loop0.field`), or a field read
#: from the item itself (`@loop0:field`); `@` never appears in a CWL source.
_LOOP: Final = "@loop"


class _NotScattered(Exception):
    """A map body CWL cannot run as scattered steps; the map scatters a sub-workflow instead."""


def _in_sources(step: Mapping[str, Any]) -> Iterator[tuple[str | None, str]]:
    """Each source a step reads, with the input port it feeds directly, or None when it is inside a spec."""
    for port, spec in step["in"].items():
        if isinstance(spec, str):
            yield port, spec
        elif isinstance(spec, Mapping):
            listed = spec.get("source")
            for src in [listed] if isinstance(listed, str) else (listed or ()):
                yield None, src


class _CwlLowering:
    """Stateful single-workflow CWL v1.2 compiler emitting multi-file standard CWL."""

    def __init__(self, files: dict[str, str], relocated: Mapping[int, str] | None = None) -> None:
        self._files = files
        self._relocated = relocated or {}
        self._counter = 0
        self._loops: list[dict[str, str]] | None = None

    def _fresh(self, prefix: str) -> str:
        self._counter += 1
        return f"_{prefix}_{self._counter}"

    def _tool_file(self, base: str, doc: Mapping[str, Any]) -> str:
        rel = f"_tools/{sanitize_ident(base)}.cwl"
        content = dump_cwl(doc)
        if rel in self._files and self._files[rel] != content:
            rel = f"_tools/{sanitize_ident(base)}_{self._fresh('t')}.cwl"
        self._files[rel] = content
        return rel

    def _raw_tool_file(self, base: str, raw_text: str) -> str:
        rel = f"_tools/{sanitize_ident(base)}.cwl"
        if rel in self._files and self._files[rel] != raw_text:
            rel = f"_tools/{sanitize_ident(base)}_{self._fresh('o')}.cwl"
        self._files[rel] = raw_text
        return rel

    @classmethod
    def _ref_obj_js(
        cls,
        ref: abt.PortRef,
        js_vars: Mapping[str, str] | None = None,
    ) -> str:
        base = js_vars[ref.port] if (js_vars is not None and ref.port in js_vars) else f"inputs[{json.dumps(ref.port)}]"
        return f"{base}[{json.dumps(ref.field)}]" if ref.field is not None else base

    @classmethod
    def _port_js(
        cls,
        ref: abt.PortRef,
        port_types: Mapping[str, types.Type],
        js_vars: Mapping[str, str] | None = None,
    ) -> str:
        if ref.port == "runtime":
            return "runtime.cores" if ref.field == "cores" else "runtime.ram"
        base = js_vars[ref.port] if (js_vars is not None and ref.port in js_vars) else f"inputs[{json.dumps(ref.port)}]"
        pt = port_types.get(ref.port)
        if isinstance(pt, types.SumT) and types.is_opt(pt):
            pt = pt.arms["Some"]
        if ref.field is not None:
            return f"{base}[{json.dumps(ref.field)}]"
        if isinstance(pt, (types.FileT, types.DirT)):
            return f"{base}.path"
        return base

    @classmethod
    def _str_js(
        cls,
        ref: abt.PortRef,
        port_types: Mapping[str, types.Type],
        js_vars: Mapping[str, str] | None = None,
    ) -> str:
        expr = cls._port_js(ref, port_types, js_vars)
        st = cls._src_type(ref, port_types)
        if isinstance(st, types.SumT) and types.is_opt(st):
            st = st.arms["Some"]
        if isinstance(st, types.FloatT):
            return f"(function(v){{return Math.abs(v)<1e16&&Number.isInteger(v)?v.toFixed(1):String(v);}})({expr})"
        return f"String({expr})"

    @classmethod
    def _tmpl_js(
        cls,
        tmpl: abt.Template,
        port_types: Mapping[str, types.Type],
        js_vars: Mapping[str, str] | None = None,
    ) -> str:
        if not tmpl:
            return '""'
        chunks = [
            json.dumps(p) if isinstance(p, str) else cls._str_js(p, port_types, js_vars)
            for p in tmpl
        ]
        return " + ".join(chunks)

    @staticmethod
    def _src_type(ref: abt.PortRef, port_types: Mapping[str, types.Type]) -> types.Type | None:
        pt = port_types.get(ref.port)
        if ref.field is None or pt is None:
            return pt
        return pt.fields.get(ref.field) if isinstance(pt, types.RecordT) else None

    @classmethod
    def _word_to_js_array(
        cls,
        word: abt.Word,
        port_types: Mapping[str, types.Type],
        js_vars: Mapping[str, str] | None = None,
    ) -> str:
        active_vars = dict(js_vars) if js_vars is not None else {}
        match word:
            case abt.LitWord(text):
                return f"[{json.dumps(text)}]"
            case abt.HoleWord(ref):
                return f"[{cls._str_js(ref, port_types, active_vars)}]"
            case abt.JoinWord(parts):
                pieces: list[str] = []
                for p in parts:
                    match p:
                        case abt.LitWord(s):
                            pieces.append(json.dumps(s))
                        case abt.HoleWord(ref):
                            pieces.append(cls._str_js(ref, port_types, active_vars))
                        case _:
                            assert_never(p)
                return f"[{' + '.join(pieces)}]"
            case abt.FlagWord(src, words):
                src_js = cls._ref_obj_js(src, active_vars)
                inner_arrs = [cls._word_to_js_array(w, port_types, active_vars) for w in words]
                joined = f"[].concat({', '.join(inner_arrs)})" if inner_arrs else "[]"
                return f"({src_js} === true ? ({joined}) : [])"
            case abt.OptWord(src, binder, words):
                src_js = cls._ref_obj_js(src, active_vars)
                st = cls._src_type(src, port_types)
                inner_t = st.arms["Some"] if (isinstance(st, types.SumT) and types.is_opt(st)) else types.ANY
                js_var = f"_w_{binder}"
                sub_types = dict(port_types) | {binder: inner_t}
                sub_vars = active_vars | {binder: js_var}
                inner_arrs = [cls._word_to_js_array(w, sub_types, sub_vars) for w in words]
                joined = f"[].concat({', '.join(inner_arrs)})" if inner_arrs else "[]"
                return f"({src_js} !== null ? (function({js_var}){{ return {joined}; }})({src_js}) : [])"
            case abt.RepeatWord(src, binder, words):
                src_js = cls._ref_obj_js(src, active_vars)
                st = cls._src_type(src, port_types)
                elem_t = st.elem if isinstance(st, types.ListT) else types.ANY
                js_var = f"_w_{binder}"
                sub_types = dict(port_types) | {binder: elem_t}
                sub_vars = active_vars | {binder: js_var}
                inner_arrs = [cls._word_to_js_array(w, sub_types, sub_vars) for w in words]
                joined = f"[].concat({', '.join(inner_arrs)})" if inner_arrs else "[]"
                return f"({src_js}.reduce(function(_acc, {js_var}){{ return _acc.concat({joined}); }}, []))"
            case _:
                assert_never(word)

    @classmethod
    def _needs_reqs(
        cls, needs: abt.Needs, port_types: Mapping[str, types.Type]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
        reqs: list[dict[str, Any]] = []
        hints: list[dict[str, Any]] = []
        namespaces: dict[str, str] = {}
        res: dict[str, Any] = {}
        if needs.cores is not None:
            res["coresMin"] = needs.cores
        if needs.memory_bytes is not None:
            res["ramMin"] = max(1, math.ceil(needs.memory_bytes / (1024 * 1024)))
        if needs.disk_bytes is not None:
            res["outdirMin"] = max(1, math.ceil(needs.disk_bytes / (1024 * 1024)))
        if res:
            reqs.append({"class": "ResourceRequirement", **res})
        if needs.time_seconds is not None:
            reqs.append({"class": "ToolTimeLimit", "timelimit": needs.time_seconds})
        if needs.network is not None:
            reqs.append({"class": "NetworkAccess", "networkAccess": needs.network})
        cuda: dict[str, Any] = {}
        if needs.gpu_runtime is not None:
            cuda["cudaVersionMin"] = needs.gpu_runtime
        if needs.gpu_capability is not None:
            cuda["cudaComputeCapability"] = needs.gpu_capability
        if needs.gpus is not None and needs.gpus > 0:
            cuda["cudaDeviceCountMin"] = needs.gpus
        if cuda:
            namespaces["cwltool"] = "http://commonwl.org/cwltool#"
            hints.append({"class": "cwltool:CUDARequirement", **cuda})
        if needs.env:
            reqs.append({
                "class": "EnvVarRequirement",
                "envDef": [
                    {"envName": k, "envValue": f"$({cls._tmpl_js(v, port_types)})"}
                    for k, v in needs.env
                ],
            })
        return reqs, hints, namespaces

    @staticmethod
    def _unwrap_file_type(typ: types.Type) -> types.FileT | None:
        cur: types.Type = typ
        while True:
            if isinstance(cur, types.FileT):
                return cur
            if isinstance(cur, types.ListT):
                cur = cur.elem
            elif isinstance(cur, types.SumT) and types.is_opt(cur):
                cur = cur.arms["Some"]
            else:
                return None

    @classmethod
    def _capture_output(
        cls,
        out: abt.OutputDecl,
        port_types: Mapping[str, types.Type],
        nullable_for_tolerate: bool,
        *,
        stdout_glob: str = "stdout",
        stderr_glob: str = "stderr",
    ) -> tuple[dict[str, Any], str | None, str | None]:
        out_type = (
            types.opt_t(out.typ)
            if nullable_for_tolerate and not (isinstance(out.typ, types.SumT) and types.is_opt(out.typ))
            else out.typ
        )
        cwl_t = to_cwl_type(out_type, f"out_{out.name}")
        stdout_name: str | None = None
        stderr_name: str | None = None
        entry: dict[str, Any] = {"type": cwl_t}
        file_t = cls._unwrap_file_type(out.typ)
        is_nullable = isinstance(out_type, types.SumT) and types.is_opt(out_type)
        if file_t is not None and file_t.companions:
            entry["secondaryFiles"] = sorted(file_t.companions)
        edam = EdamCodec.to_edam(file_t.fmt) if file_t is not None else None
        if edam is not None and not is_nullable:
            entry["format"] = edam
        # cwltool crashes setting `format` on a null optional output, so stamp it in outputEval when nullable.
        stamp_null_fmt = edam if (edam is not None and is_nullable) else None
        ret_one = f"var f = self[0]; f.format = {json.dumps(stamp_null_fmt)}; return f;" if stamp_null_fmt else "return self[0];"
        match out.capture:
            case abt.StdoutCapture():
                stdout_name = stdout_glob
                if nullable_for_tolerate:
                    entry["outputBinding"] = {
                        "glob": stdout_glob,
                        "outputEval": f"${{ if (!self.length) return null; {ret_one} }}",
                    }
                else:
                    entry["outputBinding"] = {"glob": stdout_glob}
            case abt.StderrCapture():
                stderr_name = stderr_glob
                if nullable_for_tolerate:
                    entry["outputBinding"] = {
                        "glob": stderr_glob,
                        "outputEval": f"${{ if (!self.length) return null; {ret_one} }}",
                    }
                else:
                    entry["outputBinding"] = {"glob": stderr_glob}
            case abt.PathCapture(tmpl):
                gexpr = f"$({cls._tmpl_js(tmpl, port_types)})"
                if nullable_for_tolerate:
                    entry["outputBinding"] = {
                        "glob": gexpr,
                        "outputEval": f"${{ if (self.length !== 1) return null; {ret_one} }}",
                    }
                else:
                    entry["outputBinding"] = {
                        "glob": gexpr,
                        "outputEval": "${ if (self.length !== 1) throw new Error('CaptureFailed: ' + self.length); return self[0]; }",
                    }
            case abt.GlobCapture(tmpl):
                gexpr = f"$({cls._tmpl_js(tmpl, port_types)})"
                if isinstance(out.typ, types.ListT):
                    stamp_list = (
                        f" for (var i = 0; i < xs.length; i++) xs[i].format = {json.dumps(stamp_null_fmt)};"
                        if stamp_null_fmt
                        else ""
                    )
                    sort_js = (
                        "${ var xs = self.slice().sort(function(a, b) {"
                        " var ka = a.path, kb = b.path;"
                        f" return ka < kb ? -1 : (ka > kb ? 1 : 0); }});{stamp_list} return xs; }}"
                    )
                    entry["outputBinding"] = {"glob": gexpr, "outputEval": sort_js}
                elif isinstance(out.typ, types.SumT) and types.is_opt(out.typ):
                    opt_js = (
                        "${ if (self.length === 0) return null;"
                        f" if (self.length === 1) {{ {ret_one} }}"
                        " throw new Error('CaptureFailed: ambiguous Opt glob'); }"
                    )
                    entry["outputBinding"] = {"glob": gexpr, "outputEval": opt_js}
                elif nullable_for_tolerate:
                    entry["outputBinding"] = {
                        "glob": gexpr,
                        "outputEval": f"${{ if (self.length !== 1) return null; {ret_one} }}",
                    }
                else:
                    one_js = (
                        "${ if (self.length !== 1) throw new Error('CaptureFailed: expected 1, got ' + self.length);"
                        " return self[0]; }"
                    )
                    entry["outputBinding"] = {"glob": gexpr, "outputEval": one_js}
            case abt.TextOfCapture(source):
                if isinstance(source, abt.StdoutCapture):
                    stdout_name = stdout_glob
                    gexpr = stdout_glob
                elif isinstance(source, abt.StderrCapture):
                    stderr_name = stderr_glob
                    gexpr = stderr_glob
                else:
                    gexpr = f"$({cls._tmpl_js(source, port_types)})"
                if nullable_for_tolerate:
                    text_js = (
                        "${ if (self.length !== 1) return null;"
                        " if (self[0].size > 65536) throw new Error('CaptureFailed: TextOf > 64KiB');"
                        " return self[0].contents; }"
                    )
                else:
                    text_js = (
                        "${ if (self.length !== 1) throw new Error('CaptureFailed: missing TextOf');"
                        " if (self[0].size > 65536) throw new Error('CaptureFailed: TextOf > 64KiB');"
                        " return self[0].contents; }"
                    )
                entry["outputBinding"] = {"glob": gexpr, "loadContents": True, "outputEval": text_js}
            case None:
                raise AssertionError(f"Task output {out.name!r} missing capture")
            case _:
                assert_never(out.capture)
        return entry, stdout_name, stderr_name

    @classmethod
    def _tmpl_str_or_js(cls, tmpl: abt.Template, port_types: Mapping[str, types.Type]) -> str:
        if all(isinstance(part, str) for part in tmpl):
            lit = "".join(part for part in tmpl if isinstance(part, str))
            if "$(" not in lit and "${" not in lit:
                return lit
        return f"$({cls._tmpl_js(tmpl, port_types)})"

    @classmethod
    def _stage_entries(
        cls, stages: tuple[abt.Stage, ...], port_types: Mapping[str, types.Type]
    ) -> list[dict[str, Any]]:
        listing: list[dict[str, Any]] = []
        for st in stages:
            match st:
                case abt.StageInput(port, as_name, writable):
                    entry: dict[str, Any] = {
                        "entry": f"$(inputs[{json.dumps(port)}])",
                        "entryname": cls._tmpl_str_or_js(as_name, port_types),
                    }
                    if writable:
                        entry["writable"] = True
                    listing.append(entry)
                case abt.StageText(name_t, content_t):
                    listing.append({
                        "entryname": cls._tmpl_str_or_js(name_t, port_types),
                        "entry": cls._tmpl_str_or_js(content_t, port_types),
                    })
                case _:
                    assert_never(st)
        return listing

    def _emit_portable_task(
        self,
        task: abt.ExecTask | abt.ScriptTask,
        tolerate_codes: frozenset[int] | None,
        *,
        emit_done: bool = False,
    ) -> str:
        port_types = {p.name: p.typ for p in task.inputs}
        reqs: list[dict[str, Any]] = []
        nreqs, hints, ns = self._needs_reqs(task.needs, port_types)
        reqs.extend(nreqs)

        container = task.cmd.container if isinstance(task, abt.ExecTask) else task.container
        if container is not None:
            reqs.append({"class": "DockerRequirement", "dockerPull": container})

        listing: list[dict[str, Any]] = []
        if isinstance(task, abt.ScriptTask):
            script_entry = f"$({json.dumps(task.body)})" if ("$(" in task.body or "${" in task.body) else task.body
            listing.append({"entryname": "_sophios_script.sh", "entry": script_entry})
            base_cmd = list(task.interp)
            cwl_args: list[Any] = ["_sophios_script.sh"]
            stdin_s: str | None = None
            stdout_s: str | None = None
            stderr_s: str | None = None
        else:
            match task.cmd:
                case abt.Command(prog, args):
                    all_words = (prog, *args)
                    base_cmd = [prog.text] if isinstance(prog, abt.LitWord) else []
                    arg_words = all_words[1:] if isinstance(prog, abt.LitWord) else all_words
                case abt.Entrypoint(_, args):
                    base_cmd = []
                    arg_words = args
                case _:
                    assert_never(task.cmd)
            cwl_args = []
            for w in arg_words:
                if isinstance(w, abt.LitWord):
                    if "$(" in w.text or "${" in w.text:
                        cwl_args.append({"valueFrom": f"$({json.dumps(w.text)})"})
                    else:
                        cwl_args.append(w.text)
                else:
                    cwl_args.append({"valueFrom": f"$({self._word_to_js_array(w, port_types)})"})
            stdin_s = f"$({self._port_js(task.stdin, port_types)})" if task.stdin is not None else None
            stdout_s = self._tmpl_str_or_js(task.stdout, port_types) if task.stdout else None
            stderr_s = self._tmpl_str_or_js(task.stderr, port_types) if task.stderr else None

        listing.extend(self._stage_entries(task.stage, port_types))
        if listing:
            reqs.append({"class": "InitialWorkDirRequirement", "listing": listing})

        cwl_inputs: dict[str, Any] = {}
        for p in task.inputs:
            idef: dict[str, Any] = {"type": to_cwl_type(p.typ, f"in_{p.name}")}
            in_file_t = self._unwrap_file_type(p.typ)
            if in_file_t is not None and in_file_t.companions:
                idef["secondaryFiles"] = sorted(in_file_t.companions)
            cwl_inputs[p.name] = idef

        tol = tolerate_codes is not None
        cwl_outputs: dict[str, Any] = {}
        for out in task.outputs:
            oentry, so, se = self._capture_output(
                out, port_types, tol, stdout_glob=stdout_s or "stdout", stderr_glob=stderr_s or "stderr"
            )
            cwl_outputs[out.name] = oentry
            if so is not None and stdout_s is None:
                stdout_s = so
            if se is not None and stderr_s is None:
                stderr_s = se
        if tol:
            cwl_outputs["_exit_code"] = {"type": "long", "outputBinding": {"outputEval": "$(runtime.exitCode)"}}
        if emit_done and not cwl_outputs:
            cwl_outputs["_done"] = {"type": "null", "outputBinding": {"outputEval": "$(null)"}}

        doc: dict[str, Any] = {"cwlVersion": "v1.2", "class": "CommandLineTool"}
        if ns:
            doc["$namespaces"] = ns
        if hints:
            doc["hints"] = hints
        doc["baseCommand"] = base_cmd
        if cwl_args:
            doc["arguments"] = cwl_args
        doc["inputs"] = cwl_inputs
        doc["outputs"] = cwl_outputs
        if stdin_s is not None:
            doc["stdin"] = stdin_s
        if stdout_s is not None:
            doc["stdout"] = stdout_s
        if stderr_s is not None:
            doc["stderr"] = stderr_s
        if tolerate_codes:
            doc["successCodes"] = [0, *sorted(tolerate_codes)]
        if self._contains_cwl_expr(doc) or self._contains_cwl_expr(reqs):
            reqs = [{"class": "InlineJavascriptRequirement"}, *reqs]
        if reqs:
            doc["requirements"] = reqs
        suffix = f"_tol_{'_'.join(str(c) for c in sorted(tolerate_codes))}" if tolerate_codes else ""
        if emit_done and not task.outputs:
            suffix = f"{suffix}_done"
        return self._tool_file(f"{task.name}{suffix}", doc)

    @classmethod
    def _contains_cwl_expr(cls, node: Any) -> bool:
        if isinstance(node, str):
            return "$(" in node or "${" in node
        if isinstance(node, list):
            return any(cls._contains_cwl_expr(it) for it in node)
        if isinstance(node, Mapping):
            return any(cls._contains_cwl_expr(v) for v in node.values())
        return False

    def emit_task(
        self, task: abt.Task, tolerate_codes: frozenset[int] | None = None, *, emit_done: bool = False
    ) -> str:
        match task:
            case abt.OpaqueTask(name, _, payload):
                assert isinstance(payload, Mapping) and "text" in payload
                return self._raw_tool_file(name, self._relocated.get(id(task), str(payload["text"])))
            case abt.ExecTask() | abt.ScriptTask():
                return self._emit_portable_task(task, tolerate_codes, emit_done=emit_done)
            case abt.CodeTask():
                raise AssertionError("CodeTask must be refused before emit_task")
            case _:
                assert_never(task)

    def _raw_cast_tool(
        self, name: str, src_cwl_type: Any, dst_cwl_type: Any, js_body: str = "return {result: inputs.v};"
    ) -> str:
        """Emit a CWL ExpressionTool bridging opaque CWL port types to/from Kernel wire types."""
        doc: dict[str, Any] = {
            "cwlVersion": "v1.2",
            "class": "ExpressionTool",
            "requirements": [{"class": "InlineJavascriptRequirement"}],
            "inputs": {"v": {"type": src_cwl_type}},
            "outputs": {"result": {"type": dst_cwl_type}},
            "expression": f"${{ {js_body} }}",
        }
        return self._tool_file(name, doc)

    @classmethod
    def _is_non_null_raw_cwl(cls, raw_type: Any) -> bool:
        if isinstance(raw_type, str):
            return not raw_type.endswith("?") and raw_type not in {"null", "Any"}
        if isinstance(raw_type, list):
            return "null" not in raw_type
        return isinstance(raw_type, Mapping)

    @classmethod
    def _const_step_val(cls, expr: abt.Expr) -> tuple[abt.Val, types.Type] | None:
        match expr:
            case abt.Lit(val, of):
                lt = of if of is not None else abt.runtime_val_type(val)
                return val, lt
            case abt.InjExpr(lbl, payload, as_type):
                if types.is_enum(as_type):
                    return abt.InjVal(lbl, abt.UNIT_VAL), as_type
                if (sub := cls._const_step_val(payload)) is not None:
                    return abt.InjVal(lbl, sub[0]), as_type
                return None
            case abt.BoxExpr(inner):
                if (sub := cls._const_step_val(inner)) is not None:
                    return abt.DynVal(sub[0]), types.ANY
                return None
            case abt.WidenExpr(inner, to_type):
                if (sub := cls._const_step_val(inner)) is not None:
                    return sub[0], to_type
                return None
            case abt.ListExpr(items, elem_t):
                vals: list[abt.Val] = []
                for it in items:
                    sub = cls._const_step_val(it)
                    if sub is None:
                        return None
                    vals.append(sub[0])
                return abt.ListVal(tuple(vals)), types.ListT(elem_t)
            case _:
                return None

    @classmethod
    def _has_file_or_dir_val(cls, val: abt.Val) -> bool:
        match val:
            case abt.FileVal() | abt.DirVal():
                return True
            case abt.ListVal(items):
                return any(cls._has_file_or_dir_val(x) for x in items)
            case abt.MapVal(items) | abt.RecordVal(items):
                return any(cls._has_file_or_dir_val(v) for _, v in items)
            case abt.InjVal(_, payload) | abt.DynVal(payload):
                return cls._has_file_or_dir_val(payload)
            case _:
                return False

    @classmethod
    def _has_record_class_field(cls, val: abt.Val) -> bool:
        match val:
            case abt.RecordVal(items):
                return any(k == "class" or cls._has_record_class_field(v) for k, v in items)
            case abt.ListVal(items):
                return any(cls._has_record_class_field(x) for x in items)
            case abt.MapVal(items):
                return any(cls._has_record_class_field(v) for _, v in items)
            case abt.InjVal(_, payload) | abt.DynVal(payload):
                return cls._has_record_class_field(payload)
            case _:
                return False

    @classmethod
    def _fold_call_arg(cls, aexpr: abt.Expr, decl: abt.PortDecl | None) -> tuple[bool, Any]:
        is_lit_null = (
            isinstance(aexpr, abt.InjExpr) and types.is_opt(aexpr.as_type) and aexpr.label == "Null"
        ) or (
            isinstance(aexpr, abt.Lit)
            and isinstance(aexpr.value, abt.InjVal)
            and aexpr.value.label == "Null"
            and decl is not None
            and isinstance(decl.typ, types.SumT)
            and types.is_opt(decl.typ)
        )
        if is_lit_null:
            if (
                decl is None
                or decl.default is None
                or (isinstance(decl.default, abt.InjVal) and decl.default.label == "Null")
            ):
                return True, None
            return False, None
        if (cv := cls._const_step_val(aexpr)) is not None:
            cval, ctyp = cv
            if not cls._has_record_class_field(cval):
                enc = encode_cwl(cval, ctyp, for_doc=True)
                if enc is not None:
                    return True, {"default": enc}
        return False, None

    @classmethod
    def _has_narrow_numeric(cls, raw_type: Any) -> bool:
        if isinstance(raw_type, str):
            base = raw_type.rstrip("?[]")
            return base in {"int", "float"}
        if isinstance(raw_type, list):
            return any(cls._has_narrow_numeric(item) for item in raw_type)
        if isinstance(raw_type, Mapping):
            return cls._has_narrow_numeric(raw_type.get("type")) or cls._has_narrow_numeric(raw_type.get("items"))
        return False

    @classmethod
    def _opaque_port_types(cls, payload: object) -> tuple[dict[str, Any], dict[str, Any]]:
        """Read raw CWL input/output type specs from an Opaque('cwl') payload without mutating it."""
        if not isinstance(payload, Mapping):
            return {}, {}
        raw_text = payload.get("text")
        if not isinstance(raw_text, str):
            return {}, {}
        try:
            parsed = load_cwl_yaml(raw_text)
        except Exception:  # noqa: BLE001 — opaque payload already validated at import
            return {}, {}
        if not isinstance(parsed, Mapping):
            return {}, {}
        doc: Mapping[str, Any] = parsed
        if "$graph" in parsed and isinstance(parsed["$graph"], list):
            for entry in parsed["$graph"]:
                if isinstance(entry, Mapping) and (entry.get("id") == "#main" or entry.get("class") == "Workflow"):
                    doc = entry
                    break

        def caller_type(spec: Any) -> Any:
            """The type a caller may give a port: one with a default also takes null, and CWL applies the default."""
            if not (isinstance(spec, Mapping) and "type" in spec):
                return spec
            raw = spec["type"]
            if "default" not in spec or not cls._is_non_null_raw_cwl(raw):
                return raw
            return ["null", *raw] if isinstance(raw, list) else ["null", raw]

        def extract(section: Any) -> dict[str, Any]:
            out: dict[str, Any] = {}
            if isinstance(section, Mapping):
                for k, v in section.items():
                    out[str(k)] = caller_type(v)
            elif isinstance(section, list):
                for item in section:
                    if isinstance(item, Mapping) and "id" in item and "type" in item:
                        out[str(item["id"])] = caller_type(item)
            return out

        return extract(doc.get("inputs")), extract(doc.get("outputs"))

    def _expr_tool(
        self, name: str, in_types: Mapping[str, types.Type], out_type: types.Type, js_body: str
    ) -> str:
        doc: dict[str, Any] = {
            "cwlVersion": "v1.2",
            "class": "ExpressionTool",
            "requirements": [{"class": "InlineJavascriptRequirement"}],
            "inputs": {k: {"type": to_cwl_type(t, f"in_{k}")} for k, t in in_types.items()},
            "outputs": {"result": {"type": to_cwl_type(out_type, f"out_{name}")}},
            "expression": f"${{ {js_body} }}",
        }
        return self._tool_file(name, doc)

    def _emit_js_step(
        self,
        steps: dict[str, dict[str, Any]],
        tool_name: str,
        step_hint: str,
        in_types: Mapping[str, types.Type],
        in_sources: Mapping[str, Any],
        out_type: types.Type,
        js_body: str,
        after_deps: tuple[str, ...],
        cur_refs: Mapping[str, _BindingRef],
    ) -> _BindingRef:
        tpath = self._expr_tool(tool_name, in_types, out_type, js_body)
        sid = self._add_step(steps, step_hint, tpath, in_sources, ["result"], after_deps, cur_refs)
        return _BindingRef(out_type, source=f"{sid}/result")

    @classmethod
    def _collect_after_targets(cls, wf: abt.Workflow) -> set[str]:
        """Collect all binding names referenced by any `AfterExpr` directly inside `wf`."""
        targets: set[str] = set()

        def walk(expr: abt.Expr) -> None:
            match expr:
                case abt.Var() | abt.Lit():
                    return
                case abt.AfterExpr(deps, body):
                    targets.update(deps)
                    walk(body)
                case (
                    abt.FieldExpr(e, _)
                    | abt.WidenExpr(e, _)
                    | abt.BoxExpr(e)
                    | abt.UnboxExpr(e, _)
                    | abt.InjExpr(_, e, _)
                    | abt.TolerateExpr(_, e)
                    | abt.FlattenExpr(e)
                    | abt.GroupByExpr(e, _)
                    | abt.GuardExpr(_, e)
                ):
                    walk(e)
                case abt.RecordExpr(f_exprs) | abt.CallExpr(_, f_exprs):
                    for _, e in f_exprs:
                        walk(e)
                case abt.ListExpr(items, _) | abt.ZipExpr(items) | abt.ProductExpr(items):
                    for e in items:
                        walk(e)
                case abt.CaseExpr(scrut, arms):
                    walk(scrut)
                    for a in arms:
                        walk(a.body)
                case abt.ChooseExpr(branches, default):
                    for br in branches:
                        walk(br.body)
                    walk(default)
                case abt.MapExpr(_, body, over):
                    walk(over)
                    walk(body)
                case abt.JoinExpr(l, r, _, _):
                    walk(l)
                    walk(r)
                case abt.LoopExpr(init, _, _, _, body):
                    walk(init)
                    walk(body)
                case _:
                    assert_never(expr)

        for b in wf.bindings:
            walk(b.expr)
        for _, oe in wf.outputs:
            walk(oe)
        return targets

    def emit_workflow(
        self,
        wf: abt.Workflow,
        *,
        is_root: bool = True,
        narrow_inputs: Mapping[str, types.Type] | None = None,
        emit_done: bool = False,
    ) -> str:
        checked = statics.check_workflow(wf)
        assert checked.ok
        narrow = narrow_inputs or {}
        after_targets = self._collect_after_targets(wf)
        bound = {b.var: b.expr for b in wf.bindings}
        readers = Counter(
            name for expr in (*bound.values(), *(oexpr for _, oexpr in wf.outputs)) for name in abt.free_vars_expr(expr)
        )
        env_types: dict[str, types.Type] = {p.name: p.typ for p in wf.inputs}
        env_refs: dict[str, _BindingRef] = {}
        cwl_inputs: dict[str, Any] = {}
        steps: dict[str, dict[str, Any]] = {}
        reqs: set[str] = {
            "InlineJavascriptRequirement",
            "StepInputExpressionRequirement",
            "MultipleInputFeatureRequirement",
        }
        for p in wf.inputs:
            wire_t = narrow.get(p.name, p.typ)
            idef: dict[str, Any] = {"type": to_cwl_type(wire_t, f"wf_in_{p.name}")}
            if p.default is not None:
                idef["default"] = encode_cwl(p.default, p.typ, for_doc=True)
            cwl_inputs[p.name] = idef
            if p.name in narrow:
                env_refs[p.name] = self._emit_js_step(
                    steps, f"narrow_{p.name}", f"narrow_{p.name}", {"v": wire_t}, {"v": p.name},
                    p.typ, "return {result: inputs.v};", (), {},
                )
            else:
                env_refs[p.name] = _BindingRef(p.typ, source=p.name)

        def lower_cond_subwf(
            body: abt.Expr,
            step_hint: str,
            cur_env: Mapping[str, types.Type],
            cur_refs: Mapping[str, _BindingRef],
            after_deps: tuple[str, ...],
            when_js: str,
            when_in: Mapping[str, tuple[str, types.Type]],
            extra_bind: tuple[str, str, types.Type, types.Type] | None = None,
        ) -> _BindingRef:
            reqs.add("SubworkflowFeatureRequirement")
            used_vars = abt.free_vars_expr(body)
            bound_name = extra_bind[0] if extra_bind is not None else None
            fvs = sorted((used_vars - ({bound_name} if bound_name else set())) & set(cur_env))
            sub_inputs: list[abt.PortDecl] = []
            sub_narrow: dict[str, types.Type] = {}
            step_in: dict[str, Any] = {}
            if extra_bind is not None and extra_bind[0] in used_vars:
                binder, ssrc, scrut_t, arm_t = extra_bind
                sub_inputs.append(abt.PortDecl(binder, arm_t))
                if arm_t != scrut_t:
                    sub_narrow[binder] = scrut_t
                step_in[binder] = ssrc
            for fv in fvs:
                sub_inputs.append(abt.PortDecl(fv, cur_env[fv]))
                step_in[fv] = self._materialize(cur_refs[fv], f"{step_hint}_cap_{fv}", steps)
            sub_name = f"{step_hint}_cond_{self._fresh('c')}"
            sub_wf = abt.Workflow(
                sub_name,
                tuple(sub_inputs),
                (abt.Binding("_res", body, abt.StepMeta("body")),),
                (("result", abt.Var("_res")),),
            )
            sub_checked = statics.check_workflow(sub_wf)
            assert sub_checked.ok
            res_t = sub_checked.output_types["result"]
            sub_path = self.emit_workflow(sub_wf, is_root=False, narrow_inputs=sub_narrow)
            sid = self._add_step(
                steps, step_hint, sub_path, step_in, ["result"], after_deps, cur_refs, when_js, when_in
            )
            return _BindingRef(res_t, source=f"{sid}/result")

        def lower_expr(
            expr: abt.Expr,
            step_hint: str,
            cur_env: Mapping[str, types.Type],
            cur_refs: Mapping[str, _BindingRef],
            after_deps: tuple[str, ...] = (),
            need_done: bool = False,
        ) -> _BindingRef:
            match expr:
                case abt.Var(name):
                    ref = cur_refs[name]
                    if after_deps:
                        return self._wrap_pass(step_hint, ref, cur_refs, after_deps, steps)
                    return ref
                case abt.WidenExpr(inner, to_type):
                    ref = lower_expr(inner, step_hint, cur_env, cur_refs, after_deps, need_done)
                    return _BindingRef(to_type, source=ref.source, step_ports=ref.step_ports)
                case abt.BoxExpr(inner):
                    ref = lower_expr(inner, step_hint, cur_env, cur_refs, after_deps, need_done)
                    return _BindingRef(types.ANY, source=ref.source, step_ports=ref.step_ports)
                case abt.UnboxExpr(inner, to_type):
                    iref = lower_expr(inner, f"{step_hint}_in", cur_env, cur_refs)
                    src = self._materialize(iref, f"{step_hint}_mat", steps)
                    chk = wire_test_js("inputs.v", to_type)
                    return self._emit_js_step(
                        steps,
                        f"unbox_{step_hint}",
                        step_hint,
                        {"v": types.ANY},
                        {"v": src},
                        to_type,
                        f"if (!({chk})) throw new Error('TYPE_MISMATCH'); return {{result: inputs.v}};",
                        after_deps,
                        cur_refs,
                    )
                case abt.Lit(val, of):
                    lt = of if of is not None else abt.runtime_val_type(val)
                    if self._has_file_or_dir_val(val):
                        lit_in = self._fresh("_lit")
                        while lit_in in cwl_inputs:
                            lit_in = self._fresh("_lit")
                        cwl_inputs[lit_in] = {
                            "type": to_cwl_type(lt, f"wf_in_{lit_in}"),
                            "default": encode_cwl(val, lt, for_doc=True),
                        }
                        ref = _BindingRef(lt, source=lit_in)
                        if after_deps:
                            return self._wrap_pass(step_hint, ref, cur_refs, after_deps, steps)
                        return ref
                    enc = encode_cwl(val, lt)
                    return self._emit_js_step(
                        steps, f"lit_{step_hint}", step_hint, {}, {}, lt,
                        f"return {{result: {json.dumps(enc)}}};", after_deps, cur_refs,
                    )
                case abt.FieldExpr(target, fld):
                    tref = lower_expr(target, f"{step_hint}_t", cur_env, cur_refs)
                    assert isinstance(tref.typ, types.RecordT)
                    ft = tref.typ.fields[fld]
                    if tref.step_ports is not None and fld in tref.step_ports and not after_deps:
                        return _BindingRef(ft, source=tref.step_ports[fld])
                    if tref.source is not None and tref.source.startswith(_LOOP) and not after_deps:
                        return _BindingRef(ft, source=f"{tref.source}:{fld}")
                    src = self._materialize(tref, f"{step_hint}_mat", steps)
                    return self._emit_js_step(
                        steps, f"field_{step_hint}", step_hint, {"r": tref.typ}, {"r": src}, ft,
                        f"return {{result: inputs.r[{json.dumps(fld)}]}}; ", after_deps, cur_refs,
                    )
                case abt.InjExpr(lbl, payload, as_type):
                    if types.is_opt(as_type) and lbl == "Null":
                        return self._emit_js_step(
                            steps, f"null_{step_hint}", step_hint, {}, {}, as_type,
                            "return {result: null};", after_deps, cur_refs,
                        )
                    if types.is_enum(as_type):
                        return self._emit_js_step(
                            steps, f"enum_{step_hint}", step_hint, {}, {}, as_type,
                            f"return {{result: {json.dumps(lbl)}}};", after_deps, cur_refs,
                        )
                    pref = lower_expr(payload, step_hint, cur_env, cur_refs, after_deps)
                    if types.is_opt(as_type):
                        # `Some` changes the type the ports were read under, so the payload is packed first.
                        return _BindingRef(as_type, source=self._materialize(pref, f"{step_hint}_some", steps))
                    return _BindingRef(as_type, source=pref.source, step_ports=pref.step_ports)
                case abt.RecordExpr(f_exprs):
                    if not f_exprs:
                        return self._emit_js_step(
                            steps, f"unit_{step_hint}", step_hint, {}, {}, types.UNIT,
                            "return {result: null};", after_deps, cur_refs,
                        )
                    in_t: dict[str, types.Type] = {}
                    in_s: dict[str, Any] = {}
                    for fn, fe in f_exprs:
                        fr = lower_expr(fe, f"{step_hint}_{fn}", cur_env, cur_refs)
                        in_t[fn] = fr.typ
                        in_s[fn] = self._materialize(fr, f"{step_hint}_{fn}_m", steps)
                    rec_t = types.RecordT(in_t)
                    fields_js = ", ".join(f"{json.dumps(fn)}: inputs[{json.dumps(fn)}]" for fn in in_t)
                    return self._emit_js_step(
                        steps, f"rec_{step_hint}", step_hint, in_t, in_s, rec_t,
                        f"return {{result: {{{fields_js}}}}};", after_deps, cur_refs,
                    )
                case abt.ListExpr(items, elem_t):
                    in_t = {}
                    in_s = {}
                    for idx, it in enumerate(items):
                        ir = lower_expr(it, f"{step_hint}_{idx}", cur_env, cur_refs)
                        in_t[f"i{idx}"] = ir.typ
                        in_s[f"i{idx}"] = self._materialize(ir, f"{step_hint}_{idx}_m", steps)
                    arr_js = ", ".join(f"inputs.i{idx}" for idx in range(len(items)))
                    lt = types.ListT(elem_t)
                    return self._emit_js_step(
                        steps, f"list_{step_hint}", step_hint, in_t, in_s, lt,
                        f"return {{result: [{arr_js}]}};", after_deps, cur_refs,
                    )
                case abt.AfterExpr(deps, body):
                    return lower_expr(body, step_hint, cur_env, cur_refs, after_deps + deps, need_done)
                case abt.GuardExpr(pred, body):
                    fvs = sorted(abt.free_vars_pred(pred))
                    w_in: dict[str, tuple[str, types.Type]] = {}
                    js_vars: dict[str, str] = {}
                    for fv in fvs:
                        pname = self._fresh("w")
                        w_in[pname] = (self._materialize(cur_refs[fv], f"{step_hint}_w_{fv}", steps), cur_env[fv])
                        js_vars[fv] = f"inputs[{json.dumps(pname)}]"
                    pjs = _PredJs.render(pred, cur_env, js_vars)
                    bref = lower_cond_subwf(body, step_hint, cur_env, cur_refs, after_deps, pjs, w_in)
                    return _BindingRef(types.opt_t(bref.typ), source=bref.source)
                case abt.TolerateExpr(codes, abt.CallExpr(target, args)) if not isinstance(target, abt.Workflow):
                    tpath = self.emit_task(target, tolerate_codes=codes)
                    decl_by_name = {p.name: p for p in target.inputs}
                    step_in: dict[str, Any] = {}
                    for aname, aexpr in args:
                        folded, folded_spec = self._fold_call_arg(aexpr, decl_by_name.get(aname))
                        if folded:
                            if folded_spec is not None:
                                step_in[aname] = folded_spec
                            continue
                        aref = lower_expr(aexpr, f"{step_hint}_{aname}", cur_env, cur_refs)
                        step_in[aname] = self._materialize(aref, f"{step_hint}_{aname}_m", steps)
                    out_names = [o.name for o in target.outputs]
                    sid = self._add_step(
                        steps, step_hint, tpath, step_in, [*out_names, "_exit_code"], after_deps, cur_refs
                    )
                    rec_t = types.RecordT({o.name: o.typ for o in target.outputs})
                    opt_t = types.opt_t(rec_t)
                    chk_in_t: dict[str, types.Type] = {"_exit_code": types.INT}
                    chk_in_s: dict[str, Any] = {"_exit_code": f"{sid}/_exit_code"}
                    req_checks: list[str] = []
                    for o in target.outputs:
                        o_is_opt = isinstance(o.typ, types.SumT) and types.is_opt(o.typ)
                        chk_in_t[o.name] = o.typ if o_is_opt else types.opt_t(o.typ)
                        chk_in_s[o.name] = f"{sid}/{o.name}"
                        if not o_is_opt:
                            req_checks.append(
                                f"if (inputs[{json.dumps(o.name)}] === null) throw new Error('CaptureFailed: {o.name}');"
                            )
                    fjs = ", ".join(f"{json.dumps(o.name)}: inputs[{json.dumps(o.name)}]" for o in target.outputs)
                    check_js = (
                        f"if (inputs._exit_code !== 0) return {{result: null}};"
                        f" {' '.join(req_checks)}"
                        f" return {{result: {{{fjs}}}}};"
                    )
                    return self._emit_js_step(
                        steps, f"tolchk_{step_hint}", f"{step_hint}_tol", chk_in_t, chk_in_s, opt_t, check_js, (), cur_refs
                    )
                case abt.CallExpr(target, args):
                    opaque_in: dict[str, Any] = {}
                    opaque_out: dict[str, Any] = {}
                    add_done = False
                    if isinstance(target, abt.Workflow):
                        reqs.add("SubworkflowFeatureRequirement")
                        out_types = statics.check_workflow(target).output_types
                        add_done = need_done and not out_types
                        tpath = self.emit_workflow(target, is_root=False, emit_done=add_done)
                    else:
                        if isinstance(target, abt.OpaqueTask):
                            if isinstance(target.payload, Mapping) and target.payload.get("is_workflow"):
                                reqs.add("SubworkflowFeatureRequirement")
                            opaque_in, opaque_out = self._opaque_port_types(target.payload)
                        out_types = {o.name: o.typ for o in target.outputs}
                        add_done = need_done and not out_types and not isinstance(target, abt.OpaqueTask)
                        tpath = self.emit_task(target, emit_done=add_done)
                    decl_by_name = {p.name: p for p in target.inputs}
                    step_in = {}
                    for aname, aexpr in args:
                        folded, folded_spec = self._fold_call_arg(aexpr, decl_by_name.get(aname))
                        if folded:
                            if folded_spec is not None:
                                step_in[aname] = folded_spec
                            continue
                        aref = lower_expr(aexpr, f"{step_hint}_{aname}", cur_env, cur_refs)
                        mat = self._materialize(aref, f"{step_hint}_{aname}_m", steps)
                        if (
                            aname in opaque_in
                            and isinstance(aref.typ, types.SumT)
                            and types.is_opt(aref.typ)
                            and self._is_non_null_raw_cwl(opaque_in[aname])
                        ):
                            cast_t = self._raw_cast_tool(
                                f"cast_in_{step_hint}_{aname}",
                                to_cwl_type(aref.typ, f"ci_{aname}"),
                                opaque_in[aname],
                                "if (inputs.v === null) throw new Error('TYPE_MISMATCH'); return {result: inputs.v};",
                            )
                            csid = self._add_step(
                                steps, f"{step_hint}_{aname}_c", cast_t, {"v": mat}, ["result"], (), cur_refs
                            )
                            step_in[aname] = f"{csid}/result"
                        elif aname in opaque_in and self._has_narrow_numeric(opaque_in[aname]):
                            cast_t = self._raw_cast_tool(
                                f"cast_in_{step_hint}_{aname}",
                                to_cwl_type(aref.typ, f"ci_{aname}"),
                                opaque_in[aname],
                            )
                            csid = self._add_step(
                                steps, f"{step_hint}_{aname}_c", cast_t, {"v": mat}, ["result"], (), cur_refs
                            )
                            step_in[aname] = f"{csid}/result"
                        else:
                            step_in[aname] = mat
                    out_names = [*out_types, "_done"] if add_done else list(out_types)
                    sid = self._add_step(steps, step_hint, tpath, step_in, out_names, after_deps, cur_refs)
                    step_ports: dict[str, str] = {}
                    for on in out_types:
                        raw_src = f"{sid}/{on}"
                        if on in opaque_out and self._has_narrow_numeric(opaque_out[on]):
                            cast_t = self._raw_cast_tool(
                                f"cast_out_{step_hint}_{on}",
                                opaque_out[on],
                                to_cwl_type(out_types[on], f"co_{on}"),
                            )
                            csid = self._add_step(
                                steps, f"{step_hint}_{on}_c", cast_t, {"v": raw_src}, ["result"], (), cur_refs
                            )
                            step_ports[on] = f"{csid}/result"
                        else:
                            step_ports[on] = raw_src
                    rec_t = types.RecordT(out_types)
                    return _BindingRef(rec_t, source=f"{sid}/_done" if add_done else None, step_ports=step_ports)
                case abt.CaseExpr(scrutinee, arms):
                    sref = lower_expr(scrutinee, f"{step_hint}_scrut", cur_env, cur_refs, after_deps)
                    assert isinstance(sref.typ, types.SumT)
                    ssrc = self._materialize(sref, f"{step_hint}_smat", steps)
                    scrut_key = self._fresh("scrut")
                    arm_sources: list[str] = []
                    arm_t: types.Type | None = None
                    for arm in arms:
                        pt = sref.typ.arms[arm.label]
                        cond = _PredJs.render(
                            abt.PIsTag(abt.PVar(scrut_key), arm.label),
                            {scrut_key: sref.typ},
                            {scrut_key: f"inputs[{json.dumps(scrut_key)}]"},
                        )
                        aref = lower_cond_subwf(
                            arm.body,
                            f"{step_hint}_{arm.label}",
                            cur_env,
                            cur_refs,
                            (),
                            cond,
                            {scrut_key: (ssrc, sref.typ)},
                            extra_bind=(arm.binder, ssrc, sref.typ, pt),
                        )
                        assert aref.source is not None
                        arm_sources.append(aref.source)
                        arm_t = aref.typ
                    assert arm_t is not None
                    psid = self._emit_pick(steps, step_hint, arm_sources, arm_t)
                    return _BindingRef(arm_t, source=f"{psid}/result")
                case abt.ChooseExpr(branches, default):
                    branch_sources: list[str] = []
                    prev_conds: list[str] = []
                    all_w_in: dict[str, tuple[str, types.Type]] = {}
                    fv_names: dict[str, str] = {}
                    res_t: types.Type | None = None
                    for idx, br in enumerate(branches):
                        fvs = sorted(abt.free_vars_pred(br.pred))
                        js_vars = {}
                        for fv in fvs:
                            if fv not in fv_names:
                                pname = self._fresh("c")
                                fv_names[fv] = pname
                                all_w_in[pname] = (
                                    self._materialize(cur_refs[fv], f"{step_hint}_c_{fv}", steps),
                                    cur_env[fv],
                                )
                            js_vars[fv] = f"inputs[{json.dumps(fv_names[fv])}]"
                        pjs = _PredJs.render(br.pred, cur_env, js_vars)
                        neg_prev = " && ".join(f"!({c})" for c in prev_conds)
                        cond = f"({neg_prev}) && ({pjs})" if neg_prev else pjs
                        bref = lower_cond_subwf(
                            br.body, f"{step_hint}_b{idx}", cur_env, cur_refs, after_deps, cond, dict(all_w_in)
                        )
                        assert bref.source is not None
                        branch_sources.append(bref.source)
                        res_t = bref.typ
                        prev_conds.append(pjs)
                    def_cond = " && ".join(f"!({c})" for c in prev_conds) if prev_conds else "true"
                    dref = lower_cond_subwf(
                        default, f"{step_hint}_def", cur_env, cur_refs, after_deps, def_cond, dict(all_w_in)
                    )
                    assert dref.source is not None
                    branch_sources.append(dref.source)
                    res_t = res_t or dref.typ
                    psid = self._emit_pick(steps, f"choose_{step_hint}", branch_sources, res_t)
                    return _BindingRef(res_t, source=f"{psid}/result")
                case abt.MapExpr(binder, body, over):
                    reqs.add("ScatterFeatureRequirement")
                    reqs.add("SubworkflowFeatureRequirement")
                    return self._lower_map(
                        binder, body, over, step_hint, cur_env, cur_refs, after_deps, steps, lower_expr
                    )
                case abt.FlattenExpr(inner):
                    iref = lower_expr(inner, f"{step_hint}_fl", cur_env, cur_refs)
                    assert isinstance(iref.typ, types.ListT) and isinstance(iref.typ.elem, types.ListT)
                    crossed = self._crossed(iref, steps)
                    read_once = isinstance(inner, abt.MapExpr) or (
                        isinstance(inner, abt.Var) and isinstance(bound.get(inner.name), abt.MapExpr)
                        and readers[inner.name] == 1
                    )
                    if crossed is not None and read_once and not after_deps:
                        steps[crossed]["scatterMethod"] = "flat_crossproduct"
                        return _BindingRef(iref.typ.elem, source=iref.source, step_ports=iref.step_ports)
                    src = self._materialize(iref, f"{step_hint}_fl_m", steps)
                    return self._emit_js_step(
                        steps,
                        f"flat_{step_hint}",
                        step_hint,
                        {"xs": iref.typ},
                        {"xs": src},
                        iref.typ.elem,
                        "var out=[]; for (var i=0;i<inputs.xs.length;i++) out=out.concat(inputs.xs[i]); return {result: out};",
                        after_deps,
                        cur_refs,
                    )
                case abt.ZipExpr(lists):
                    lrefs = [lower_expr(le, f"{step_hint}_z{i}", cur_env, cur_refs) for i, le in enumerate(lists)]
                    in_t = {f"l{i}": r.typ for i, r in enumerate(lrefs)}
                    in_s = {f"l{i}": self._materialize(r, f"{step_hint}_z{i}_m", steps) for i, r in enumerate(lrefs)}
                    rec_t = types.RecordT({f"_{i}": r.typ.elem for i, r in enumerate(lrefs)
                                          if isinstance(r.typ, types.ListT)})
                    out_t = types.ListT(rec_t)
                    len_chk = " ".join(
                        f"if (inputs.l{i}.length !== n) throw new Error('LENGTH_MISMATCH');" for i in range(1, len(lrefs))
                    )
                    rec_js = ", ".join(f"'_{i}': inputs.l{i}[k]" for i in range(len(lrefs)))
                    js = f"var n=inputs.l0.length; {len_chk} var out=[]; for (var k=0;k<n;k++) out.push({{{rec_js}}}); return {{result: out}};"
                    return self._emit_js_step(steps, f"zip_{step_hint}", step_hint, in_t, in_s, out_t, js, after_deps, cur_refs)
                case abt.ProductExpr(lists):
                    lrefs = [lower_expr(le, f"{step_hint}_p{i}", cur_env, cur_refs) for i, le in enumerate(lists)]
                    in_t = {f"l{i}": r.typ for i, r in enumerate(lrefs)}
                    in_s = {f"l{i}": self._materialize(r, f"{step_hint}_p{i}_m", steps) for i, r in enumerate(lrefs)}
                    rec_t = types.RecordT({f"_{i}": r.typ.elem for i, r in enumerate(lrefs)
                                          if isinstance(r.typ, types.ListT)})
                    out_t = types.ListT(rec_t)
                    names = ", ".join(f"inputs.l{i}" for i in range(len(lrefs)))
                    js = (
                        f"var arrs=[{names}]; var acc=[{{}}];"
                        " for (var d=0;d<arrs.length;d++){ var next=[];"
                        " for (var a=0;a<acc.length;a++){ for (var b=0;b<arrs[d].length;b++){"
                        " var o=Object.assign({}, acc[a]); o['_'+d]=arrs[d][b]; next.push(o); }} acc=next; }"
                        " return {result: acc};"
                    )
                    return self._emit_js_step(steps, f"prod_{step_hint}", step_hint, in_t, in_s, out_t, js, after_deps, cur_refs)
                case abt.GroupByExpr(inner, key):
                    iref = lower_expr(inner, f"{step_hint}_gb", cur_env, cur_refs)
                    assert isinstance(iref.typ, types.ListT) and isinstance(iref.typ.elem, types.RecordT)
                    out_t = types.ListT(types.RecordT({"key": iref.typ.elem.fields[key], "items": iref.typ}))
                    src = self._materialize(iref, f"{step_hint}_gb_m", steps)
                    js = (
                        "var order=[], groups=Object.create(null); for (var i=0;i<inputs.xs.length;i++){"
                        f" var it=inputs.xs[i], k=it[{json.dumps(key)}], sk=String(k);"
                        " if (!(sk in groups)) { order.push(sk); groups[sk]={key: k, items: []}; }"
                        " groups[sk].items.push(it); }"
                        " return {result: order.map(function(sk){ return groups[sk]; })};"
                    )
                    return self._emit_js_step(
                        steps, f"gb_{step_hint}", step_hint, {"xs": iref.typ}, {
                            "xs": src}, out_t, js, after_deps, cur_refs
                    )
                case abt.JoinExpr(left, right, lk, rk):
                    lref = lower_expr(left, f"{step_hint}_jl", cur_env, cur_refs)
                    rref = lower_expr(right, f"{step_hint}_jr", cur_env, cur_refs)
                    assert isinstance(lref.typ, types.ListT) and isinstance(lref.typ.elem, types.RecordT)
                    assert isinstance(rref.typ, types.ListT) and isinstance(rref.typ.elem, types.RecordT)
                    out_t = types.ListT(
                        types.RecordT({"key": lref.typ.elem.fields[lk], "left": lref.typ.elem, "right": rref.typ.elem})
                    )
                    lsrc = self._materialize(lref, f"{step_hint}_jl_m", steps)
                    rsrc = self._materialize(rref, f"{step_hint}_jr_m", steps)
                    js = (
                        "var idx=Object.create(null); for (var j=0;j<inputs.rs.length;j++){"
                        f" var r=inputs.rs[j], sk=String(r[{json.dumps(rk)}]);"
                        " if (!(sk in idx)) idx[sk]=[]; idx[sk].push(r); }"
                        " var out=[]; for (var i=0;i<inputs.ls.length;i++){"
                        f" var l=inputs.ls[i], k=l[{json.dumps(lk)}], hits=idx[String(k)]||[];"
                        " for (var h=0;h<hits.length;h++) out.push({key: k, left: l, right: hits[h]}); }"
                        " return {result: out};"
                    )
                    return self._emit_js_step(
                        steps, f"join_{step_hint}", step_hint, {"ls": lref.typ, "rs": rref.typ},
                        {"ls": lsrc, "rs": rsrc}, out_t, js, after_deps, cur_refs,
                    )
                case abt.TolerateExpr() | abt.LoopExpr():
                    raise AssertionError(f"Unsupported expr reached lowering: {expr}")
                case _:
                    assert_never(expr)

        for b in wf.bindings:
            bref = lower_expr(
                b.expr, sanitize_ident(b.meta.step_id), env_types, env_refs,
                need_done=(emit_done or b.var in after_targets),
            )
            env_types[b.var] = bref.typ
            env_refs[b.var] = bref

        cwl_outputs: dict[str, Any] = {}
        for oname, oexpr in wf.outputs:
            oref = lower_expr(oexpr, f"out_{oname}", env_types, env_refs)
            osrc = self._materialize(oref, f"out_{oname}_m", steps)
            cwl_outputs[oname] = {
                "type": to_cwl_type(oref.typ, f"wf_out_{oname}"),
                "outputSource": osrc,
            }
        if emit_done and not cwl_outputs:
            dref = self._emit_js_step(
                steps, f"done_{wf.name}", "_done", {}, {}, types.UNIT,
                "return {result: null};", tuple(b.var for b in wf.bindings), env_refs,
            )
            cwl_outputs["_done"] = {"type": "null", "outputSource": dref.source}

        doc: dict[str, Any] = {
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "requirements": [{"class": r} for r in sorted(reqs)],
            "inputs": cwl_inputs,
            "outputs": cwl_outputs,
            "steps": {
                k: (v | {"run": str(v["run"]).removeprefix("_tools/")}) if not is_root else v
                for k, v in steps.items()
            },
        }
        if is_root:
            root_name = f"{sanitize_ident(wf.name)}.cwl"
            self._files[root_name] = dump_cwl(doc)
            return root_name
        return self._tool_file(f"wf_{wf.name}{'_done' if emit_done else ''}", doc)

    def _lower_map(
        self,
        binder: str,
        body: abt.Expr,
        over: abt.Expr,
        step_hint: str,
        cur_env: Mapping[str, types.Type],
        cur_refs: Mapping[str, _BindingRef],
        after_deps: tuple[str, ...],
        steps: dict[str, dict[str, Any]],
        lower_expr: Any,
    ) -> _BindingRef:
        """A map runs the steps its body makes, scattered over the lists it walks; a body CWL cannot scatter runs as
        a sub-workflow per item. Inside a map being scattered, the body is lowered once with its item bound to
        placeholders for the list it walks (a zip walks its lists as columns); a list taken from an enclosing item is
        no new loop, and its body may only read that item's columns."""
        if self._loops is None:
            files = dict(self._files)
            counter = self._counter
            before = set(steps)
            self._loops = []
            try:
                ref = self._lower_map(binder, body, over, step_hint, cur_env, cur_refs, after_deps, steps, lower_expr)
                scattered: _BindingRef | None = self._scatter(steps, [sid for sid in steps if sid not in before], ref)
            except _NotScattered:
                scattered = None
            finally:
                self._loops = None
            if scattered is not None:
                return scattered
            for sid in [sid for sid in steps if sid not in before]:
                del steps[sid]
            self._files.clear()
            self._files.update(files)
            self._counter = counter
            oref = lower_expr(over, f"{step_hint}_over", cur_env, cur_refs)
            assert isinstance(oref.typ, types.ListT)
            elem_t = oref.typ.elem
            osrc = self._materialize(oref, f"{step_hint}_over_m", steps)

            fvs = sorted((abt.free_vars_expr(body) - {binder}) & set(cur_env))
            sub_inputs = [abt.PortDecl(binder, elem_t), *(abt.PortDecl(fv, cur_env[fv]) for fv in fvs)]
            sub_name = f"{step_hint}_map_{self._fresh('m')}"
            sub_wf = abt.Workflow(
                sub_name,
                tuple(sub_inputs),
                (abt.Binding("_res", body, abt.StepMeta("body")),),
                (("result", abt.Var("_res")),),
            )
            sub_checked = statics.check_workflow(sub_wf)
            assert sub_checked.ok
            res_elem_t = sub_checked.output_types["result"]
            sub_path = self.emit_workflow(sub_wf, is_root=False)
            step_in: dict[str, Any] = {binder: osrc}
            for fv in fvs:
                step_in[fv] = self._materialize(cur_refs[fv], f"{step_hint}_cap_{fv}", steps)
            sid = self._add_step(steps, step_hint, sub_path, step_in, ["result"], after_deps, cur_refs, scatter=binder)
            return _BindingRef(types.ListT(res_elem_t), source=f"{sid}/result")
        if isinstance(over, abt.ZipExpr):
            zipped = [lower_expr(item, f"{step_hint}_z{i}", cur_env, cur_refs) for i, item in enumerate(over.lists)]
            columns = {f"_{i}": self._materialize(r, f"{step_hint}_z{i}_m", steps) for i, r in enumerate(zipped)}
            fields = {f"_{i}": r.typ.elem for i, r in enumerate(zipped) if isinstance(r.typ, types.ListT)}
            walked = _BindingRef(types.ListT(types.RecordT(fields)), step_ports=columns)
        else:
            walked = lower_expr(over, f"{step_hint}_over", cur_env, cur_refs)
        assert isinstance(walked.typ, types.ListT)
        env = {**cur_env, binder: walked.typ.elem}
        if any(self._loops_of(src, steps) for src in walked.sources()):
            step_count = len(steps)
            row = _BindingRef(walked.typ.elem, source=walked.source, step_ports=walked.step_ports)
            body_ref = lower_expr(body, step_hint, env, {**cur_refs, binder: row}, after_deps)
            read = set(body_ref.sources())
            if len(steps) != step_count or not read or not read <= set(walked.sources()):
                raise _NotScattered
            return _BindingRef(types.ListT(body_ref.typ), source=body_ref.source, step_ports=body_ref.step_ports)
        index = len(self._loops)
        mark = f"{_LOOP}{index}"
        if walked.step_ports is None:
            assert walked.source is not None
            item = _BindingRef(walked.typ.elem, source=mark)
            self._loops.append({mark: walked.source})
        else:
            item = _BindingRef(walked.typ.elem, step_ports={field: f"{mark}.{field}" for field in walked.step_ports})
            self._loops.append({f"{mark}.{field}": column for field, column in walked.step_ports.items()})
        body_ref = lower_expr(body, step_hint, env, {**cur_refs, binder: item}, after_deps)
        results = body_ref.sources()
        if not results or any(":" in src or index not in self._loops_of(src, steps) for src in results):
            raise _NotScattered
        return _BindingRef(types.ListT(body_ref.typ), source=body_ref.source, step_ports=body_ref.step_ports)

    def _loops_of(self, source: str, steps: Mapping[str, Mapping[str, Any]]) -> frozenset[int]:
        """The loops a source carries: its own placeholder's, or those of every source its step reads."""
        if source.startswith(_LOOP):
            return frozenset({int(source.removeprefix(_LOOP).replace(":", ".").split(".")[0])})
        step = steps.get(source.split("/")[0]) if "/" in source else None
        if step is None:
            return frozenset()
        return frozenset().union(*(self._loops_of(src, steps) for _, src in _in_sources(step)))

    def _scatter(self, steps: dict[str, dict[str, Any]], made: list[str], ref: _BindingRef) -> _BindingRef:
        """Scatter each step a map made over the inputs that carry its loops: one loop walks its inputs together
        (`dotproduct`); nested loops, one input each, cross (`nested_crossproduct`, outer first). Then every
        placeholder becomes the array it stands for."""
        assert self._loops is not None
        real = {mark: array for loop in self._loops for mark, array in loop.items()}
        for sid in made:
            step = steps[sid]
            carried = {port: self._loops_of(src, steps) for port, src in _in_sources(step)}
            carried = {port: loops for port, loops in carried.items() if loops}
            if not carried:
                continue
            if "when" in step or None in carried:
                raise _NotScattered
            loops = sorted(frozenset().union(*carried.values()))
            ports = sorted(port for port in carried if port is not None)
            if len(loops) > 1:
                by_loop = {min(found): port for port, found in carried.items() if port is not None and len(found) == 1}
                if len(by_loop) != len(carried) or sorted(by_loop) != loops:
                    raise _NotScattered
                ports = [by_loop[index] for index in loops]
            step["scatter"] = ports[0] if len(ports) == 1 else ports
            if len(ports) > 1:
                step["scatterMethod"] = "dotproduct" if len(loops) == 1 else "nested_crossproduct"
        for sid in made:
            for port, spec in steps[sid]["in"].items():
                if isinstance(spec, str) and spec.startswith(_LOOP):
                    mark, *fields = spec.split(":")
                    read = "".join(f"[{json.dumps(field)}]" for field in fields)
                    field_read = {"source": real[mark], "valueFrom": f"$(self{read})"}
                    steps[sid]["in"][port] = field_read if fields else real[mark]
        return _BindingRef(
            ref.typ,
            source=real.get(ref.source, ref.source) if ref.source is not None else None,
            step_ports={field: real.get(src, src) for field, src in ref.step_ports.items()} if ref.step_ports else None,
        )

    def _crossed(self, ref: _BindingRef, steps: Mapping[str, Mapping[str, Any]]) -> str | None:
        """The one step that crosses two loops (`nested_crossproduct`) every source of `ref` comes from, if any."""
        sids = {src.split("/")[0] for src in ref.sources() if "/" in src}
        if self._loops is not None or len(sids) != 1 or not all("/" in src for src in ref.sources()):
            return None
        step = steps.get(next(iter(sids)))
        crossed = step is not None and step.get("scatterMethod") == "nested_crossproduct" and len(step["scatter"]) == 2
        return next(iter(sids)) if crossed else None

    def _wrap_pass(
        self,
        step_hint: str,
        ref: _BindingRef,
        cur_refs: Mapping[str, _BindingRef],
        after_deps: tuple[str, ...],
        steps: dict[str, dict[str, Any]],
    ) -> _BindingRef:
        src = self._materialize(ref, f"{step_hint}_pass_m", steps)
        return self._emit_js_step(
            steps, f"pass_{step_hint}", step_hint, {"v": ref.typ}, {"v": src},
            ref.typ, "return {result: inputs.v};", after_deps, cur_refs,
        )

    def _emit_pick(
        self, steps: dict[str, dict[str, Any]], hint: str, sources: list[str], res_t: types.Type
    ) -> str:
        psid = self._fresh(f"{hint}_pick")
        if res_t == types.UNIT:
            pick_t = self._expr_tool(f"pick_{hint}", {"v": types.ListT(types.ANY)},
                                     types.UNIT, "return {result: null};")
            pick_mode = "all_non_null"
        elif isinstance(res_t, types.SumT) and types.is_opt(res_t):
            pick_t = self._expr_tool(
                f"pick_{hint}",
                {"v": types.ListT(res_t.arms["Some"])},
                res_t,
                "return {result: inputs.v.length > 0 ? inputs.v[0] : null};",
            )
            pick_mode = "all_non_null"
        else:
            pick_t = self._expr_tool(f"pick_{hint}", {"v": res_t}, res_t, "return {result: inputs.v};")
            pick_mode = "first_non_null"
        steps[psid] = {
            "run": pick_t,
            "in": {"v": {"source": sources, "pickValue": pick_mode}},
            "out": ["result"],
        }
        return psid

    def _materialize(self, ref: _BindingRef, hint: str, steps: dict[str, dict[str, Any]]) -> str:
        """`ref` as one CWL source: a record kept as its ports, or a list of them kept as columns, is packed once."""
        if ref.source is not None:
            return ref.source
        assert ref.step_ports is not None
        depth = 0
        rec_t = ref.typ
        while isinstance(rec_t, types.ListT):
            depth += 1
            rec_t = rec_t.elem
        assert isinstance(rec_t, types.RecordT)
        if not rec_t.items:
            uref = self._emit_js_step(steps, f"unit_{hint}", hint, {}, {}, types.UNIT, "return {result: null};", (), {})
            assert uref.source is not None
            return uref.source
        in_t: dict[str, types.Type] = {}
        for field, field_t in rec_t.items:
            for _ in range(depth):
                field_t = types.ListT(field_t)
            in_t[field] = field_t
        fjs = ", ".join(f"{json.dumps(k)}: inputs[{json.dumps(k)}]" for k in in_t)
        zip_js = (
            "function zip(c, d) { if (d === 0) return c; var ks = Object.keys(c), out = [];"
            " for (var i = 0; i < c[ks[0]].length; i++) { var row = {};"
            " for (var j = 0; j < ks.length; j++) row[ks[j]] = c[ks[j]][i]; out.push(zip(row, d - 1)); }"
            " return out; }"
        )
        pref = self._emit_js_step(
            steps, f"pack_{hint}", hint, in_t, dict(ref.step_ports), ref.typ,
            f"{zip_js} return {{result: zip({{{fjs}}}, {depth})}};", (), {},
        )
        assert pref.source is not None
        return pref.source

    def _add_step(
        self,
        steps: dict[str, dict[str, Any]],
        hint: str,
        run_path: str,
        in_map: Mapping[str, Any],
        outs: list[str],
        after_deps: tuple[str, ...],
        cur_refs: Mapping[str, _BindingRef],
        when_js: str | None = None,
        when_in: Mapping[str, tuple[str, types.Type]] | None = None,
        scatter: str | None = None,
        in_tools_dir: bool = False,
    ) -> str:
        sid = sanitize_ident(hint)
        if sid in steps:
            sid = f"{sid}_{self._fresh('s')}"
        step_in = dict(in_map)
        if when_in:
            for k, (src, _) in when_in.items():
                step_in.setdefault(k, src)
        after_guards: list[str] = []
        for idx, dep in enumerate(after_deps):
            if dep in cur_refs:
                dref = cur_refs[dep]
                dsrc = dref.source if dref.source is not None else next(iter((dref.step_ports or {}).values()), None)
                if dsrc is not None:
                    akey = f"_after_{idx}"
                    step_in[akey] = dsrc
                    after_guards.append(f"(inputs[{json.dumps(akey)}] === null || true)")
        if after_guards:
            ag_js = " && ".join(after_guards)
            when_js = f"({when_js}) && ({ag_js})" if when_js is not None else ag_js
        rel_run = run_path.removeprefix("_tools/") if in_tools_dir else run_path
        sdoc: dict[str, Any] = {"run": rel_run, "in": step_in, "out": outs}
        if scatter is not None:
            sdoc["scatter"] = scatter
        if when_js is not None:
            sdoc["when"] = f"$({when_js})"
        steps[sid] = sdoc
        return sid


class CwlBackdoor:
    """CWL v1.2 back door enforcing injectivity and closed capability checks."""

    target: str = "cwl"

    def check_type(self, typ: types.Type) -> tuple[diagnostics.Diagnostic, ...]:
        """Check representation injectivity of `typ` on CWL v1.2."""
        return check_cwl_type(typ)

    def compile(self, workflow: abt.Workflow) -> TargetReport:
        """Audit injectivity & capabilities, then emit multi-file standard CWL v1.2."""
        diags: list[diagnostics.Diagnostic] = []
        relocated: dict[int, str] = {}
        audit_cwl_workflow(workflow, diags, relocated)
        if diags:
            return Refused(tuple(diags))
        files: dict[str, str] = {}
        root_file = _CwlLowering(files, relocated).emit_workflow(workflow, is_root=True)
        return Lowered(Artifact("cwl", root_file, files))
