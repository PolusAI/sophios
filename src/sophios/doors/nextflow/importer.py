"""Nextflow DSL2 (v1 & typed v2) importer backed by `nf-lang` `ScriptParser` (HARD ban on DSL1)."""
from collections.abc import Mapping
from dataclasses import dataclass, replace
import glob
import math
from pathlib import Path
import re
import shlex
import textwrap
from typing import Any

from sophios import diagnostics
from sophios.doors.protocols import sanitize_ident
from sophios.kernel.step_outputs import bind_step_outputs
from sophios.kernel import abt, statics, types
from ._jvm import CompanionConfig, ProcessConfig, extract_nf_ast, has_nextflow_jvm, read_companion_config, unit_texts
from ._opaque_lift import (
    BRACE_GLOB_RE,
    BRACE_PATH_OUT_T,
    META_VAL_T,
    OPAQUE_PATH_OPT_T,
    build_module_bundle,
    is_always_true_when,
    lower_opaque_workflow,
)
from ._reimport import try_reimport_sophios_module
from .codec import decode_nextflow, nf_diag

__all__ = ["NextflowImporter", "has_nextflow_jvm", "split_nf_ref"]

_GLOB_META_RE = re.compile(r"[*?\[\]]")
_PASTED_SCRIPT = ".sophios_script"
_BIN_ON_PATH = 'chmod -R +x bin\nexport PATH="$PWD/bin:$PATH"\n'
_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)-?\s*[\"'\\]?[A-Za-z_]")
_QUOTE_IN_COMMENT_RE = re.compile(r"(^|\s)#[^\n]*[\"']")


def split_nf_ref(ref: str) -> tuple[str, str]:
    """Split `FILE.nf#NAME` into file and name; any other reference, `#` in a folder name included, stays whole."""
    head, sep, name = ref.rpartition("#")
    if sep and head.endswith(".nf"):
        return head, name
    return ref, ""


class CalledBinaryError(ValueError):
    """A process calls a program in `bin/` that is not text, so no task or bundle can carry it."""


@dataclass(frozen=True, slots=True)
class _ProcSpec:
    task: abt.Task
    untyped_vals: frozenset[str] = frozenset()
    channel_groups: tuple[tuple[str, ...], ...] = ()
    notes: tuple[diagnostics.Diagnostic, ...] = ()
    script: abt.Template | None = None


def _is_param_ref(node: Mapping[str, Any]) -> bool:
    """True for the AST of `params.NAME`."""
    obj = node.get("obj") or {}
    return node.get("k") == "Prop" and obj.get("k") == "Var" and obj.get("name") == "params"


def _is_value_of_param_ref(node: Mapping[str, Any]) -> bool:
    """True for the AST of `Channel.value(params.NAME)`."""
    obj = node.get("obj") or {}
    names_channel = obj.get("name") in ("Channel", "channel") or node.get("owner") in ("Channel", "channel")
    if node.get("k") not in ("Call", "StaticCall") or node.get("method") != "value" or not names_channel:
        return False
    _, args = _split_call_args(node)
    return len(args) == 1 and _is_param_ref(args[0])


def _param_ref_name(node: Mapping[str, Any]) -> str:
    """The NAME of a `params.NAME` AST node."""
    return str(_const_val(node.get("prop"))[1])


def _decline_note(what: str, reason: str) -> diagnostics.Diagnostic:
    """A NOTE saying why `what` stays a Nextflow-only task instead of being lifted."""
    return diagnostics.Diagnostic(
        diagnostics.Severity.NOTE,
        diagnostics.Code.E301,
        f"{what} stays Nextflow-only: {reason}",
        fix="Nextflow runs it unchanged; the importer lifts only shapes it can run identically.",
        target="nextflow",
    )


def _shebang_argv(script: str) -> tuple[str, ...] | None:
    """The interpreter a script names on its first line, as an argv, or None without a shebang."""
    lines = script.lstrip().splitlines()
    if not lines or not lines[0].startswith("#!"):
        return None
    return tuple(shlex.split(lines[0][2:]))


def _is_shell(argv: tuple[str, ...]) -> bool:
    """True when `argv` runs bash or sh, directly or through `env`."""
    names = [Path(word).name for word in argv[:2]]
    return bool(names) and (names[0] in ("bash", "sh") or (names[0] == "env" and names[-1] in ("bash", "sh")))


def _names_any(script: str, names: tuple[str, ...]) -> bool:
    """True when the script text names one of `names` as a whole word."""
    return any(re.search(rf"(?<![\w./-]){re.escape(name)}(?![\w-])", script) for name in names)


def _must_be_pasted(tmpl: abt.Template) -> bool:
    """True when an env variable cannot stand in for an interpolation: not shell, a heredoc, a quote in a comment."""
    literal = "".join(seg for seg in tmpl if isinstance(seg, str))
    if all(isinstance(seg, str) for seg in tmpl):
        return False
    shebang = _shebang_argv(literal)
    not_shell = shebang is not None and not _is_shell(shebang)
    return not_shell or bool(_HEREDOC_RE.search(literal)) or bool(_QUOTE_IN_COMMENT_RE.search(literal))


def _dedent_template(tmpl: abt.Template) -> abt.Template:
    """Dedent a script template as one text, keeping each port reference in its place."""
    marked = "".join(seg if isinstance(seg, str) else f"\x00{idx}\x00" for idx, seg in enumerate(tmpl))
    pieces = re.split(r"\x00(\d+)\x00", textwrap.dedent(marked))
    dedented: list[str | abt.PortRef] = []
    for idx, piece in enumerate(pieces):
        if idx % 2 == 1:
            dedented.append(tmpl[int(piece)])
        elif piece:
            dedented.append(piece)
    return tuple(dedented)


def _const_val(expr: Any) -> tuple[bool, Any]:
    if not isinstance(expr, Mapping):
        return False, None
    kind = expr.get("k")
    if kind == "Const":
        return True, expr.get("v")
    if kind == "Neg":
        ok, inner = _const_val(expr.get("expr"))
        return (True, -inner) if ok and isinstance(inner, (int, float)) else (False, None)
    if kind == "List":
        items = [_const_val(it) for it in expr.get("items", ())]
        return (True, [v for _, v in items]) if all(ok for ok, _ in items) else (False, None)
    if kind == "Map":
        out: dict[str, Any] = {}
        for entry in expr.get("entries", ()):
            ok_k, kv = _const_val(entry.get("key"))
            ok_v, vv = _const_val(entry.get("val"))
            if not (ok_k and ok_v):
                return False, None
            out[str(kv)] = vv
        return True, out
    return False, None


def _map_v2_type(tnode: Any, records: Mapping[str, types.RecordT]) -> tuple[types.Type, bool]:
    """Map an `nf-lang` v2 `ClassNode` descriptor to `(Kernel Type, is_portable)`."""
    if not isinstance(tnode, Mapping):
        return types.ANY, False
    name = str(tnode.get("name") or "Object")
    gens = tnode.get("generics") or []
    nullable = bool(tnode.get("nullable"))

    if name in ("Channel", "Value") and gens:
        inner_t, ok = _map_v2_type(gens[0], records)
        return (types.opt_t(inner_t) if nullable else inner_t), ok

    portable = True
    base_t: types.Type
    if name in ("Boolean", "boolean"):
        base_t = types.BOOL
    elif name in ("Integer", "Long", "int", "long"):
        base_t = types.INT
    elif name in ("Float", "Double", "BigDecimal", "float", "double"):
        base_t = types.FLOAT
    elif name == "String":
        base_t = types.STRING
    elif name == "Path":
        base_t = types.FileT()
    elif name in ("List", "Bag", "Set", "Iterable"):
        elem_t, elem_ok = _map_v2_type(gens[0], records) if gens else (types.ANY, False)
        base_t = types.ListT(elem_t)
        portable = elem_ok
    elif name == "Map":
        val_t, val_ok = _map_v2_type(gens[-1], records) if gens else (types.ANY, False)
        base_t = types.MapT(val_t)
        portable = val_ok
    elif name in records:
        base_t = records[name]
    elif name == "Tuple" and gens:
        fields: dict[str, types.Type] = {}
        for idx, g in enumerate(gens):
            gt, gok = _map_v2_type(g, records)
            fields[f"_{idx}"] = gt
            portable = portable and gok
        base_t = types.RecordT(fields)
    else:
        base_t = types.ANY
        portable = False

    if nullable and base_t != types.ANY:
        return types.opt_t(base_t), portable
    return base_t, portable


def _py_default_to_val(raw: Any, typ: types.Type) -> abt.Val | None:
    if raw is None:
        if isinstance(typ, types.SumT) and types.is_opt(typ):
            return abt.InjVal("Null", abt.UNIT_VAL)
        return None
    if isinstance(typ, types.SumT) and types.is_opt(typ):
        inner = _py_default_to_val(raw, typ.arms["Some"])
        return abt.InjVal("Some", inner) if inner is not None else None
    try:
        if isinstance(typ, types.FileT) and isinstance(raw, str):
            p = Path(raw)
            return abt.FileVal(raw, p.name or raw, "")
        if isinstance(typ, types.DirT) and isinstance(raw, str):
            return abt.DirVal(raw, ())
        return decode_nextflow(raw, typ)
    except (ValueError, KeyError, TypeError):
        return None


def _infer_type_from_py(raw: Any) -> types.Type | None:
    if isinstance(raw, bool):
        return types.BOOL
    if isinstance(raw, int):
        return types.INT
    if isinstance(raw, float):
        return types.FLOAT
    if isinstance(raw, str):
        return types.STRING
    if isinstance(raw, list) and raw:
        et = _infer_type_from_py(raw[0])
        return types.ListT(et) if et is not None else None
    if isinstance(raw, Mapping):
        if raw.get("class") == "File":
            return types.FileT()
        if raw.get("class") == "Directory":
            return types.DirT()
    return None


def _split_call_args(call_expr: Mapping[str, Any]) -> tuple[dict[str, Mapping[str, Any]], list[Mapping[str, Any]]]:
    named: dict[str, Mapping[str, Any]] = {}
    pos: list[Mapping[str, Any]] = []
    for item in (call_expr.get("args") or {}).get("items", ()):
        if isinstance(item, Mapping) and item.get("k") == "NamedArgs":
            for entry in item.get("entries", ()):
                ok, kv = _const_val(entry.get("key"))
                if ok and isinstance(kv, str) and isinstance(entry.get("val"), Mapping):
                    named[kv] = entry["val"]
        elif isinstance(item, Mapping):
            pos.append(item)
    return named, pos


def _expr_to_template(
    expr: Mapping[str, Any], port_types: Mapping[str, types.Type]
) -> abt.Template | None:
    kind = expr.get("k")
    if kind == "Const" and isinstance(expr.get("v"), str):
        return (str(expr["v"]),) if expr["v"] else ()
    if kind != "GStr":
        return None
    strings = [str(s) for s in expr.get("strings", ())]
    values = list(expr.get("values", ()))
    parts: list[str | abt.PortRef] = []
    for idx, val_node in enumerate(values):
        if idx < len(strings) and strings[idx]:
            parts.append(strings[idx])
        if not isinstance(val_node, Mapping):
            return None
        vk = val_node.get("k")
        if vk == "Var":
            vname = str(val_node.get("name") or "")
            if vname not in port_types:
                return None
            parts.append(abt.PortRef(vname))
        elif vk == "Prop":
            obj = val_node.get("obj") or {}
            ok_p, prop = _const_val(val_node.get("prop"))
            if not (ok_p and isinstance(prop, str) and obj.get("k") == "Var"):
                return None
            oname = str(obj.get("name") or "")
            if oname == "task" and prop == "cpus":
                parts.append(abt.PortRef("runtime", "cores"))
            elif oname in port_types:
                pt = port_types[oname]
                base = pt.arms["Some"] if isinstance(pt, types.SumT) and types.is_opt(pt) else pt
                if isinstance(base, types.FileT) and prop in ("name", "basename"):
                    parts.append(abt.PortRef(oname, "basename"))
                elif isinstance(base, types.FileT) and prop in ("baseName", "simpleName", "nameroot"):
                    parts.append(abt.PortRef(oname, "nameroot"))
                elif isinstance(base, types.FileT) and prop == "nameext":
                    parts.append(abt.PortRef(oname, "nameext"))
                elif isinstance(base, types.RecordT) and prop in base.fields:
                    parts.append(abt.PortRef(oname, prop))
                else:
                    return None
            else:
                return None
        elif (
            vk == "Call"
            and val_node.get("method") == "toMega"
            and (val_node.get("obj") or {}).get("k") == "Prop"
            and ((val_node["obj"].get("obj") or {}).get("name") == "task")
            and _const_val(val_node["obj"].get("prop")) == (True, "memory")
        ):
            parts.append(abt.PortRef("runtime", "memory"))
        else:
            return None
    if len(strings) > len(values) and strings[-1]:
        parts.append(strings[-1])
    return tuple(parts)


def _is_path_ref(seg: abt.PortRef, port_types: Mapping[str, types.Type]) -> bool:
    """True when `seg` names a whole path input, which Nextflow escapes instead of leaving bare."""
    if seg.field is not None:
        return False
    port_type = port_types.get(seg.port)
    if isinstance(port_type, types.SumT) and types.is_opt(port_type):
        port_type = port_type.arms["Some"]
    return isinstance(port_type, (types.FileT, types.DirT, types.ListT))


def _template_to_env_script(
    tmpl: abt.Template, port_types: Mapping[str, types.Type], args_port: str | None = None
) -> tuple[str, tuple[tuple[str, abt.Template], ...]]:
    """Lower a GString script `Template` to dedented `ScriptTask.body` text plus `__SOPHIOS_NF_i` env bindings.

    A bare val stays bare and a bare path stays quoted, as Nextflow renders them. `args_port` names a list port
    that reaches the script as its arguments.
    """
    chunks: list[str] = []
    ref_vars: dict[abt.PortRef, str] = {}
    env_bindings: list[tuple[str, abt.Template]] = []
    quote: str | None = None
    escaped = False
    for seg in tmpl:
        if isinstance(seg, str):
            chunks.append(seg)
            for ch in seg:
                if quote == "'":
                    if ch == "'":
                        quote = None
                elif escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif quote is None and ch in ("'", '"'):
                    quote = ch
                elif quote == '"' and ch == '"':
                    quote = None
        elif seg.port == args_port:
            if quote == "'":
                chunks.append("'\"$*\"'")
            elif quote == '"':
                chunks.append("$*")
            else:
                chunks.append('"$@"')
        else:
            env_name = ref_vars.get(seg)
            if env_name is None:
                env_name = f"__SOPHIOS_NF_{len(env_bindings)}"
                ref_vars[seg] = env_name
                env_bindings.append((env_name, (seg,)))
            if quote == "'":
                chunks.append(f"'\"${{{env_name}}}\"'")
            elif quote == '"':
                chunks.append(f"${{{env_name}}}")
            elif _is_path_ref(seg, port_types):
                chunks.append(f"\"${{{env_name}}}\"")
            else:
                chunks.append(f"${{{env_name}}}")
    return textwrap.dedent("".join(chunks)), tuple(env_bindings)


def _whole_list_task(task: abt.ScriptTask, script: abt.Template | None, port: str) -> abt.ExecTask | None:
    """`task` taking every file of `port` in one call, as the arguments of its shell script; None when it cannot."""
    if script is None or not _is_shell(task.interp):
        return None
    port_types = {decl.name: decl.typ for decl in task.inputs}
    uses_a_field = any(isinstance(seg, abt.PortRef) and seg.port == port and seg.field for seg in script)
    if port_types.get(port) != types.FileT() or uses_a_field:
        return None
    body, env_bindings = _template_to_env_script(script, port_types, args_port=port)
    if task.body.startswith(_BIN_ON_PATH):
        body = _BIN_ON_PATH + body
    kept_env = tuple(binding for binding in task.needs.env if not binding[0].startswith("__SOPHIOS_NF_"))
    shell_words = tuple(abt.LitWord(word) for word in task.interp)
    files = abt.RepeatWord(abt.PortRef(port), f"{port}_item", (abt.HoleWord(abt.PortRef(f"{port}_item")),))
    lifted = abt.ExecTask(
        name=task.name,
        inputs=tuple(
            abt.PortDecl(decl.name, types.ListT(types.FileT())) if decl.name == port else decl for decl in task.inputs
        ),
        outputs=task.outputs,
        cmd=abt.Command(
            shell_words[0],
            (*shell_words[1:], abt.LitWord("-c"), abt.LitWord(body), shell_words[0], files),
            task.container,
        ),
        stage=task.stage,
        needs=replace(task.needs, env=(*kept_env, *env_bindings)),
        labels=task.labels,
    )
    return None if statics.check_task(lifted) else lifted


def _parse_directives(
    stmts: list[Mapping[str, Any]],
) -> tuple[str | None, bool, abt.Needs, frozenset[str], bool]:
    container: str | None = None
    has_any_container = False
    cores: int | None = None
    mem_bytes: int | None = None
    time_sec: int | None = None
    gpus: int | None = None
    labels: list[str] = []
    portable = True
    harmless = {"publishDir", "tag", "debug", "echo", "scratch", "storeDir", "cache", "fair"}

    for st in stmts:
        expr = st.get("expr") or {}
        if expr.get("k") != "Call":
            portable = False
            continue
        mname = str(expr.get("method") or "")
        _, pos = _split_call_args(expr)
        ok0, val0 = _const_val(pos[0]) if pos else (False, None)
        if mname == "container":
            has_any_container = True
            if ok0 and isinstance(val0, str):
                container = val0
            else:
                portable = False
        elif mname == "cpus":
            if ok0 and isinstance(val0, int):
                cores = val0
            else:
                portable = False
        elif mname == "memory":
            reported_bytes = expr.get("memory_bytes")
            if isinstance(reported_bytes, int):
                mem_bytes = max(1, reported_bytes)
            else:
                portable = False
        elif mname == "time":
            reported_millis = expr.get("time_millis")
            if isinstance(reported_millis, int):
                time_sec = max(1, math.ceil(reported_millis / 1000))
            else:
                portable = False
        elif mname == "accelerator":
            if ok0 and isinstance(val0, int):
                gpus = val0
            else:
                portable = False
        elif mname == "label":
            if ok0 and isinstance(val0, str):
                labels.append(val0)
        elif mname not in harmless:
            portable = False

    return (
        container,
        has_any_container,
        abt.Needs(cores=cores, memory_bytes=mem_bytes, gpus=gpus, time_seconds=time_sec),
        frozenset(labels),
        portable,
    )


def _capture_for_pattern(tmpl: abt.Template, is_list: bool, is_opt: bool) -> tuple[types.Type, abt.Capture]:
    raw_lit = "".join(p for p in tmpl if isinstance(p, str))
    has_glob = bool(_GLOB_META_RE.search(raw_lit))
    if is_list:
        return types.ListT(types.FileT()), abt.GlobCapture(tmpl)
    if is_opt:
        return types.opt_t(types.FileT()), abt.GlobCapture(tmpl)
    cap: abt.Capture = abt.GlobCapture(tmpl) if has_glob else abt.PathCapture(tmpl)
    return types.FileT(), cap


def _raw_expr_sample(expr: Mapping[str, Any]) -> str:
    kind = expr.get("k")
    if kind == "Const":
        return str(expr.get("v") or "")
    if kind == "Var":
        return "x"
    if kind == "GStr":
        strs = [str(s) for s in expr.get("strings", ())]
        vals = list(expr.get("values", ()))
        out: list[str] = []
        for idx, _ in enumerate(vals):
            if idx < len(strs):
                out.append(strs[idx])
            out.append("x")
        if len(strs) > len(vals):
            out.append(strs[-1])
        return "".join(out)
    return "x"


def _classify_v1_path_out(
    pos0: Mapping[str, Any],
    named: Mapping[str, Mapping[str, Any]],
    port_types: Mapping[str, types.Type],
    is_list: bool,
    is_opt: bool,
) -> tuple[types.Type, tuple[types.Type, abt.Capture] | None]:
    """Return `(opaque_type, portable_(type, capture)_or_None)` for a v1 `path(...)` output."""
    if "type" in named and _const_val(named["type"]) == (True, "dir"):
        dt: types.Type = types.ListT(types.DirT()) if is_list else (
            types.opt_t(types.DirT()) if is_opt else types.DirT())
        return dt, None
    v1_tmpl: abt.Template | None
    if pos0.get("k") == "Var" and str(pos0["name"]) in port_types:
        v1_tmpl = (abt.PortRef(str(pos0["name"]), "basename"),)
        sample = "x.ext"
    else:
        v1_tmpl = _expr_to_template(pos0, port_types)
        sample = _raw_expr_sample(pos0)
    if BRACE_GLOB_RE.search(sample):
        bt: types.Type = types.opt_t(BRACE_PATH_OUT_T) if is_opt else BRACE_PATH_OUT_T
        return bt, None
    bname = sample.rstrip("/").rsplit("/", 1)[-1] if sample else "x"
    is_dir_pat = "." not in bname and bname not in ("*", "?")
    if is_list:
        elem_t: types.Type = types.DirT() if is_dir_pat else types.FileT()
        ot: types.Type = types.ListT(elem_t)
    elif is_opt:
        ot = types.opt_t(types.DirT() if is_dir_pat else types.FileT())
    else:
        ot = types.DirT() if is_dir_pat else types.FileT()
    if v1_tmpl is None:
        return ot, None
    return ot, _capture_for_pattern(v1_tmpl, is_list, is_opt)


def _pick[T](named: T | None, own: T | None, every: T | None) -> T | None:
    """Nextflow's order: an exact `withName` line, then the process's own line, then a plain `process` line."""
    if named is not None:
        return named
    return own if own is not None else every


def _config_needs(scope: ProcessConfig, units: Mapping[str, int]) -> abt.Needs:
    memory = units.get(f"memory={scope.memory}")
    millis = units.get(f"time={scope.time}")
    return abt.Needs(
        cores=scope.cpus,
        memory_bytes=None if memory is None else max(1, memory),
        time_seconds=None if millis is None else max(1, math.ceil(millis / 1000)),
    )


def _lower_process(
    proc: Mapping[str, Any],
    records: Mapping[str, types.RecordT],
    *,
    config: CompanionConfig,
    modules: Mapping[str, Mapping[str, Any]] | None = None,
    mod_path: str | None = None,
) -> _ProcSpec:
    pname = str(proc["name"])
    ver = proc.get("ver")
    container, has_any_container, needs, labels, portable = _parse_directives(proc.get("directives", []))
    named_scope = config.named.get(pname, ProcessConfig())
    container = _pick(named_scope.container, container, config.every_process.container)
    has_any_container = has_any_container or container is not None
    named_needs = _config_needs(named_scope, config.units)
    every_needs = _config_needs(config.every_process, config.units)
    needs = replace(
        needs,
        cores=_pick(named_needs.cores, needs.cores, every_needs.cores),
        memory_bytes=_pick(named_needs.memory_bytes, needs.memory_bytes, every_needs.memory_bytes),
        time_seconds=_pick(named_needs.time_seconds, needs.time_seconds, every_needs.time_seconds),
        env=(*((name, (value,)) for name, value in config.env), *needs.env),
    )
    when_ast = proc.get("when")
    has_dynamic_when = not is_always_true_when(when_ast)
    if when_ast is not None or proc.get("type") not in (None, "script"):
        portable = False
    decline_reason: str | None = None
    bundle: tuple[str, dict[str, str], dict[str, str], tuple[str, ...]] | None = None
    if modules is not None and mod_path is not None:
        bundle = build_module_bundle(modules, mod_path)
        if _names_any(str(proc.get("raw_source") or ""), bundle[3]):
            raise CalledBinaryError(pname)

    portable_inputs: list[abt.PortDecl] = []
    opaque_inputs: list[abt.PortDecl] = []
    in_abi: list[dict[str, Any]] = []
    channel_groups: list[tuple[str, ...]] = []
    untyped_vals: set[str] = set()
    stages: list[abt.Stage] = []
    port_types: dict[str, types.Type] = {}
    used_ports: set[str] = set()

    def alloc_port(raw_name: str) -> str:
        cand = sanitize_ident(raw_name)
        if cand not in used_ports:
            used_ports.add(cand)
            return cand
        seq = 2
        while f"{cand}_{seq}" in used_ports:
            seq += 1
        final = f"{cand}_{seq}"
        used_ports.add(final)
        return final

    if ver == "v2":
        for idx, p in enumerate(proc.get("inputs", ())):
            if p.get("k") != "Param":
                portable = False
                pname_in = alloc_port(f"in_{idx}")
                portable_inputs.append(abt.PortDecl(pname_in, types.ANY))
                opaque_inputs.append(abt.PortDecl(pname_in, types.ANY))
                in_abi.append({"k": "val", "port": pname_in})
                channel_groups.append((pname_in,))
                port_types[pname_in] = types.ANY
                continue
            iname = alloc_port(str(p["name"]))
            pt, pok = _map_v2_type(p.get("type"), records)
            portable = portable and pok
            ok_d, raw_d = _const_val(p.get("default_expr"))
            def_val = _py_default_to_val(raw_d, pt) if (p.get("default_expr") is not None and ok_d) else None
            decl = abt.PortDecl(iname, pt, def_val)
            portable_inputs.append(decl)
            opaque_inputs.append(decl)
            kind_k = "path" if isinstance(pt, (types.FileT, types.DirT)) else "val"
            in_abi.append({"k": kind_k, "port": iname})
            channel_groups.append((iname,))
            port_types[iname] = pt
        if proc.get("stagers"):
            portable = False
    else:
        for idx, st in enumerate(proc.get("inputs", ())):
            expr = st.get("expr") or {}
            if expr.get("k") != "Call":
                portable = False
                continue
            qual = str(expr.get("method") or "")
            named, pos = _split_call_args(expr)
            if qual == "tuple":
                t_abis: list[dict[str, Any]] = []
                g_ports: list[str] = []
                for j, item in enumerate(pos):
                    if not isinstance(item, Mapping) or item.get("k") != "Call":
                        portable = False
                        vname = alloc_port(f"in_{idx}_{j}")
                        portable_inputs.append(abt.PortDecl(vname, types.ANY))
                        opaque_inputs.append(abt.PortDecl(vname, types.ANY))
                        t_abis.append({"k": "val", "port": vname})
                        g_ports.append(vname)
                        port_types[vname] = types.ANY
                        continue
                    iqual = str(item.get("method") or "")
                    inamed, ipos = _split_call_args(item)
                    is_var = bool(ipos and ipos[0].get("k") == "Var")
                    raw_vn = str(ipos[0]["name"]) if is_var else f"{iqual}_{idx}_{j}"
                    vname = alloc_port(raw_vn)
                    if not is_var:
                        portable = False
                    if iqual == "val":
                        portable_inputs.append(abt.PortDecl(vname, types.STRING))
                        op_vt: types.Type = META_VAL_T if raw_vn.startswith("meta") else types.STRING
                        opaque_inputs.append(abt.PortDecl(vname, op_vt))
                        untyped_vals.add(vname)
                        port_types[vname] = types.STRING
                        t_abis.append({"k": "val", "port": vname})
                    elif iqual in ("path", "file"):
                        pt = types.FileT()
                        if "arity" in inamed:
                            ok_a, ar = _const_val(inamed["arity"])
                            if ok_a and isinstance(ar, str) and ("*" in ar or (ar.isdigit() and int(ar) > 1)):
                                pt = types.ListT(types.FileT())
                        if "stageAs" in inamed:
                            ok_s, stg = _const_val(inamed["stageAs"])
                            if ok_s and isinstance(stg, str) and not _GLOB_META_RE.search(stg):
                                stages.append(abt.StageInput(vname, (stg,), writable=False))
                            else:
                                portable = False
                        portable_inputs.append(abt.PortDecl(vname, pt))
                        opaque_inputs.append(abt.PortDecl(vname, OPAQUE_PATH_OPT_T))
                        port_types[vname] = pt
                        t_abis.append({"k": "path", "port": vname})
                    else:
                        portable = False
                        portable_inputs.append(abt.PortDecl(vname, types.ANY))
                        opaque_inputs.append(abt.PortDecl(vname, types.ANY))
                        port_types[vname] = types.ANY
                        t_abis.append({"k": "val", "port": vname})
                    g_ports.append(vname)
                in_abi.append({"k": "tuple", "items": t_abis})
                channel_groups.append(tuple(g_ports))
                continue

            is_var = bool(pos and pos[0].get("k") == "Var")
            raw_vn = str(pos[0]["name"]) if is_var else f"in_{idx}"
            if qual == "val":
                vname = alloc_port(raw_vn)
                if not is_var:
                    portable = False
                portable_inputs.append(abt.PortDecl(vname, types.STRING))
                op_vt = META_VAL_T if raw_vn.startswith("meta") else types.STRING
                opaque_inputs.append(abt.PortDecl(vname, op_vt))
                port_types[vname] = types.STRING
                untyped_vals.add(vname)
                in_abi.append({"k": "val", "port": vname})
                channel_groups.append((vname,))
            elif qual in ("path", "file"):
                ok_c, c_str = _const_val(pos[0]) if pos else (False, None)
                if not is_var and ok_c and isinstance(c_str, str) and _GLOB_META_RE.search(c_str):
                    portable = False
                    vname = alloc_port("files")
                    pt = types.ListT(types.FileT())
                    portable_inputs.append(abt.PortDecl(vname, pt))
                    opaque_inputs.append(abt.PortDecl(vname, pt))
                    port_types[vname] = pt
                    in_abi.append({"k": "path", "port": vname})
                    channel_groups.append((vname,))
                    continue
                if not is_var:
                    portable = False
                vname = alloc_port(raw_vn)
                pt = types.FileT()
                if "arity" in named:
                    ok_a, ar = _const_val(named["arity"])
                    if ok_a and isinstance(ar, str) and ("*" in ar or (ar.isdigit() and int(ar) > 1)):
                        pt = types.ListT(types.FileT())
                op_pt: types.Type = pt
                if "stageAs" in named:
                    ok_s, stg = _const_val(named["stageAs"])
                    if ok_s and isinstance(stg, str) and not _GLOB_META_RE.search(stg):
                        stages.append(abt.StageInput(vname, (stg,), writable=False))
                    else:
                        portable = False
                        op_pt = OPAQUE_PATH_OPT_T
                portable_inputs.append(abt.PortDecl(vname, pt))
                opaque_inputs.append(abt.PortDecl(vname, op_pt))
                port_types[vname] = pt
                in_abi.append({"k": "path", "port": vname})
                channel_groups.append((vname,))
            else:
                portable = False
                vname = alloc_port(raw_vn)
                portable_inputs.append(abt.PortDecl(vname, types.ANY))
                opaque_inputs.append(abt.PortDecl(vname, types.ANY))
                port_types[vname] = types.ANY
                in_abi.append({"k": "val", "port": vname})
                channel_groups.append((vname,))

    portable_outputs: list[abt.OutputDecl] = []
    opaque_outputs: list[abt.OutputDecl] = []
    out_abi: list[dict[str, Any]] = []
    unnamed_outputs: list[str] = []
    has_optional_out = False

    if ver == "v2":
        for idx, st in enumerate(proc.get("outputs", ())):
            expr = st.get("expr") or {}
            if expr.get("k") != "AssignmentExpression" or (expr.get("left") or {}).get("k") != "Var":
                portable = False
                oname = f"out_{idx}"
                portable_outputs.append(abt.OutputDecl(oname, types.ANY))
                opaque_outputs.append(abt.OutputDecl(oname, types.ANY))
                out_abi.append({"k": "auto", "emit": None, "idx": idx, "optional": False})
                continue
            oname = str(expr["left"]["name"])
            rhs = expr.get("right") or {}
            lhs_t_name = str(expr["left"].get("t") or "")
            is_opt_lhs = False
            if rhs.get("k") == "Call" and rhs.get("method") in ("file", "files"):
                named, pos = _split_call_args(rhs)
                if "optional" in named and _const_val(named["optional"]) == (True, True):
                    is_opt_lhs = True
                    has_optional_out = True
                tmpl = _expr_to_template(pos[0], port_types) if pos else None
                if tmpl is not None and not BRACE_GLOB_RE.search(_raw_expr_sample(pos[0])):
                    ot, cap = _capture_for_pattern(tmpl, rhs.get("method") == "files", is_opt_lhs)
                    portable_outputs.append(abt.OutputDecl(oname, ot, cap))
                    opaque_outputs.append(abt.OutputDecl(oname, ot))
                else:
                    portable = False
                    ot = types.opt_t(types.FileT()) if is_opt_lhs else types.FileT()
                    portable_outputs.append(abt.OutputDecl(oname, ot))
                    opaque_outputs.append(abt.OutputDecl(oname, ot))
                out_abi.append({"k": "path", "emit": oname, "idx": idx, "optional": is_opt_lhs})
            elif rhs.get("k") == "Call" and rhs.get("method") == "stdout":
                decl_out = abt.OutputDecl(oname, types.STRING, abt.TextOfCapture(abt.StdoutCapture()))
                portable_outputs.append(decl_out)
                opaque_outputs.append(abt.OutputDecl(oname, types.STRING))
                out_abi.append({"k": "val", "emit": oname, "idx": idx, "optional": False})
            else:
                portable = False
                ot = types.STRING if "String" in lhs_t_name else types.ANY
                portable_outputs.append(abt.OutputDecl(oname, ot))
                opaque_outputs.append(abt.OutputDecl(oname, ot))
                out_abi.append({"k": "val", "emit": oname, "idx": idx, "optional": False})
    else:
        raw_out_stmts = proc.get("outputs", ())
        for idx, st in enumerate(raw_out_stmts):
            expr = st.get("expr") or {}
            qual = str(expr.get("method") or "") if expr.get("k") == "Call" else str(expr.get("name") or "")
            named, pos = _split_call_args(expr) if expr.get("k") == "Call" else ({}, [])
            emit_node = named.get("emit")
            emit_key: str | None = None
            if isinstance(emit_node, Mapping) and emit_node.get("k") == "Var":
                oname = str(emit_node["name"])
                emit_key = oname
            elif isinstance(emit_node, Mapping) and _const_val(emit_node)[0]:
                oname = str(_const_val(emit_node)[1])
                emit_key = oname
            else:
                oname = "out" if len(raw_out_stmts) == 1 else f"out_{idx}"
                unnamed_outputs.append(oname)
            is_opt = "optional" in named and _const_val(named["optional"]) == (True, True)
            if is_opt:
                has_optional_out = True
            is_list = False
            if "arity" in named:
                ok_a, ar = _const_val(named["arity"])
                is_list = bool(ok_a and isinstance(ar, str) and ("*" in ar or (ar.isdigit() and int(ar) > 1)))
            if qual == "tuple":
                portable = False
                n_paths = sum(
                    1 for it in pos if isinstance(it, Mapping) and it.get("k") == "Call" and it.get("method") in ("path", "file")
                )
                t_fields: dict[str, types.Type] = {}
                t_items: list[dict[str, Any]] = []
                for j, it in enumerate(pos):
                    if not isinstance(it, Mapping) or it.get("k") != "Call":
                        fn = f"item_{j}"
                        t_fields[fn] = types.ANY
                        t_items.append({"name": fn, "k": "val"})
                        continue
                    iqual = str(it.get("method") or "")
                    inamed, ipos = _split_call_args(it)
                    if iqual == "val":
                        if ipos and ipos[0].get("k") == "Var":
                            fn = str(ipos[0]["name"])
                        elif j == 0 and "process" not in t_fields:
                            fn = "process"
                        elif j == 1 and "process" in t_fields and "tool" not in t_fields:
                            fn = "tool"
                        else:
                            fn = f"val_{j}"
                        ft: types.Type = META_VAL_T if fn.startswith("meta") else types.STRING
                        t_fields[fn] = ft
                        t_items.append({"name": fn, "k": "val"})
                    elif iqual == "eval":
                        fn = "version" if "version" not in t_fields else f"eval_{j}"
                        t_fields[fn] = types.STRING
                        t_items.append({"name": fn, "k": "eval"})
                    elif iqual in ("path", "file") and ipos:
                        if ipos[0].get("k") == "Var":
                            fn = str(ipos[0]["name"])
                        elif n_paths == 1 and oname not in t_fields:
                            fn = oname
                        else:
                            fn = f"path_{j}"
                        i_list = False
                        if "arity" in inamed:
                            ok_ia, iar = _const_val(inamed["arity"])
                            i_list = bool(ok_ia and isinstance(iar, str) and (
                                "*" in iar or (iar.isdigit() and int(iar) > 1)))
                        ft, _ = _classify_v1_path_out(ipos[0], inamed, port_types, i_list, False)
                        t_fields[fn] = ft
                        t_items.append({"name": fn, "k": "path"})
                    else:
                        fn = f"item_{j}"
                        t_fields[fn] = types.ANY
                        t_items.append({"name": fn, "k": "val"})
                rec_t: types.Type = types.RecordT(t_fields)
                if is_opt:
                    rec_t = types.opt_t(rec_t)
                portable_outputs.append(abt.OutputDecl(oname, rec_t))
                opaque_outputs.append(abt.OutputDecl(oname, rec_t))
                out_abi.append({"k": "tuple", "emit": emit_key, "idx": idx, "optional": is_opt, "items": t_items})
            elif qual in ("path", "file") and pos:
                op_ot, port_cap = _classify_v1_path_out(pos[0], named, port_types, is_list, is_opt)
                if port_cap is not None:
                    p_ot, cap = port_cap
                    portable_outputs.append(abt.OutputDecl(oname, p_ot, cap))
                else:
                    portable = False
                    portable_outputs.append(abt.OutputDecl(oname, op_ot))
                opaque_outputs.append(abt.OutputDecl(oname, op_ot))
                out_abi.append({"k": "path", "emit": emit_key, "idx": idx, "optional": is_opt})
            elif qual == "stdout":
                portable_outputs.append(abt.OutputDecl(oname, types.STRING, abt.TextOfCapture(abt.StdoutCapture())))
                opaque_outputs.append(abt.OutputDecl(oname, types.STRING))
                out_abi.append({"k": "val", "emit": emit_key, "idx": idx, "optional": False})
            elif qual in ("val", "eval"):
                portable = False
                ot = types.opt_t(types.STRING) if is_opt else types.STRING
                portable_outputs.append(abt.OutputDecl(oname, ot))
                opaque_outputs.append(abt.OutputDecl(oname, ot))
                out_abi.append({"k": qual, "emit": emit_key, "idx": idx, "optional": is_opt})
            else:
                portable = False
                portable_outputs.append(abt.OutputDecl(oname, types.ANY))
                opaque_outputs.append(abt.OutputDecl(oname, types.ANY))
                out_abi.append({"k": "val", "emit": emit_key, "idx": idx, "optional": is_opt})

    exec_stmts = proc.get("exec") or []
    body_tmpl: abt.Template | None = None
    if portable and len(exec_stmts) == 1:
        s_expr = exec_stmts[0].get("expr")
        if isinstance(s_expr, Mapping):
            body_tmpl = _expr_to_template(s_expr, port_types)
    if body_tmpl is None:
        portable = False

    pasted = portable and body_tmpl is not None and _must_be_pasted(body_tmpl)
    if pasted and body_tmpl is not None:
        if any(isinstance(seg, abt.PortRef) and _is_path_ref(seg, port_types) for seg in body_tmpl):
            portable = False
            decline_reason = "the script must be pasted as text, and Nextflow escapes a path it pastes"

    bin_stage: tuple[abt.Stage, ...] = ()
    if portable and body_tmpl is not None and bundle is not None:
        script_text = "".join(seg for seg in body_tmpl if isinstance(seg, str))
        if _names_any(script_text, tuple(Path(rel).name for rel in bundle[2])):
            script_shebang = _shebang_argv(script_text)
            if script_shebang is not None and not _is_shell(script_shebang):
                portable = False
                decline_reason = "a script that is not shell calls a program in bin/"
            else:
                bin_stage = tuple(abt.StageText((rel,), (text,)) for rel, text in sorted(bundle[2].items()))

    if portable and body_tmpl is not None and pasted:
        script_file = _dedent_template(body_tmpl)
        literal = "".join(seg for seg in script_file if isinstance(seg, str))
        if bin_stage:
            script_file = (_BIN_ON_PATH, *script_file)
        run_words = (*(_shebang_argv(literal) or config.shell or ("bash", "-ue")), _PASTED_SCRIPT)
        pasted_task = abt.ExecTask(
            name=pname,
            inputs=tuple(portable_inputs),
            outputs=tuple(portable_outputs),
            cmd=abt.Command(abt.LitWord(run_words[0]), tuple(abt.LitWord(word) for word in run_words[1:]), container),
            stage=(*stages, *bin_stage, abt.StageText((_PASTED_SCRIPT,), script_file)),
            needs=needs,
            labels=labels,
        )
        if not statics.check_task(pasted_task):
            return _ProcSpec(pasted_task, frozenset(untyped_vals), tuple(channel_groups))
        decline_reason = "the lifted task fails static checking"
    elif portable and body_tmpl is not None:
        body_str, env_bindings = _template_to_env_script(body_tmpl, port_types)
        shebang = _shebang_argv(body_str)
        if bin_stage:
            body_str = _BIN_ON_PATH + body_str
        script_needs = replace(needs, env=(*needs.env, *env_bindings)) if env_bindings else needs
        cand = abt.ScriptTask(
            name=pname,
            inputs=tuple(portable_inputs),
            outputs=tuple(portable_outputs),
            body=body_str,
            interp=shebang or config.shell or ("bash", "-ue"),
            container=container,
            stage=(*stages, *bin_stage),
            needs=script_needs,
            labels=labels,
        )
        if not statics.check_task(cand):
            return _ProcSpec(cand, frozenset(untyped_vals), tuple(channel_groups), script=body_tmpl)
        decline_reason = "the lifted task fails static checking"
    if decline_reason is None:
        decline_reason = "it uses a construct outside the lifted subset"

    scatter_safe = not has_dynamic_when and not has_optional_out
    payload: dict[str, Any] = {
        "text": str(proc.get("raw_source") or ""),
        "has_container": has_any_container,
        "scatter_safe": scatter_safe,
        "in_abi": in_abi,
        "out_abi": out_abi,
        "total_nf_outputs": len(opaque_outputs),
    }
    if unnamed_outputs:
        payload["unnamed_outputs"] = unnamed_outputs
    if mod_path is not None:
        payload["path"] = f"{mod_path}#{pname}"
    if bundle is not None:
        entry_rel, mod_files, bin_files, _ = bundle
        if bin_files or len(mod_files) > 1 or config.every_process.container:
            payload["entry_name"] = pname
            payload["entry_rel"] = entry_rel
            payload["module_files"] = mod_files
            if bin_files:
                payload["bin_files"] = bin_files
            if config.every_process.container:
                payload["process_container"] = config.every_process.container
    return _ProcSpec(
        abt.OpaqueTask(
            name=pname,
            dialect="nextflow",
            payload=payload,
            inputs=tuple(opaque_inputs),
            outputs=tuple(opaque_outputs),
            container=container,
            needs=needs,
            labels=labels,
        ),
        frozenset(),
        tuple(channel_groups),
        (_decline_note(f"process {pname!r}", decline_reason),),
    )


def _specialize_task_for_args(spec: _ProcSpec, arg_types: list[types.Type]) -> abt.Task:
    """Specialize untyped DSL2 v1 `val` ports on a lifted task to scalar call-site argument types."""
    task = spec.task
    if not isinstance(task, (abt.ScriptTask, abt.ExecTask)) or not spec.untyped_vals:
        return task
    new_inputs: list[abt.PortDecl] = []
    changed = False
    for decl, at in zip(task.inputs, arg_types, strict=False):
        if decl.name in spec.untyped_vals and types.is_scalar(at) and at != decl.typ:
            new_inputs.append(abt.PortDecl(decl.name, at, decl.default))
            changed = True
        else:
            new_inputs.append(decl)
    if not changed:
        return task
    specialized = replace(task, inputs=tuple(new_inputs))
    return specialized if not statics.check_task(specialized) else task


def _collect_records(mod: Mapping[str, Any]) -> dict[str, types.RecordT]:
    recs: dict[str, types.RecordT] = {}
    for rec in mod.get("records", ()):
        fields: dict[str, types.Type] = {}
        for f in rec.get("fields", ()):
            ft, _ = _map_v2_type(f.get("type"), recs)
            fields[str(f["name"])] = ft
        recs[str(rec["name"])] = types.RecordT(fields)
    return recs


class _ModuleEnv:
    """Per-script symbol table resolving local and `include`d processes, subworkflows, and records."""

    def __init__(
        self,
        bundle: Mapping[str, Any],
        config: CompanionConfig,
    ) -> None:
        self._modules: Mapping[str, Mapping[str, Any]] = bundle.get("modules", {})
        self._companion = config.params
        self._config = config
        self._proc_cache: dict[tuple[str, str], _ProcSpec] = {}
        self._wf_cache: dict[tuple[str, str], _ProcSpec | abt.Workflow] = {}
        self.notes: list[diagnostics.Diagnostic] = []

    def resolve_callable(
        self, mod_path: str, name: str
    ) -> _ProcSpec | abt.Workflow | None:
        mod = self._modules.get(mod_path)
        if mod is None:
            return None
        recs = _collect_records(mod)
        for p in mod.get("processes", ()):
            if p.get("name") == name:
                key = (mod_path, name)
                if key not in self._proc_cache:
                    self._proc_cache[key] = _lower_process(
                        p,
                        recs,
                        config=self._config,
                        modules=self._modules,
                        mod_path=mod_path,
                    )
                    self.notes.extend(self._proc_cache[key].notes)
                return self._proc_cache[key]
        for w in mod.get("workflows", ()):
            if not w.get("entry") and w.get("name") == name:
                key = (mod_path, name)
                if key not in self._wf_cache:
                    lowered, wf_notes = self.lower_workflow(mod_path, w, sanitize_ident(name), as_callable=True)
                    self.notes.extend(wf_notes)
                    if isinstance(lowered, abt.Workflow):
                        self._wf_cache[key] = lowered
                    elif isinstance(lowered, abt.OpaqueTask):
                        self._wf_cache[key] = _ProcSpec(lowered)
                return self._wf_cache.get(key)
        for inc in mod.get("includes", ()):
            src_path = inc.get("source_path")
            if not isinstance(src_path, str):
                continue
            for entry in inc.get("entries", ()):
                alias = str(entry.get("alias") or entry.get("name"))
                if alias == name:
                    return self.resolve_callable(src_path, str(entry["name"]))
        return None

    def lower_workflow(
        self,
        mod_path: str,
        wf_node: Mapping[str, Any],
        wf_name: str,
        *,
        as_callable: bool = False,
    ) -> tuple[abt.Workflow | abt.OpaqueTask | None, tuple[diagnostics.Diagnostic, ...]]:
        mod = self._modules[mod_path]
        recs = _collect_records(mod)
        is_entry = bool(wf_node.get("entry"))

        param_types: dict[str, types.Type] = {}
        param_defaults: dict[str, Any] = dict(self._companion) if is_entry else {}
        param_typed_explicit: set[str] = set()

        if is_entry:
            for pv1 in mod.get("params_v1", ()):
                tgt = pv1.get("target") or {}
                if tgt.get("k") == "Prop" and (tgt.get("obj") or {}).get("name") == "params":
                    ok_p, pname = _const_val(tgt.get("prop"))
                    ok_v, pval = _const_val(pv1.get("value"))
                    if ok_p and isinstance(pname, str):
                        if ok_v and pname not in param_defaults:
                            param_defaults[pname] = pval
                        elif ok_v and pval is not None and param_defaults.get(pname) is None:
                            param_defaults[pname] = pval
                        inferred = _infer_type_from_py(param_defaults.get(pname))
                        param_types.setdefault(pname, inferred or types.STRING)
            for pv2 in mod.get("params_v2", ()):
                if pv2.get("k") == "Param":
                    pname = str(pv2["name"])
                    pt, _ = _map_v2_type(pv2.get("type"), recs)
                    param_types[pname] = pt
                    param_typed_explicit.add(pname)
                    ok_d, dval = _const_val(pv2.get("default_expr"))
                    if pv2.get("default_expr") is not None and ok_d and pname not in param_defaults:
                        param_defaults[pname] = dval
        else:
            for tparam in wf_node.get("takes", ()):
                tname = str(tparam["name"])
                tt, tok = _map_v2_type(tparam.get("type"), recs)
                param_types[tname] = tt if (tok and tt != types.ANY) else types.STRING
                if tok and tt != types.ANY:
                    param_typed_explicit.add(tname)

        ch_env: dict[str, tuple[abt.Expr, types.Type]] = {}
        proc_out_env: dict[str, tuple[abt.Expr, types.Type, tuple[str, ...]]] = {}
        bindings: list[abt.Binding] = []
        step_seq = 0
        decline_reasons: list[str] = []

        def cannot_lift(reason: str) -> None:
            decline_reasons.append(reason)

        glob_params: set[str] = set()

        def names_glob_param(node: Mapping[str, Any]) -> bool:
            if not _is_param_ref(node):
                return False
            name = _param_ref_name(node)
            default = param_defaults.get(name)
            return name in glob_params or (isinstance(default, str) and _GLOB_META_RE.search(default) is not None)

        def glob_param_files(node: Mapping[str, Any]) -> tuple[abt.Expr, types.Type]:
            """Turn a parameter whose default is a glob into a list-of-files input holding the files it matches."""
            name = _param_ref_name(node)
            if name not in glob_params:
                project_dir = Path(mod_path).parent
                matches = glob.glob(str(param_defaults[name]), root_dir=project_dir)
                param_defaults[name] = sorted(str((project_dir / match).resolve()) for match in matches)
                param_types[name] = types.ListT(types.FileT())
                glob_params.add(name)
            return abt.Var(name), types.ListT(types.FileT())

        whole_list_vars: set[str] = set()

        def hands_whole_list(node: Mapping[str, Any]) -> bool:
            """True for one value that holds a list: `collect()`, `toList()`, `file()` of a glob, or a variable set to one."""
            if node.get("k") == "Var":
                return str(node.get("name")) in whole_list_vars
            if node.get("k") != "Call":
                return False
            method = str(node.get("method") or "")
            args = _split_call_args(node)[1]
            if node.get("implicit_this"):
                return method == "file" and len(args) == 1 and names_glob_param(args[0])
            if method == "view":
                return hands_whole_list(node.get("obj") or {})
            return method in ("collect", "toList")

        def ensure_param(pname: str, expected_t: types.Type | None = None) -> tuple[abt.Expr, types.Type]:
            if pname not in param_types:
                inferred = _infer_type_from_py(param_defaults.get(pname))
                param_types[pname] = expected_t or inferred or types.STRING
            elif (
                expected_t is not None
                and expected_t != types.ANY
                and pname not in param_typed_explicit
                and param_types[pname] != expected_t
            ):
                # Refine untyped v1 param (e.g. `params.src = null` feeding `path src`) to downstream port type
                if param_defaults.get(pname) is None or isinstance(expected_t, (types.FileT, types.DirT)):
                    param_types[pname] = expected_t
            return abt.Var(pname), param_types[pname]

        def eval_wf_expr(
            node: Mapping[str, Any], expected_t: types.Type | None = None
        ) -> tuple[abt.Expr, types.Type] | None:
            nonlocal step_seq
            kind = node.get("k")
            if kind == "Const":
                ok, cv = _const_val(node)
                if not ok or cv is None:
                    if expected_t is not None and isinstance(expected_t, types.SumT) and types.is_opt(expected_t):
                        return abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), expected_t), expected_t
                    return None
                it = _infer_type_from_py(cv)
                if it is None:
                    return None
                val = _py_default_to_val(cv, it)
                return (abt.Lit(val), it) if val is not None else None

            if kind == "Var":
                vname = str(node.get("name") or "")
                if vname in ch_env:
                    return ch_env[vname]
                if not is_entry and vname in param_types:
                    return ensure_param(vname, expected_t)
                return None

            if kind == "Prop":
                obj = node.get("obj") or {}
                ok_p, prop = _const_val(node.get("prop"))
                if not (ok_p and isinstance(prop, str)):
                    return None
                if obj.get("k") == "Var" and obj.get("name") == "params":
                    return ensure_param(prop, expected_t)
                if obj.get("k") == "Var" and str(obj.get("name")) in proc_out_env and prop == "out":
                    pe, pt, out_names = proc_out_env[str(obj["name"])]
                    if len(out_names) == 1 and isinstance(pt, types.RecordT):
                        only = out_names[0]
                        return abt.FieldExpr(pe, only), pt.fields[only]
                    if len(out_names) == 1 and isinstance(pt, types.ListT) and isinstance(pt.elem, types.RecordT):
                        only = out_names[0]
                        bvar = f"_p_{step_seq + 1}"
                        field_expr = abt.FieldExpr(abt.Var(bvar), only)
                        return abt.MapExpr(bvar, field_expr, pe), types.ListT(pt.elem.fields[only])
                    return pe, pt
                base_res = eval_wf_expr(obj)
                if base_res is None:
                    return None
                be, bt = base_res
                if isinstance(bt, types.RecordT) and prop in bt.fields:
                    return abt.FieldExpr(be, prop), bt.fields[prop]
                if isinstance(bt, types.ListT) and isinstance(bt.elem, types.RecordT) and prop in bt.elem.fields:
                    bvar = f"_p_{step_seq + 1}"
                    return abt.MapExpr(bvar, abt.FieldExpr(abt.Var(bvar), prop), be), types.ListT(bt.elem.fields[prop])
                return None

            if kind == "BinaryExpression" and node.get("op") == "[":
                left = node.get("left") or {}
                ok_k, idx_v = _const_val(node.get("right"))
                if left.get("k") == "Var" and left.get("name") == "params" and ok_k and isinstance(idx_v, str):
                    return ensure_param(idx_v, expected_t)
                if ok_k and isinstance(idx_v, int):
                    base_res = eval_wf_expr(left)
                    if base_res is not None and isinstance(base_res[1], types.RecordT):
                        items = base_res[1].items
                        if 0 <= idx_v < len(items):
                            fn, ft = items[idx_v]
                            return abt.FieldExpr(base_res[0], fn), ft
                return None

            if kind in ("Call", "StaticCall"):
                mname = str(node.get("method") or "")
                _, pos = _split_call_args(node)
                obj = node.get("obj") or {}
                is_channel_factory = (
                    kind == "StaticCall" and node.get("owner") in ("Channel", "channel")
                ) or (
                    kind == "Call"
                    and (
                        (obj.get("k") == "Var" and obj.get("name") in ("Channel", "channel"))
                        or (obj.get("k") == "Class" and obj.get("name") == "Channel")
                    )
                )

                # Channel factories: Channel.of / value / fromList / fromPath
                if is_channel_factory:
                    if mname == "value" and len(pos) == 1:
                        return eval_wf_expr(pos[0], expected_t)
                    if mname in ("of", "from") and pos:
                        ev_items = [eval_wf_expr(a) for a in pos]
                        if any(it is None for it in ev_items):
                            return None
                        valid = [it for it in ev_items if it is not None]
                        et = valid[0][1]
                        if all(t == et for _, t in valid):
                            return abt.ListExpr(tuple(e for e, _ in valid), et), types.ListT(et)
                        return None
                    if mname == "fromList" and len(pos) == 1:
                        exp_list = types.ListT(expected_t) if expected_t and not isinstance(
                            expected_t, types.ListT) else expected_t
                        return eval_wf_expr(pos[0], exp_list)
                    if mname in ("fromPath", "fromFile") and pos:
                        if names_glob_param(pos[0]):
                            return glob_param_files(pos[0])
                        arg_res = eval_wf_expr(pos[0], types.FileT())
                        if arg_res is not None and isinstance(arg_res[1], types.FileT):
                            return arg_res
                        ok_s, s_val = _const_val(pos[0])
                        if ok_s and isinstance(s_val, str) and not _GLOB_META_RE.search(s_val):
                            p = (Path(mod_path).parent / s_val).resolve()
                            return abt.Lit(abt.FileVal(str(p), p.name, "")), types.FileT()
                        return None
                if kind == "StaticCall":
                    return None

                if not node.get("implicit_this"):
                    if mname == "view" and not pos:
                        return eval_wf_expr(obj, expected_t)
                    if mname in ("collect", "toList") and not pos:
                        return eval_wf_expr(obj, expected_t)
                    return None

                if mname == "file" and len(pos) == 1 and names_glob_param(pos[0]):
                    return glob_param_files(pos[0])
                if mname == "file" and len(pos) == 1:
                    inner = eval_wf_expr(pos[0], types.FileT())
                    if inner is not None and isinstance(inner[1], types.FileT):
                        return inner
                    ok_s, s_val = _const_val(pos[0])
                    if ok_s and isinstance(s_val, str):
                        p = (Path(mod_path).parent / s_val).resolve()
                        return abt.Lit(abt.FileVal(str(p), p.name, "")), types.FileT()
                    return None

                # Process or Subworkflow call!
                target = self.resolve_callable(mod_path, mname)
                if target is None:
                    return None
                target_inputs = target.inputs if isinstance(target, abt.Workflow) else target.task.inputs
                if len(pos) != len(target_inputs):
                    return None

                evaled_args: list[tuple[str, abt.Expr, types.Type]] = []
                whole_list_ports: list[str] = []
                for pdecl, arg_ast in zip(target_inputs, pos, strict=False):
                    if hands_whole_list(arg_ast):
                        whole_list_ports.append(pdecl.name)
                    exp_port_t: types.Type | None = None
                    if isinstance(target, abt.Workflow) or pdecl.name not in target.untyped_vals:
                        exp_port_t = pdecl.typ
                    ares = eval_wf_expr(arg_ast, exp_port_t)
                    if ares is None:
                        return None
                    param_node = _split_call_args(arg_ast)[1][0] if _is_value_of_param_ref(arg_ast) else arg_ast
                    names_param = _is_param_ref(param_node)
                    holds_list = names_param and isinstance(param_defaults.get(_param_ref_name(param_node)), list)
                    feeds_one_item = isinstance(ares[1], types.ListT) and pdecl.typ == ares[1].elem
                    takes_one_item = not isinstance(pdecl.typ, types.ListT)
                    if names_param and (feeds_one_item or (holds_list and takes_one_item)):
                        cannot_lift("a list parameter passed to a single-item port is one value")
                        return None
                    evaled_args.append((pdecl.name, ares[0], ares[1]))

                callee: abt.Task | abt.Workflow = (
                    target
                    if isinstance(target, abt.Workflow)
                    else _specialize_task_for_args(target, [at for _, _, at in evaled_args])
                )
                if whole_list_ports:
                    whole: abt.Task | None = None
                    if len(whole_list_ports) == 1 and isinstance(target, _ProcSpec) and isinstance(callee, abt.ScriptTask):
                        whole = _whole_list_task(callee, target.script, whole_list_ports[0])
                    if whole is None:
                        cannot_lift("a whole list reaches a port whose script cannot take it as arguments")
                        return None
                    callee = whole
                callee_inputs = callee.inputs

                scatter_ports: list[tuple[str, abt.Expr, types.Type]] = []
                call_pairs: list[tuple[str, abt.Expr]] = []
                for (pname, ae, at), pdecl in zip(evaled_args, callee_inputs, strict=False):
                    if pdecl.typ == types.ANY and at != types.ANY:
                        call_pairs.append((pname, abt.BoxExpr(ae)))
                    elif isinstance(at, types.ListT) and pdecl.typ == at.elem:
                        scatter_ports.append((pname, ae, at.elem))
                        call_pairs.append((pname, abt.Var(f"__sc_{pname}")))
                    elif isinstance(pdecl.typ, types.SumT) and types.is_opt(pdecl.typ) and pdecl.typ.arms["Some"] == at:
                        call_pairs.append((pname, abt.InjExpr("Some", ae, pdecl.typ)))
                    else:
                        call_pairs.append((pname, ae))

                if isinstance(callee, abt.Workflow):
                    out_names = tuple(on for on, _ in callee.outputs)
                    rec_t: types.Type = types.RecordT(statics.check_workflow(callee).output_types)
                else:
                    out_names = tuple(o.name for o in callee.outputs)
                    rec_t = types.RecordT({o.name: o.typ for o in callee.outputs})

                step_seq += 1
                sname = f"{sanitize_ident(mname.lower())}_{step_seq}"
                raw_call: abt.Expr = abt.CallExpr(callee, tuple(call_pairs))
                final_t: types.Type = rec_t

                if len(scatter_ports) == 1:
                    sp_name, sp_list, _ = scatter_ports[0]
                    binder = f"_it_{step_seq}"
                    rebound = tuple((k, abt.Var(binder) if k == sp_name else v) for k, v in call_pairs)
                    raw_call = abt.MapExpr(binder, abt.CallExpr(callee, rebound), sp_list)
                    final_t = types.ListT(rec_t)
                elif len(scatter_ports) > 1:
                    zvar = f"_zit_{step_seq}"
                    sp_idx = {sp[0]: i for i, sp in enumerate(scatter_ports)}
                    rebound = tuple(
                        (k, abt.FieldExpr(abt.Var(zvar), f"_{sp_idx[k]}") if k in sp_idx else v)
                        for k, v in call_pairs
                    )
                    raw_call = abt.MapExpr(
                        zvar, abt.CallExpr(callee, rebound), abt.ZipExpr(tuple(sp[1] for sp in scatter_ports))
                    )
                    final_t = types.ListT(rec_t)

                bindings.append(abt.Binding(sname, raw_call, abt.StepMeta(sname)))
                step_ref = abt.Var(sname)
                proc_out_env[mname] = (step_ref, final_t, out_names)
                return step_ref, final_t

            return None

        def unwrap_single_port(expr: abt.Expr, typ: types.Type) -> tuple[abt.Expr, types.Type]:
            if isinstance(typ, types.RecordT) and len(typ.items) == 1:
                only_name, only_t = typ.items[0]
                return abt.FieldExpr(expr, only_name), only_t
            if isinstance(typ, types.ListT) and isinstance(typ.elem, types.RecordT) and len(typ.elem.items) == 1:
                only_name, only_t = typ.elem.items[0]
                bvar = f"_u_{len(bindings) + 1}"
                return abt.MapExpr(bvar, abt.FieldExpr(abt.Var(bvar), only_name), expr), types.ListT(only_t)
            return expr, typ

        def fallback_opaque() -> tuple[abt.Workflow | abt.OpaqueTask, tuple[diagnostics.Diagnostic, ...]]:
            reason = decline_reasons[0] if decline_reasons else "it uses a shape outside the lifted subset"
            note = _decline_note(f"workflow {wf_name!r}", reason)
            op_res = lower_opaque_workflow(
                modules=self._modules,
                mod_path=mod_path,
                wf_node=wf_node,
                wf_name=wf_name,
                param_types=param_types,
                param_defaults=param_defaults,
                companion_container=self._config.every_process.container,
                py_default_to_val=_py_default_to_val,
                resolve_callable=lambda cname: self.resolve_callable(mod_path, cname),
            )
            if isinstance(op_res, abt.OpaqueTask) and not as_callable:
                cargs = tuple((p.name, abt.Var(p.name)) for p in op_res.inputs)
                wouts = tuple((o.name, abt.FieldExpr(abt.Var("sub"), o.name)) for o in op_res.outputs)
                return (
                    abt.Workflow(
                        wf_name,
                        op_res.inputs,
                        (abt.Binding("sub", abt.CallExpr(op_res, cargs), abt.StepMeta("sub")),),
                        wouts,
                    ),
                    (note,),
                )
            return op_res, (note,)

        for st in wf_node.get("main", ()):
            expr = st.get("expr") or {}
            ek = expr.get("k")
            if ek not in ("AssignmentExpression", "DeclarationExpression", "Call"):
                return fallback_opaque()
            if ek in ("AssignmentExpression", "DeclarationExpression"):
                lhs = expr.get("left") or {}
                rhs = expr.get("right") or {}
                res = eval_wf_expr(rhs)
                if res is None:
                    return fallback_opaque()
                if lhs.get("k") == "Var":
                    ch_env[str(lhs["name"])] = res
                    if hands_whole_list(rhs):
                        whole_list_vars.add(str(lhs["name"]))
                    else:
                        whole_list_vars.discard(str(lhs["name"]))
                elif lhs.get("k") == "Tuple":
                    te, tt = res
                    if isinstance(tt, types.RecordT):
                        for t_var, (fn, ft) in zip(lhs.get("items", ()), tt.items, strict=False):
                            if isinstance(t_var, Mapping) and t_var.get("k") == "Var":
                                ch_env[str(t_var["name"])] = (abt.FieldExpr(te, fn), ft)
            elif ek == "Call":
                if eval_wf_expr(expr) is None:
                    return fallback_opaque()

        wf_outputs: list[tuple[str, abt.Expr]] = []
        out_stmts = wf_node.get("publishers") if is_entry else wf_node.get("emits")
        for st in out_stmts or ():
            expr = st.get("expr") or {}
            if expr.get("k") == "AssignmentExpression" and (expr.get("left") or {}).get("k") == "Var":
                oname = str(expr["left"]["name"])
                res = eval_wf_expr(expr.get("right") or {})
                if res is None:
                    return fallback_opaque()
                ue, _ = unwrap_single_port(res[0], res[1])
                wf_outputs.append((oname, ue))
            elif expr.get("k") in ("Var", "Prop"):
                oname = str(expr.get("name")) if expr.get("k") == "Var" else str(_const_val(expr.get("prop"))[1])
                res = eval_wf_expr(expr)
                if res is None:
                    return fallback_opaque()
                ue, _ = unwrap_single_port(res[0], res[1])
                wf_outputs.append((oname, ue))

        # Classic DSL2 entry workflows without v26 `publish:`/`output {}`: expose terminal step outputs
        if is_entry and not wf_outputs and bindings:
            last_b = bindings[-1]
            _, last_t, out_names = next(
                ((e, t, ons) for e, t, ons in reversed(list(proc_out_env.values())) if e == abt.Var(last_b.var)),
                (abt.Var(last_b.var), types.UNIT, ()),
            )
            if isinstance(last_t, types.RecordT):
                for fn in out_names:
                    wf_outputs.append((fn, abt.FieldExpr(abt.Var(last_b.var), fn)))
            elif isinstance(last_t, types.ListT) and isinstance(last_t.elem, types.RecordT):
                for fn in out_names:
                    bvar = f"_out_{fn}"
                    wf_outputs.append((fn, abt.MapExpr(bvar, abt.FieldExpr(abt.Var(bvar), fn), abt.Var(last_b.var))))

        # Finalize input PortDecls with converted defaults
        in_decls: list[abt.PortDecl] = []
        for pname, pt in param_types.items():
            def_val = _py_default_to_val(param_defaults[pname], pt) if pname in param_defaults else None
            in_decls.append(abt.PortDecl(pname, pt, def_val))

        # Re-normalize any single-port Record variable references passed into scalar ports or outputs
        normalized_outputs: list[tuple[str, abt.Expr]] = []
        temp_env: dict[str, types.Type] = {d.name: d.typ for d in in_decls}
        fixed_bindings: list[abt.Binding] = []
        for b in bindings:
            fixed_e = _auto_project_single_record_args(b.expr, temp_env)
            bt, b_errs = statics.check_expr(temp_env, fixed_e, b.meta.origin)
            if b_errs or bt is None:
                cannot_lift(f"step {b.var!r} does not type-check as lifted")
                return fallback_opaque()
            temp_env[b.var] = bt
            fixed_bindings.append(abt.Binding(b.var, fixed_e, b.meta))

        for oname, oexpr in wf_outputs:
            ot, _ = statics.check_expr(temp_env, oexpr)
            if ot is not None:
                ue, _ = unwrap_single_port(oexpr, ot)
                normalized_outputs.append((oname, ue))
            else:
                normalized_outputs.append((oname, oexpr))

        wf = bind_step_outputs(
            abt.Workflow(wf_name, tuple(in_decls), tuple(fixed_bindings), tuple(normalized_outputs))
        )
        checked = statics.check_workflow(wf)
        if not checked.ok:
            cannot_lift("the lifted workflow does not type-check")
            return fallback_opaque()
        return wf, ()


def _auto_project_single_record_args(expr: abt.Expr, env: Mapping[str, types.Type]) -> abt.Expr:
    """When `ch = PROC(...)` (a 1-output process) is passed directly as `NEXT_PROC(ch)`, project `ch.<only_out>`."""
    if isinstance(expr, abt.CallExpr):
        ports = {p.name: p.typ for p in expr.target.inputs}
        new_args: list[tuple[str, abt.Expr]] = []
        for aname, ae in expr.args:
            at, _ = statics.check_expr(env, ae)
            want = ports.get(aname)
            if (
                isinstance(at, types.RecordT)
                and len(at.items) == 1
                and want is not None
                and want == at.items[0][1]
            ):
                new_args.append((aname, abt.FieldExpr(ae, at.items[0][0])))
            elif (
                isinstance(at, types.ListT)
                and isinstance(at.elem, types.RecordT)
                and len(at.elem.items) == 1
                and want is not None
                and want == types.ListT(at.elem.items[0][1])
            ):
                bv = f"_proj_{aname}"
                new_args.append((aname, abt.MapExpr(bv, abt.FieldExpr(abt.Var(bv), at.elem.items[0][0]), ae)))
            elif want == types.ANY and at is not None and at != types.ANY:
                new_args.append((aname, abt.BoxExpr(ae)))
            else:
                new_args.append((aname, ae))
        return abt.CallExpr(expr.target, tuple(new_args))
    if isinstance(expr, abt.MapExpr) and isinstance(expr.body, abt.CallExpr):
        ot, _ = statics.check_expr(env, expr.over)
        if isinstance(ot, types.ListT):
            sub_env = dict(env) | {expr.binder: ot.elem}
            return abt.MapExpr(expr.binder, _auto_project_single_record_args(expr.body, sub_env), expr.over)
    return expr


class NextflowImporter:
    """Import Nextflow strict DSL2 (v1 & typed v2) scripts via `nf-lang` into Kernel `Task` or `Workflow`."""

    dialect: str = "nextflow"

    def load(
        self, path: Path, ref: str, span: diagnostics.SourceSpan | None = None
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        """Import `path` (with optional `ref` `#TARGET` selector) into a Kernel `Task` or `Workflow`."""
        _, frag = split_nf_ref(ref)
        try:
            return self.load_target(path, name=frag or None, span=span)
        except CalledBinaryError as exc:
            return None, (
                nf_diag(
                    diagnostics.Code.E103,
                    f"Process {str(exc)!r} calls a program in bin/ that is not a text file",
                    "Ship that program in the container image; only text files in bin/ are carried.",
                    span,
                ),
            )

    def load_target(
        self,
        path: Path,
        *,
        name: str | None = None,
        span: diagnostics.SourceSpan | None = None,
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        """Import `path` (or named process/workflow `name` inside `path`) into Kernel ABT."""
        if not path.is_file():
            return None, (
                nf_diag(
                    diagnostics.Code.E104,
                    f"Missing Nextflow script {str(path)!r}",
                    "Check the `.nf` file path.",
                    span,
                ),
            )

        resolved = path.resolve()
        config, config_diags = read_companion_config(resolved.parent, span)
        if config is None:
            return None, config_diags
        bundle, jvm_diags = extract_nf_ast(resolved, span, unit_texts(config))
        if bundle is None or jvm_diags:
            return None, jvm_diags
        config = replace(config, units=bundle.get("units") or {})

        modules: Mapping[str, Mapping[str, Any]] = bundle.get("modules") or {}
        # 1. Hard ban on Nextflow DSL1 feature flag across all loaded modules
        for mod_path, mod in modules.items():
            for flag in mod.get("flags", ()):
                if flag.get("name") == "nextflow.enable.dsl":
                    ok_f, fval = _const_val(flag.get("value"))
                    if ok_f and fval == 1:
                        fspan = diagnostics.SourceSpan(mod_path, int(flag.get("line") or 1), int(flag.get("col") or 1))
                        return None, (
                            nf_diag(
                                diagnostics.Code.E102,
                                "Nextflow DSL1 (`nextflow.enable.dsl = 1`) is banned in Sophios",
                                "Migrate the script to Nextflow DSL2 (`nextflow.enable.dsl = 2` or `nextflow.enable.types = true`).",
                                fspan,
                            ),
                        )

        # 2. Upstream nf-lang syntax, resolve, and v2 type-checking errors
        raw_errs = bundle.get("errors") or []
        if raw_errs:
            diags: list[diagnostics.Diagnostic] = []
            for err in raw_errs:
                emsg = str(err.get("message") or "Invalid Nextflow script")
                espan = diagnostics.SourceSpan(
                    str(err.get("file") or resolved), int(err.get("line") or 1), int(err.get("col") or 1)
                )
                is_type_err = any(
                    tok in emsg
                    for tok in (
                        "Cannot assign",
                        "does not match",
                        "Type mismatch",
                        "Wrong number of arguments",
                        "is not compatible with",
                        "with type ",
                        "cannot be applied",
                        "Expected type",
                    )
                )
                is_dsl1_hint = any(tok in emsg for tok in ("'from'", "'into'", "Channel.from"))
                fix = (
                    "Migrate legacy DSL1 `from`/`into` channel clauses to DSL2 `workflow {}` calls."
                    if is_dsl1_hint
                    else "Fix the reported Nextflow syntax or type error."
                )
                diags.append(
                    diagnostics.Diagnostic(
                        diagnostics.Severity.ERROR,
                        diagnostics.Code.E203 if is_type_err else diagnostics.Code.E102,
                        f"Nextflow compiler error: {emsg}",
                        fix=fix,
                        span=espan,
                        target="nextflow",
                        upstream=emsg,
                    )
                )
            return None, tuple(diags)

        entry_key = str(bundle.get("entry_path") or resolved)
        entry_mod = modules.get(entry_key)
        if entry_mod is None:
            return None, (
                nf_diag(
                    diagnostics.Code.E102,
                    f"Nextflow script {resolved.name!r} produced no AST module",
                    "Ensure the `.nf` file contains a valid Nextflow DSL2 process or workflow.",
                    span or diagnostics.SourceSpan(str(resolved), 1, 1),
                ),
            )

        # 3. Structural re-import of NextflowBackdoor bundles when loading whole script
        if name is None:
            reimported = try_reimport_sophios_module(entry_mod, config.params)
            if reimported is not None:
                return reimported, ()

        mod_env = _ModuleEnv(bundle, config)

        # 4. Explicit `#NAME` / `name=` selector
        if name is not None:
            target_def = mod_env.resolve_callable(entry_key, name)
            if target_def is None:
                return None, (
                    nf_diag(
                        diagnostics.Code.E104,
                        f"Nextflow script {resolved.name!r} has no process or workflow named {name!r}",
                        f"Check the process/workflow name in {resolved.name!r}.",
                        span or diagnostics.SourceSpan(str(resolved), 1, 1),
                    ),
                )
            target_obj = target_def if isinstance(target_def, abt.Workflow) else target_def.task
            return target_obj, tuple(mod_env.notes)

        # 5. Whole-file default resolution: entry workflow -> sole named workflow -> sole process
        workflows = entry_mod.get("workflows") or []
        processes = entry_mod.get("processes") or []
        entry_wf = next((w for w in workflows if w.get("entry")), None)
        if entry_wf is not None:
            lifted, lift_diags = mod_env.lower_workflow(entry_key, entry_wf, sanitize_ident(resolved.stem))
            return lifted, (*lift_diags, *mod_env.notes)

        named_wfs = [w for w in workflows if not w.get("entry") and w.get("name")]
        if len(named_wfs) == 1 and not processes:
            w = named_wfs[0]
            lifted, lift_diags = mod_env.lower_workflow(entry_key, w, sanitize_ident(str(w["name"])))
            return lifted, (*lift_diags, *mod_env.notes)

        if not workflows and len(processes) == 1:
            recs = _collect_records(entry_mod)
            spec = _lower_process(
                processes[0],
                recs,
                config=config,
                modules=modules,
                mod_path=entry_key,
            )
            return spec.task, spec.notes

        return None, (
            nf_diag(
                diagnostics.Code.E102,
                f"Nextflow script {resolved.name!r} has {len(processes)} processes and {len(named_wfs)} named workflows but no entry `workflow {{}}`",
                "Add an entry `workflow {}` block or select a specific definition via `<file.nf>#<NAME>`.",
                span or diagnostics.SourceSpan(str(resolved), 1, 1),
            ),
        )
