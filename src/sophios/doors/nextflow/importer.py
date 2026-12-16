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
from sophios.kernel import abt, statics, types
from sophios.kernel.step_outputs import bind_step_outputs
from ._jvm import CompanionConfig, ProcessConfig, extract_nf_ast, has_nextflow_jvm, read_companion_config, unit_texts
from ._opaque_lift import (
    BRACE_GLOB_RE,
    BRACE_PATH_OUT_T,
    META_VAL_T,
    OPAQUE_PATH_OPT_T,
    build_module_bundle,
    is_always_true_when,
    lower_opaque_workflow,
    wrap_opaque_workflow,
)
from .codec import alloc_ident, decode_nextflow, nf_diag

__all__ = ["NextflowImporter", "has_nextflow_jvm", "split_nf_ref"]

_GLOB_META_RE = re.compile(r"[*?\[\]]")
_PASTED_SCRIPT = ".sophios_script"
_BIN_ON_PATH = 'chmod -R +x bin\nexport PATH="$PWD/bin:$PATH"\n'
_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)-?\s*[\"'\\]?[A-Za-z_]")
_QUOTE_IN_COMMENT_RE = re.compile(r"(^|\s)#[^\n]*[\"']")
_HARMLESS_DIRECTIVES = frozenset({"publishDir", "tag", "debug", "echo", "scratch", "storeDir", "cache", "fair"})
_V2_PRIMITIVE_TYPES: Mapping[str, types.Type] = {
    "Boolean": types.BOOL,
    "boolean": types.BOOL,
    "Integer": types.INT,
    "Long": types.INT,
    "int": types.INT,
    "long": types.INT,
    "Float": types.FLOAT,
    "Double": types.FLOAT,
    "BigDecimal": types.FLOAT,
    "float": types.FLOAT,
    "double": types.FLOAT,
    "String": types.STRING,
    "Path": types.FileT(),
}
_NF_TYPE_ERR_TOKENS = (
    "Cannot assign",
    "does not match",
    "Type mismatch",
    "Wrong number of arguments",
    "is not compatible with",
    "with type ",
    "cannot be applied",
    "Expected type",
)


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
    match node:
        case {"k": "Prop", "obj": {"k": "Var", "name": "params"}}:
            return True
        case _:
            return False


def _is_channel_factory(node: Mapping[str, Any]) -> bool:
    """True for `Channel.<m>(...)` or `channel.<m>(...)` static/instance calls."""
    kind = node.get("k")
    if kind == "StaticCall":
        return node.get("owner") in ("Channel", "channel")
    if kind != "Call":
        return False
    obj = node.get("obj") or {}
    return (obj.get("k") == "Var" and obj.get("name") in ("Channel", "channel")) or (
        obj.get("k") == "Class" and obj.get("name") == "Channel"
    )


def _is_value_of_param_ref(node: Mapping[str, Any]) -> bool:
    """True for the AST of `Channel.value(params.NAME)`."""
    if not _is_channel_factory(node) or node.get("method") != "value":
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
    if all(isinstance(seg, str) for seg in tmpl):
        return False
    literal = "".join(seg for seg in tmpl if isinstance(seg, str))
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
    match expr:
        case {"k": "Const"}:
            return True, expr.get("v")
        case {"k": "Neg", "expr": inner_e}:
            ok, inner = _const_val(inner_e)
            return (True, -inner) if ok and isinstance(inner, (int, float)) else (False, None)
        case {"k": "List", "items": raw_items}:
            items = [_const_val(it) for it in raw_items]
            return (True, [v for _, v in items]) if all(ok for ok, _ in items) else (False, None)
        case {"k": "Map", "entries": raw_entries}:
            out: dict[str, Any] = {}
            for entry in raw_entries:
                ok_k, kv = _const_val(entry.get("key"))
                ok_v, vv = _const_val(entry.get("val"))
                if not (ok_k and ok_v):
                    return False, None
                out[str(kv)] = vv
            return True, out
        case _:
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
    if name in _V2_PRIMITIVE_TYPES:
        base_t = _V2_PRIMITIVE_TYPES[name]
    elif name in ("List", "Bag", "Set", "Iterable"):
        elem_t, portable = _map_v2_type(gens[0], records) if gens else (types.ANY, False)
        base_t = types.ListT(elem_t)
    elif name == "Map":
        val_t, portable = _map_v2_type(gens[-1], records) if gens else (types.ANY, False)
        base_t = types.MapT(val_t)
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

    return (types.opt_t(base_t) if nullable and base_t != types.ANY else base_t), portable


def _py_default_to_val(raw: Any, typ: types.Type) -> abt.Val | None:
    if raw is None:
        return abt.InjVal("Null", abt.UNIT_VAL) if types.is_opt(typ) else None
    if types.is_opt(typ):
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
    match raw:
        case bool():
            return types.BOOL
        case int():
            return types.INT
        case float():
            return types.FLOAT
        case str():
            return types.STRING
        case [first, *_]:
            et = _infer_type_from_py(first)
            return types.ListT(et) if et is not None else None
        case {"class": "File"}:
            return types.FileT()
        case {"class": "Directory"}:
            return types.DirT()
        case _:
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


def _expr_to_template(expr: Mapping[str, Any], port_types: Mapping[str, types.Type]) -> abt.Template | None:
    match expr:
        case {"k": "Const", "v": str() as text}:
            return (text,) if text else ()
        case {"k": "GStr"}:
            pass
        case _:
            return None
    strings = [str(s) for s in expr.get("strings", ())]
    values = list(expr.get("values", ()))
    parts: list[str | abt.PortRef] = []
    for idx, val_node in enumerate(values):
        if idx < len(strings) and strings[idx]:
            parts.append(strings[idx])
        match val_node:
            case {"k": "Var", "name": vname} if str(vname) in port_types:
                parts.append(abt.PortRef(str(vname)))
            case {"k": "Prop", "obj": {"k": "Var", "name": "task"}, "prop": {"k": "Const", "v": "cpus"}}:
                parts.append(abt.PortRef("runtime", "cores"))
            case {"k": "Prop", "obj": {"k": "Var", "name": oname}, "prop": {"k": "Const", "v": str() as prop}}:
                pt = port_types.get(str(oname))
                if pt is None:
                    return None
                base = types.opt_elem(pt) or pt
                match base:
                    case types.FileT() if prop in ("name", "basename"):
                        parts.append(abt.PortRef(str(oname), "basename"))
                    case types.FileT() if prop in ("baseName", "simpleName", "nameroot"):
                        parts.append(abt.PortRef(str(oname), "nameroot"))
                    case types.FileT() if prop == "nameext":
                        parts.append(abt.PortRef(str(oname), "nameext"))
                    case types.RecordT() if prop in base.fields:
                        parts.append(abt.PortRef(str(oname), prop))
                    case _:
                        return None
            case {
                "k": "Call",
                "method": "toMega",
                "obj": {"k": "Prop", "obj": {"name": "task"}, "prop": {"k": "Const", "v": "memory"}},
            }:
                parts.append(abt.PortRef("runtime", "memory"))
            case _:
                return None
    if len(strings) > len(values) and strings[-1]:
        parts.append(strings[-1])
    return tuple(parts)


def _is_path_ref(seg: abt.PortRef, port_types: Mapping[str, types.Type]) -> bool:
    """True when `seg` names a whole path input, which Nextflow escapes instead of leaving bare."""
    if seg.field is not None:
        return False
    port_type = port_types.get(seg.port)
    if types.is_opt(port_type):
        port_type = port_type.arms["Some"]
    return isinstance(port_type, (types.FileT, types.DirT, types.ListT))


def _template_to_env_script(
    tmpl: abt.Template, port_types: Mapping[str, types.Type], args_port: str | None = None
) -> tuple[str, tuple[tuple[str, abt.Template], ...]]:
    """Lower a GString script `Template` to dedented `ScriptTask.body` text plus `__SOPHIOS_NF_i` env bindings."""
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
            elif quote == '"' or not _is_path_ref(seg, port_types):
                chunks.append(f"${{{env_name}}}")
            else:
                chunks.append(f"\"${{{env_name}}}\"")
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
    kept_env = tuple(binding for binding in task.env if not binding[0].startswith("__SOPHIOS_NF_"))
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
        env=(*kept_env, *env_bindings),
        stage=task.stage,
        needs=task.needs,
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

    for st in stmts:
        expr = st.get("expr") or {}
        if expr.get("k") != "Call":
            portable = False
            continue
        mname = str(expr.get("method") or "")
        _, pos = _split_call_args(expr)
        ok0, val0 = _const_val(pos[0]) if pos else (False, None)
        match mname:
            case "container":
                has_any_container = True
                if ok0 and isinstance(val0, str):
                    container = val0
                else:
                    portable = False
            case "cpus" if ok0 and isinstance(val0, int):
                cores = val0
            case "accelerator" if ok0 and isinstance(val0, int):
                gpus = val0
            case "memory" if isinstance(expr.get("memory_bytes"), int):
                mem_bytes = max(1, int(expr["memory_bytes"]))
            case "time" if isinstance(expr.get("time_millis"), int):
                time_sec = max(1, math.ceil(int(expr["time_millis"]) / 1000))
            case "label":
                if ok0 and isinstance(val0, str):
                    labels.append(val0)
            case _ if mname in _HARMLESS_DIRECTIVES:
                pass
            case _:
                portable = False

    needs = abt.Needs(cores=cores, memory_bytes=mem_bytes, gpus=gpus, time_seconds=time_sec)
    return container, has_any_container, needs, frozenset(labels), portable


def _capture_for_pattern(tmpl: abt.Template, is_list: bool, is_opt: bool) -> tuple[types.Type, abt.Capture]:
    raw_lit = "".join(p for p in tmpl if isinstance(p, str))
    if is_list or is_opt:
        return _wrap_arity(types.FileT(), is_list, is_opt), abt.GlobCapture(tmpl)
    cap: abt.Capture = abt.GlobCapture(tmpl) if _GLOB_META_RE.search(raw_lit) else abt.PathCapture(tmpl)
    return types.FileT(), cap


def _raw_expr_sample(expr: Mapping[str, Any]) -> str:
    match expr:
        case {"k": "Const"}:
            return str(expr.get("v") or "")
        case {"k": "GStr"}:
            strs = [str(s) for s in expr.get("strings", ())]
            n_vals = len(expr.get("values", ()))
            pieces = [f"{strs[i] if i < len(strs) else ''}x" for i in range(n_vals)]
            if len(strs) > n_vals:
                pieces.append(strs[-1])
            return "".join(pieces)
        case _:
            return "x"


def _wrap_arity(elem_t: types.Type, is_list: bool, is_opt: bool) -> types.Type:
    if is_list:
        return types.ListT(elem_t)
    return types.opt_t(elem_t) if is_opt else elem_t


def _project_field(expr: abt.Expr, typ: types.Type, field: str, bvar: str) -> tuple[abt.Expr, types.Type] | None:
    """Project `field` from `RecordT` or elementwise from `ListT(RecordT)`."""
    if isinstance(typ, types.RecordT) and field in typ.fields:
        return abt.FieldExpr(expr, field), typ.fields[field]
    if isinstance(typ, types.ListT) and isinstance(typ.elem, types.RecordT) and field in typ.elem.fields:
        return abt.MapExpr(bvar, abt.FieldExpr(abt.Var(bvar), field), expr), types.ListT(typ.elem.fields[field])
    return None


def _classify_v1_path_out(
    pos0: Mapping[str, Any],
    named: Mapping[str, Mapping[str, Any]],
    port_types: Mapping[str, types.Type],
    is_list: bool,
    is_opt: bool,
) -> tuple[types.Type, tuple[types.Type, abt.Capture] | None]:
    """Return `(opaque_type, portable_(type, capture)_or_None)` for a v1 `path(...)` output."""
    if "type" in named and _const_val(named["type"]) == (True, "dir"):
        return _wrap_arity(types.DirT(), is_list, is_opt), None
    v1_tmpl: abt.Template | None
    if pos0.get("k") == "Var" and str(pos0["name"]) in port_types:
        v1_tmpl = (abt.PortRef(str(pos0["name"]), "basename"),)
        sample = "x.ext"
    else:
        v1_tmpl = _expr_to_template(pos0, port_types)
        sample = _raw_expr_sample(pos0)
    if BRACE_GLOB_RE.search(sample):
        return (types.opt_t(BRACE_PATH_OUT_T) if is_opt else BRACE_PATH_OUT_T), None
    bname = sample.rstrip("/").rsplit("/", 1)[-1] if sample else "x"
    is_dir_pat = "." not in bname and bname not in ("*", "?")
    ot = _wrap_arity(types.DirT() if is_dir_pat else types.FileT(), is_list, is_opt)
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


def _arity_is_list(named: Mapping[str, Any]) -> bool:
    if "arity" not in named:
        return False
    ok_a, ar = _const_val(named["arity"])
    return bool(ok_a and isinstance(ar, str) and ("*" in ar or (ar.isdigit() and int(ar) > 1)))


class _ProcLowerer:
    """Flat process lowerer turning one Nextflow DSL2 (v1 or v2) process AST into a `_ProcSpec`."""

    def __init__(self) -> None:
        self.portable = True
        self.portable_inputs: list[abt.PortDecl] = []
        self.opaque_inputs: list[abt.PortDecl] = []
        self.in_abi: list[dict[str, Any]] = []
        self.channel_groups: list[tuple[str, ...]] = []
        self.untyped_vals: set[str] = set()
        self.stages: list[abt.Stage] = []
        self.port_types: dict[str, types.Type] = {}
        self.used_ports: set[str] = set()
        self.portable_outputs: list[abt.OutputDecl] = []
        self.opaque_outputs: list[abt.OutputDecl] = []
        self.out_abi: list[dict[str, Any]] = []
        self.unnamed_outputs: list[str] = []
        self.has_optional_out = False

    def _add_in(
        self,
        name: str,
        p_typ: types.Type,
        o_typ: types.Type,
        abi_k: str,
        *,
        default: abt.Val | None = None,
        untyped: bool = False,
    ) -> dict[str, Any]:
        self.portable_inputs.append(abt.PortDecl(name, p_typ, default))
        self.opaque_inputs.append(abt.PortDecl(name, o_typ, default))
        self.port_types[name] = p_typ
        if untyped:
            self.untyped_vals.add(name)
        return {"k": abi_k, "port": name}

    def _add_out(
        self,
        name: str,
        p_typ: types.Type,
        o_typ: types.Type,
        abi_k: str,
        emit_key: str | None,
        idx: int,
        is_opt: bool = False,
        *,
        cap: abt.Capture | None = None,
        items: list[dict[str, Any]] | None = None,
    ) -> None:
        abi: dict[str, Any] = {"k": abi_k, "emit": emit_key, "idx": idx, "optional": is_opt}
        if items is not None:
            abi["items"] = items
        self.portable_outputs.append(abt.OutputDecl(name, p_typ, cap))
        self.opaque_outputs.append(abt.OutputDecl(name, o_typ))
        self.out_abi.append(abi)

    def _lower_v1_in_item(self, item: Mapping[str, Any], fallback: str, *, in_tuple: bool) -> tuple[str, dict[str, Any]]:
        if item.get("k") != "Call":
            self.portable = False
            vn = alloc_ident(fallback, self.used_ports)
            return vn, self._add_in(vn, types.ANY, types.ANY, "val")
        iqual = str(item.get("method") or "")
        inamed, ipos = _split_call_args(item)
        is_var = bool(ipos and ipos[0].get("k") == "Var")
        if is_var:
            raw_vn = str(ipos[0]["name"])
        elif in_tuple:
            raw_vn = f"{iqual}_{fallback}"
        else:
            raw_vn = fallback
        if iqual == "val":
            vn = alloc_ident(raw_vn, self.used_ports)
            if not is_var:
                self.portable = False
            op_vt: types.Type = META_VAL_T if raw_vn.startswith("meta") else types.STRING
            return vn, self._add_in(vn, types.STRING, op_vt, "val", untyped=True)
        if iqual in ("path", "file"):
            if not in_tuple and not is_var:
                ok_c, c_str = _const_val(ipos[0]) if ipos else (False, None)
                if ok_c and isinstance(c_str, str) and _GLOB_META_RE.search(c_str):
                    self.portable = False
                    vn = alloc_ident("files", self.used_ports)
                    pt_l = types.ListT(types.FileT())
                    return vn, self._add_in(vn, pt_l, pt_l, "path")
            if not is_var:
                self.portable = False
            vn = alloc_ident(raw_vn, self.used_ports)
            pt: types.Type = types.ListT(types.FileT()) if _arity_is_list(inamed) else types.FileT()
            op_pt: types.Type = OPAQUE_PATH_OPT_T if in_tuple else pt
            if "stageAs" in inamed:
                ok_s, stg = _const_val(inamed["stageAs"])
                if ok_s and isinstance(stg, str) and not _GLOB_META_RE.search(stg):
                    self.stages.append(abt.StageInput(vn, (stg,), writable=False))
                else:
                    self.portable = False
                    if not in_tuple:
                        op_pt = OPAQUE_PATH_OPT_T
            return vn, self._add_in(vn, pt, op_pt, "path")
        self.portable = False
        vn = alloc_ident(raw_vn, self.used_ports)
        return vn, self._add_in(vn, types.ANY, types.ANY, "val")

    def _lower_inputs(self, proc: Mapping[str, Any], records: Mapping[str, types.RecordT]) -> None:
        if proc.get("ver") == "v2":
            for idx, p in enumerate(proc.get("inputs", ())):
                if p.get("k") != "Param":
                    self.portable = False
                    pn = alloc_ident(f"in_{idx}", self.used_ports)
                    self.in_abi.append(self._add_in(pn, types.ANY, types.ANY, "val"))
                    self.channel_groups.append((pn,))
                    continue
                iname = alloc_ident(str(p["name"]), self.used_ports)
                pt, pok = _map_v2_type(p.get("type"), records)
                self.portable = self.portable and pok
                ok_d, raw_d = _const_val(p.get("default_expr"))
                def_val = _py_default_to_val(raw_d, pt) if (p.get("default_expr") is not None and ok_d) else None
                kind_k = "path" if isinstance(pt, (types.FileT, types.DirT)) else "val"
                self.in_abi.append(self._add_in(iname, pt, pt, kind_k, default=def_val))
                self.channel_groups.append((iname,))
            if proc.get("stagers"):
                self.portable = False
            return

        for idx, st in enumerate(proc.get("inputs", ())):
            expr = st.get("expr") or {}
            if expr.get("k") != "Call":
                self.portable = False
                continue
            _, pos = _split_call_args(expr)
            if expr.get("method") == "tuple":
                t_abis: list[dict[str, Any]] = []
                g_ports: list[str] = []
                for j, item in enumerate(pos):
                    item_m = item if isinstance(item, Mapping) else {}
                    vn, abi_item = self._lower_v1_in_item(item_m, f"{idx}_{j}", in_tuple=True)
                    t_abis.append(abi_item)
                    g_ports.append(vn)
                self.in_abi.append({"k": "tuple", "items": t_abis})
                self.channel_groups.append(tuple(g_ports))
            else:
                vn, abi_item = self._lower_v1_in_item(expr, f"in_{idx}", in_tuple=False)
                self.in_abi.append(abi_item)
                self.channel_groups.append((vn,))

    def _lower_v1_tuple_out(
        self, pos: list[Mapping[str, Any]], oname: str, emit_key: str | None, idx: int, is_opt: bool
    ) -> None:
        self.portable = False
        n_paths = sum(
            1 for it in pos if isinstance(it, Mapping) and it.get("k") == "Call" and it.get("method") in ("path", "file")
        )
        t_fields: dict[str, types.Type] = {}
        t_items: list[dict[str, Any]] = []
        for j, it in enumerate(pos):
            fn = f"item_{j}"
            ft: types.Type = types.ANY
            fk = "val"
            if isinstance(it, Mapping) and it.get("k") == "Call":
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
                    ft = META_VAL_T if fn.startswith("meta") else types.STRING
                elif iqual == "eval":
                    fn = "version" if "version" not in t_fields else f"eval_{j}"
                    ft = types.STRING
                    fk = "eval"
                elif iqual in ("path", "file") and ipos:
                    if ipos[0].get("k") == "Var":
                        fn = str(ipos[0]["name"])
                    elif n_paths == 1 and oname not in t_fields:
                        fn = oname
                    else:
                        fn = f"path_{j}"
                    ft = _classify_v1_path_out(ipos[0], inamed, self.port_types, _arity_is_list(inamed), False)[0]
                    fk = "path"
            t_fields[fn] = ft
            t_items.append({"name": fn, "k": fk})
        rec_t: types.Type = types.opt_t(types.RecordT(t_fields)) if is_opt else types.RecordT(t_fields)
        self._add_out(oname, rec_t, rec_t, "tuple", emit_key, idx, is_opt, items=t_items)

    def _lower_outputs(self, proc: Mapping[str, Any]) -> None:
        if proc.get("ver") == "v2":
            for idx, st in enumerate(proc.get("outputs", ())):
                expr = st.get("expr") or {}
                if expr.get("k") != "AssignmentExpression" or (expr.get("left") or {}).get("k") != "Var":
                    self.portable = False
                    self._add_out(f"out_{idx}", types.ANY, types.ANY, "auto", None, idx)
                    continue
                oname = str(expr["left"]["name"])
                rhs = expr.get("right") or {}
                lhs_t_name = str(expr["left"].get("t") or "")
                if rhs.get("k") == "Call" and rhs.get("method") in ("file", "files"):
                    named, pos = _split_call_args(rhs)
                    is_opt = "optional" in named and _const_val(named["optional"]) == (True, True)
                    self.has_optional_out = self.has_optional_out or is_opt
                    tmpl = _expr_to_template(pos[0], self.port_types) if pos else None
                    if tmpl is not None and not BRACE_GLOB_RE.search(_raw_expr_sample(pos[0])):
                        ot, cap = _capture_for_pattern(tmpl, rhs.get("method") == "files", is_opt)
                        self._add_out(oname, ot, ot, "path", oname, idx, is_opt, cap=cap)
                    else:
                        self.portable = False
                        ot = types.opt_t(types.FileT()) if is_opt else types.FileT()
                        self._add_out(oname, ot, ot, "path", oname, idx, is_opt)
                elif rhs.get("k") == "Call" and rhs.get("method") == "stdout":
                    self._add_out(
                        oname, types.STRING, types.STRING, "val", oname, idx, cap=abt.TextOfCapture(abt.StdoutCapture())
                    )
                else:
                    self.portable = False
                    ot = types.STRING if "String" in lhs_t_name else types.ANY
                    self._add_out(oname, ot, ot, "val", oname, idx)
            return

        raw_out_stmts = proc.get("outputs", ())
        for idx, st in enumerate(raw_out_stmts):
            expr = st.get("expr") or {}
            qual = str(expr.get("method") or "") if expr.get("k") == "Call" else str(expr.get("name") or "")
            named, pos = _split_call_args(expr) if expr.get("k") == "Call" else ({}, [])
            emit_node = named.get("emit")
            emit_key: str | None = None
            if isinstance(emit_node, Mapping) and emit_node.get("k") == "Var":
                oname = emit_key = str(emit_node["name"])
            elif isinstance(emit_node, Mapping) and _const_val(emit_node)[0]:
                oname = emit_key = str(_const_val(emit_node)[1])
            else:
                oname = "out" if len(raw_out_stmts) == 1 else f"out_{idx}"
                self.unnamed_outputs.append(oname)
            is_opt = "optional" in named and _const_val(named["optional"]) == (True, True)
            self.has_optional_out = self.has_optional_out or is_opt
            is_list = _arity_is_list(named)
            if qual == "tuple":
                self._lower_v1_tuple_out(pos, oname, emit_key, idx, is_opt)
            elif qual in ("path", "file") and pos:
                op_ot, port_cap = _classify_v1_path_out(pos[0], named, self.port_types, is_list, is_opt)
                if port_cap is not None:
                    self._add_out(oname, port_cap[0], op_ot, "path", emit_key, idx, is_opt, cap=port_cap[1])
                else:
                    self.portable = False
                    self._add_out(oname, op_ot, op_ot, "path", emit_key, idx, is_opt)
            elif qual == "stdout":
                self._add_out(
                    oname, types.STRING, types.STRING, "val", emit_key, idx, cap=abt.TextOfCapture(abt.StdoutCapture())
                )
            elif qual in ("val", "eval"):
                self.portable = False
                ot = types.opt_t(types.STRING) if is_opt else types.STRING
                self._add_out(oname, ot, ot, qual, emit_key, idx, is_opt)
            else:
                self.portable = False
                self._add_out(oname, types.ANY, types.ANY, "val", emit_key, idx, is_opt)

    def lower(
        self,
        proc: Mapping[str, Any],
        records: Mapping[str, types.RecordT],
        *,
        config: CompanionConfig,
        modules: Mapping[str, Mapping[str, Any]] | None = None,
        mod_path: str | None = None,
    ) -> _ProcSpec:
        pname = str(proc["name"])
        container, has_any_container, needs, labels, self.portable = _parse_directives(proc.get("directives", []))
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
        )
        base_env: tuple[tuple[str, abt.Template], ...] = tuple((name, (val,)) for name, val in config.env)
        when_ast = proc.get("when")
        has_dynamic_when = not is_always_true_when(when_ast)
        if when_ast is not None or proc.get("type") not in (None, "script"):
            self.portable = False

        decline_reason: str | None = None
        bundle: tuple[str, dict[str, str], dict[str, str], tuple[str, ...]] | None = None
        if modules is not None and mod_path is not None:
            bundle = build_module_bundle(modules, mod_path)
            if _names_any(str(proc.get("raw_source") or ""), bundle[3]):
                raise CalledBinaryError(pname)

        self._lower_inputs(proc, records)
        self._lower_outputs(proc)

        exec_stmts = proc.get("exec") or []
        body_tmpl: abt.Template | None = None
        if self.portable and len(exec_stmts) == 1 and isinstance(exec_stmts[0].get("expr"), Mapping):
            body_tmpl = _expr_to_template(exec_stmts[0]["expr"], self.port_types)
        if body_tmpl is None:
            self.portable = False

        pasted = self.portable and body_tmpl is not None and _must_be_pasted(body_tmpl)
        if pasted and body_tmpl is not None:
            if any(isinstance(seg, abt.PortRef) and _is_path_ref(seg, self.port_types) for seg in body_tmpl):
                self.portable = False
                decline_reason = "the script must be pasted as text, and Nextflow escapes a path it pastes"

        bin_stage: tuple[abt.Stage, ...] = ()
        if self.portable and body_tmpl is not None and bundle is not None:
            script_text = "".join(seg for seg in body_tmpl if isinstance(seg, str))
            if _names_any(script_text, tuple(Path(rel).name for rel in bundle[2])):
                script_shebang = _shebang_argv(script_text)
                if script_shebang is not None and not _is_shell(script_shebang):
                    self.portable = False
                    decline_reason = "a script that is not shell calls a program in bin/"
                else:
                    bin_stage = tuple(abt.StageText((rel,), (text,)) for rel, text in sorted(bundle[2].items()))

        if self.portable and body_tmpl is not None:
            cand_task: abt.ExecTask | abt.ScriptTask
            cand_script: abt.Template | None = None
            if pasted:
                script_file = _dedent_template(body_tmpl)
                literal = "".join(seg for seg in script_file if isinstance(seg, str))
                if bin_stage:
                    script_file = (_BIN_ON_PATH, *script_file)
                run_words = (*(_shebang_argv(literal) or config.shell or ("bash", "-ue")), _PASTED_SCRIPT)
                cand_task = abt.ExecTask(
                    name=pname,
                    inputs=tuple(self.portable_inputs),
                    outputs=tuple(self.portable_outputs),
                    cmd=abt.Command(abt.LitWord(run_words[0]), tuple(abt.LitWord(w) for w in run_words[1:]), container),
                    env=base_env,
                    stage=(*self.stages, *bin_stage, abt.StageText((_PASTED_SCRIPT,), script_file)),
                    needs=needs,
                    labels=labels,
                )
            else:
                body_str, env_bindings = _template_to_env_script(body_tmpl, self.port_types)
                shebang = _shebang_argv(body_str)
                if bin_stage:
                    body_str = _BIN_ON_PATH + body_str
                cand_task = abt.ScriptTask(
                    name=pname,
                    inputs=tuple(self.portable_inputs),
                    outputs=tuple(self.portable_outputs),
                    body=body_str,
                    interp=shebang or config.shell or ("bash", "-ue"),
                    container=container,
                    env=(*base_env, *env_bindings),
                    stage=(*self.stages, *bin_stage),
                    needs=needs,
                    labels=labels,
                )
                cand_script = body_tmpl
            if not statics.check_task(cand_task):
                return _ProcSpec(cand_task, frozenset(self.untyped_vals), tuple(self.channel_groups), script=cand_script)
            decline_reason = "the lifted task fails static checking"

        if decline_reason is None:
            decline_reason = "it uses a construct outside the lifted subset"
        payload: dict[str, Any] = {
            "text": str(proc.get("raw_source") or ""),
            "has_container": has_any_container,
            "scatter_safe": not has_dynamic_when and not self.has_optional_out,
            "in_abi": self.in_abi,
            "out_abi": self.out_abi,
            "total_nf_outputs": len(self.opaque_outputs),
        }
        if self.unnamed_outputs:
            payload["unnamed_outputs"] = self.unnamed_outputs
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
        task = abt.OpaqueTask(
            name=pname,
            dialect="nextflow",
            payload=payload,
            inputs=tuple(self.opaque_inputs),
            outputs=tuple(self.opaque_outputs),
            container=container,
            needs=needs,
            labels=labels,
        )
        return _ProcSpec(task, frozenset(), tuple(self.channel_groups), (_decline_note(f"process {pname!r}", decline_reason),))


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
        fields = {str(f["name"]): _map_v2_type(f.get("type"), recs)[0] for f in rec.get("fields", ())}
        recs[str(rec["name"])] = types.RecordT(fields)
    return recs


class _ModuleEnv:
    """Per-script symbol table resolving local and `include`d processes, subworkflows, and records."""

    def __init__(self, bundle: Mapping[str, Any], config: CompanionConfig) -> None:
        self.modules: Mapping[str, Mapping[str, Any]] = bundle.get("modules", {})
        self.config = config
        self._proc_cache: dict[tuple[str, str], _ProcSpec] = {}
        self._wf_cache: dict[tuple[str, str], _ProcSpec | abt.Workflow] = {}
        self.notes: list[diagnostics.Diagnostic] = []

    def resolve_callable(self, mod_path: str, name: str) -> _ProcSpec | abt.Workflow | None:
        mod = self.modules.get(mod_path)
        if mod is None:
            return None
        recs = _collect_records(mod)
        for p in mod.get("processes", ()):
            if p.get("name") == name:
                key = (mod_path, name)
                if key not in self._proc_cache:
                    spec = _ProcLowerer().lower(p, recs, config=self.config, modules=self.modules, mod_path=mod_path)
                    self._proc_cache[key] = spec
                    self.notes.extend(spec.notes)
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
                if str(entry.get("alias") or entry.get("name")) == name:
                    return self.resolve_callable(src_path, str(entry["name"]))
        return None

    def lower_workflow(
        self, mod_path: str, wf_node: Mapping[str, Any], wf_name: str, *, as_callable: bool = False
    ) -> tuple[abt.Workflow | abt.OpaqueTask | None, tuple[diagnostics.Diagnostic, ...]]:
        return _WfLowerer(self, mod_path, bool(wf_node.get("entry"))).lower(wf_node, wf_name, as_callable=as_callable)


class _WfLowerer:
    """Flat DSL2 workflow lowerer turning a `workflow` AST node into portable Kernel ABT or opaque fallback."""

    def __init__(self, env: _ModuleEnv, mod_path: str, is_entry: bool) -> None:
        self.env = env
        self.mod_path = mod_path
        self.is_entry = is_entry
        self.param_types: dict[str, types.Type] = {}
        self.param_defaults: dict[str, Any] = dict(env.config.params) if is_entry else {}
        self.param_typed_explicit: set[str] = set()
        self.ch_env: dict[str, tuple[abt.Expr, types.Type]] = {}
        self.proc_out_env: dict[str, tuple[abt.Expr, types.Type, tuple[str, ...]]] = {}
        self.bindings: list[abt.Binding] = []
        self.step_seq = 0
        self.decline_reasons: list[str] = []
        self.glob_params: set[str] = set()
        self.whole_list_vars: set[str] = set()

    def _init_params(self, wf_node: Mapping[str, Any]) -> None:
        mod = self.env.modules[self.mod_path]
        recs = _collect_records(mod)
        if not self.is_entry:
            for tparam in wf_node.get("takes", ()):
                tname = str(tparam["name"])
                tt, tok = _map_v2_type(tparam.get("type"), recs)
                is_known = tok and tt != types.ANY
                self.param_types[tname] = tt if is_known else types.STRING
                if is_known:
                    self.param_typed_explicit.add(tname)
            return

        for pv1 in mod.get("params_v1", ()):
            tgt = pv1.get("target") or {}
            if tgt.get("k") == "Prop" and (tgt.get("obj") or {}).get("name") == "params":
                ok_p, pname = _const_val(tgt.get("prop"))
                ok_v, pval = _const_val(pv1.get("value"))
                if ok_p and isinstance(pname, str):
                    if ok_v and (
                        pname not in self.param_defaults
                        or (pval is not None and self.param_defaults.get(pname) is None)
                    ):
                        self.param_defaults[pname] = pval
                    inferred = _infer_type_from_py(self.param_defaults.get(pname))
                    self.param_types.setdefault(pname, inferred or types.STRING)
        for pv2 in mod.get("params_v2", ()):
            if pv2.get("k") == "Param":
                pname = str(pv2["name"])
                pt, _ = _map_v2_type(pv2.get("type"), recs)
                self.param_types[pname] = pt
                self.param_typed_explicit.add(pname)
                ok_d, dval = _const_val(pv2.get("default_expr"))
                if pv2.get("default_expr") is not None and ok_d and pname not in self.param_defaults:
                    self.param_defaults[pname] = dval

    def _names_glob_param(self, node: Mapping[str, Any]) -> bool:
        if not _is_param_ref(node):
            return False
        name = _param_ref_name(node)
        default = self.param_defaults.get(name)
        return name in self.glob_params or (isinstance(default, str) and _GLOB_META_RE.search(default) is not None)

    def _glob_param_files(self, node: Mapping[str, Any]) -> tuple[abt.Expr, types.Type]:
        name = _param_ref_name(node)
        if name not in self.glob_params:
            project_dir = Path(self.mod_path).parent
            matches = glob.glob(str(self.param_defaults[name]), root_dir=project_dir)
            self.param_defaults[name] = sorted(str((project_dir / match).resolve()) for match in matches)
            self.param_types[name] = types.ListT(types.FileT())
            self.glob_params.add(name)
        return abt.Var(name), types.ListT(types.FileT())

    def _hands_whole_list(self, node: Mapping[str, Any]) -> bool:
        if node.get("k") == "Var":
            return str(node.get("name")) in self.whole_list_vars
        if node.get("k") != "Call":
            return False
        method = str(node.get("method") or "")
        args = _split_call_args(node)[1]
        if node.get("implicit_this"):
            return method == "file" and len(args) == 1 and self._names_glob_param(args[0])
        if method == "view":
            return self._hands_whole_list(node.get("obj") or {})
        return method in ("collect", "toList")

    def _ensure_param(self, pname: str, expected_t: types.Type | None = None) -> tuple[abt.Expr, types.Type]:
        if pname not in self.param_types:
            inferred = _infer_type_from_py(self.param_defaults.get(pname))
            self.param_types[pname] = expected_t or inferred or types.STRING
        elif (
            expected_t is not None
            and expected_t != types.ANY
            and pname not in self.param_typed_explicit
            and self.param_types[pname] != expected_t
            and (self.param_defaults.get(pname) is None or isinstance(expected_t, (types.FileT, types.DirT)))
        ):
            self.param_types[pname] = expected_t
        return abt.Var(pname), self.param_types[pname]

    def _eval_file_arg(self, arg_node: Mapping[str, Any], *, reject_glob: bool) -> tuple[abt.Expr, types.Type] | None:
        if self._names_glob_param(arg_node):
            return self._glob_param_files(arg_node)
        inner = self._eval_expr(arg_node, types.FileT())
        if inner is not None and isinstance(inner[1], types.FileT):
            return inner
        ok_s, s_val = _const_val(arg_node)
        if ok_s and isinstance(s_val, str) and (not reject_glob or not _GLOB_META_RE.search(s_val)):
            p = (Path(self.mod_path).parent / s_val).resolve()
            return abt.Lit(abt.FileVal(str(p), p.name, "")), types.FileT()
        return None

    def _eval_call(self, node: Mapping[str, Any], expected_t: types.Type | None) -> tuple[abt.Expr, types.Type] | None:
        mname = str(node.get("method") or "")
        _, pos = _split_call_args(node)
        if _is_channel_factory(node):
            if mname == "value" and len(pos) == 1:
                return self._eval_expr(pos[0], expected_t)
            if mname in ("of", "from") and pos:
                ev_items = [self._eval_expr(a) for a in pos]
                valid = [it for it in ev_items if it is not None]
                if len(valid) == len(ev_items) and all(t == valid[0][1] for _, t in valid):
                    et = valid[0][1]
                    return abt.ListExpr(tuple(e for e, _ in valid), et), types.ListT(et)
                return None
            if mname == "fromList" and len(pos) == 1:
                exp_list = (
                    types.ListT(expected_t) if expected_t and not isinstance(expected_t, types.ListT) else expected_t
                )
                return self._eval_expr(pos[0], exp_list)
            if mname in ("fromPath", "fromFile") and pos:
                return self._eval_file_arg(pos[0], reject_glob=True)
        if node.get("k") == "StaticCall":
            return None
        if not node.get("implicit_this"):
            return self._eval_expr(node.get("obj") or {}, expected_t) if (mname in ("view", "collect", "toList") and not pos) else None
        if mname == "file" and len(pos) == 1:
            return self._eval_file_arg(pos[0], reject_glob=False)

        target = self.env.resolve_callable(self.mod_path, mname)
        if target is None:
            return None
        target_inputs = target.inputs if isinstance(target, abt.Workflow) else target.task.inputs
        if len(pos) != len(target_inputs):
            return None

        evaled_args: list[tuple[str, abt.Expr, types.Type]] = []
        whole_list_ports: list[str] = []
        for pdecl, arg_ast in zip(target_inputs, pos, strict=False):
            if self._hands_whole_list(arg_ast):
                whole_list_ports.append(pdecl.name)
            is_untyped = isinstance(target, _ProcSpec) and pdecl.name in target.untyped_vals
            exp_port_t = None if is_untyped else pdecl.typ
            ares = self._eval_expr(arg_ast, exp_port_t)
            if ares is None:
                return None
            param_node = _split_call_args(arg_ast)[1][0] if _is_value_of_param_ref(arg_ast) else arg_ast
            names_param = _is_param_ref(param_node)
            holds_list = names_param and isinstance(self.param_defaults.get(_param_ref_name(param_node)), list)
            feeds_one_item = isinstance(ares[1], types.ListT) and pdecl.typ == ares[1].elem
            if names_param and (feeds_one_item or (holds_list and not isinstance(pdecl.typ, types.ListT))):
                self.decline_reasons.append("a list parameter passed to a single-item port is one value")
                return None
            evaled_args.append((pdecl.name, ares[0], ares[1]))

        if isinstance(target, abt.Workflow):
            callee: abt.Task | abt.Workflow = target
        else:
            callee = _specialize_task_for_args(target, [at for _, _, at in evaled_args])
        if whole_list_ports:
            whole: abt.Task | None = None
            if len(whole_list_ports) == 1 and isinstance(target, _ProcSpec) and isinstance(callee, abt.ScriptTask):
                whole = _whole_list_task(callee, target.script, whole_list_ports[0])
            if whole is None:
                self.decline_reasons.append("a whole list reaches a port whose script cannot take it as arguments")
                return None
            callee = whole

        scatter_ports: list[tuple[str, abt.Expr, types.Type]] = []
        call_pairs: list[tuple[str, abt.Expr]] = []
        for (pname, ae, at), pdecl in zip(evaled_args, callee.inputs, strict=False):
            if pdecl.typ == types.ANY and at != types.ANY:
                call_pairs.append((pname, abt.BoxExpr(ae)))
            elif isinstance(at, types.ListT) and pdecl.typ == at.elem:
                scatter_ports.append((pname, ae, at.elem))
                call_pairs.append((pname, abt.Var(f"__sc_{pname}")))
            elif types.is_opt(pdecl.typ) and pdecl.typ.arms["Some"] == at:
                call_pairs.append((pname, abt.InjExpr("Some", ae, pdecl.typ)))
            else:
                call_pairs.append((pname, ae))

        if isinstance(callee, abt.Workflow):
            out_names = tuple(on for on, _ in callee.outputs)
            rec_t: types.Type = types.RecordT(statics.check_workflow(callee).output_types)
        else:
            out_names = tuple(o.name for o in callee.outputs)
            rec_t = types.RecordT({o.name: o.typ for o in callee.outputs})

        self.step_seq += 1
        sname = f"{sanitize_ident(mname.lower())}_{self.step_seq}"
        raw_call: abt.Expr = abt.CallExpr(callee, tuple(call_pairs))
        final_t: types.Type = rec_t
        if len(scatter_ports) == 1:
            sp_name, sp_list, _ = scatter_ports[0]
            binder = f"_it_{self.step_seq}"
            rebound = tuple((k, abt.Var(binder) if k == sp_name else v) for k, v in call_pairs)
            raw_call = abt.MapExpr(binder, abt.CallExpr(callee, rebound), sp_list)
            final_t = types.ListT(rec_t)
        elif len(scatter_ports) > 1:
            zvar = f"_zit_{self.step_seq}"
            sp_idx = {sp[0]: i for i, sp in enumerate(scatter_ports)}
            rebound = tuple(
                (k, abt.FieldExpr(abt.Var(zvar), f"_{sp_idx[k]}") if k in sp_idx else v) for k, v in call_pairs
            )
            raw_call = abt.MapExpr(
                zvar, abt.CallExpr(callee, rebound), abt.ZipExpr(tuple(sp[1] for sp in scatter_ports))
            )
            final_t = types.ListT(rec_t)

        self.bindings.append(abt.Binding(sname, raw_call, abt.StepMeta(sname)))
        step_ref = abt.Var(sname)
        self.proc_out_env[mname] = (step_ref, final_t, out_names)
        return step_ref, final_t

    def _eval_expr(self, node: Mapping[str, Any], expected_t: types.Type | None = None) -> tuple[abt.Expr, types.Type] | None:
        match node:
            case {"k": "Const"}:
                ok, cv = _const_val(node)
                if not ok or cv is None:
                    if expected_t is not None and types.is_opt(expected_t):
                        return abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), expected_t), expected_t
                    return None
                it = _infer_type_from_py(cv)
                val = _py_default_to_val(cv, it) if it is not None else None
                return (abt.Lit(val), it) if (it is not None and val is not None) else None
            case {"k": "Var", "name": name}:
                vname = str(name)
                if vname in self.ch_env:
                    return self.ch_env[vname]
                return self._ensure_param(vname, expected_t) if (not self.is_entry and vname in self.param_types) else None
            case {"k": "Prop", "obj": Mapping() as obj, "prop": prop_node}:
                ok_p, prop = _const_val(prop_node)
                if not (ok_p and isinstance(prop, str)):
                    return None
                if obj.get("k") == "Var" and obj.get("name") == "params":
                    return self._ensure_param(prop, expected_t)
                if obj.get("k") == "Var" and str(obj.get("name")) in self.proc_out_env and prop == "out":
                    pe, pt, out_names = self.proc_out_env[str(obj["name"])]
                    if len(out_names) == 1:
                        proj = _project_field(pe, pt, out_names[0], f"_p_{self.step_seq + 1}")
                        if proj is not None:
                            return proj
                    return pe, pt
                base_res = self._eval_expr(obj)
                if base_res is None:
                    return None
                return _project_field(base_res[0], base_res[1], prop, f"_p_{self.step_seq + 1}")
            case {"k": "BinaryExpression", "op": "[", "left": Mapping() as left, "right": right}:
                ok_k, idx_v = _const_val(right)
                if left.get("k") == "Var" and left.get("name") == "params" and ok_k and isinstance(idx_v, str):
                    return self._ensure_param(idx_v, expected_t)
                if ok_k and isinstance(idx_v, int):
                    base_res = self._eval_expr(left)
                    if base_res is not None and isinstance(base_res[1], types.RecordT) and 0 <= idx_v < len(base_res[1].items):
                        fn, ft = base_res[1].items[idx_v]
                        return abt.FieldExpr(base_res[0], fn), ft
                return None
            case {"k": "Call" | "StaticCall"}:
                return self._eval_call(node, expected_t)
            case _:
                return None

    def _unwrap_single_port(self, expr: abt.Expr, typ: types.Type) -> tuple[abt.Expr, types.Type]:
        rec_t = typ.elem if isinstance(typ, types.ListT) else typ
        if isinstance(rec_t, types.RecordT) and len(rec_t.items) == 1:
            proj = _project_field(expr, typ, rec_t.items[0][0], f"_u_{len(self.bindings) + 1}")
            if proj is not None:
                return proj
        return expr, typ

    def _lower_portable(self, wf_node: Mapping[str, Any], wf_name: str) -> abt.Workflow | None:
        for st in wf_node.get("main", ()):
            match st.get("expr"):
                case {
                    "k": "AssignmentExpression" | "DeclarationExpression",
                    "left": Mapping() as lhs,
                    "right": Mapping() as rhs,
                }:
                    res = self._eval_expr(rhs)
                    if res is None:
                        return None
                    if lhs.get("k") == "Var":
                        vname = str(lhs["name"])
                        self.ch_env[vname] = res
                        if self._hands_whole_list(rhs):
                            self.whole_list_vars.add(vname)
                        else:
                            self.whole_list_vars.discard(vname)
                    elif lhs.get("k") == "Tuple" and isinstance(res[1], types.RecordT):
                        for t_var, (fn, ft) in zip(lhs.get("items", ()), res[1].items, strict=False):
                            if isinstance(t_var, Mapping) and t_var.get("k") == "Var":
                                self.ch_env[str(t_var["name"])] = (abt.FieldExpr(res[0], fn), ft)
                case {"k": "Call"} as call_expr:
                    if self._eval_expr(call_expr) is None:
                        return None
                case _:
                    return None

        wf_outputs: list[tuple[str, abt.Expr]] = []
        out_stmts = wf_node.get("publishers") if self.is_entry else wf_node.get("emits")
        for st in out_stmts or ():
            match st.get("expr"):
                case {"k": "AssignmentExpression", "left": {"k": "Var", "name": name}, "right": Mapping() as rhs}:
                    res = self._eval_expr(rhs)
                    if res is None:
                        return None
                    wf_outputs.append((str(name), self._unwrap_single_port(res[0], res[1])[0]))
                case {"k": "Var" | "Prop"} as expr:
                    oname = str(expr["name"]) if expr["k"] == "Var" else str(_const_val(expr.get("prop"))[1])
                    res = self._eval_expr(expr)
                    if res is None:
                        return None
                    wf_outputs.append((oname, self._unwrap_single_port(res[0], res[1])[0]))

        if self.is_entry and not wf_outputs and self.bindings:
            last_var = self.bindings[-1].var
            _, last_t, out_names = next(
                ((e, t, ons) for e, t, ons in reversed(list(self.proc_out_env.values())) if e == abt.Var(last_var)),
                (abt.Var(last_var), types.UNIT, ()),
            )
            for fn in out_names:
                proj = _project_field(abt.Var(last_var), last_t, fn, f"_out_{fn}")
                if proj is not None:
                    wf_outputs.append((fn, proj[0]))

        in_decls = [
            abt.PortDecl(pn, pt, _py_default_to_val(self.param_defaults[pn], pt) if pn in self.param_defaults else None)
            for pn, pt in self.param_types.items()
        ]
        temp_env: dict[str, types.Type] = {d.name: d.typ for d in in_decls}
        fixed_bindings: list[abt.Binding] = []
        for b in self.bindings:
            fixed_e = _auto_project_single_record_args(b.expr, temp_env)
            bt, b_errs = statics.check_expr(temp_env, fixed_e, b.meta.origin)
            if b_errs or bt is None:
                self.decline_reasons.append(f"step {b.var!r} does not type-check as lifted")
                return None
            temp_env[b.var] = bt
            fixed_bindings.append(abt.Binding(b.var, fixed_e, b.meta))

        normalized_outputs: list[tuple[str, abt.Expr]] = []
        for oname, oexpr in wf_outputs:
            ot, _ = statics.check_expr(temp_env, oexpr)
            normalized_outputs.append((oname, self._unwrap_single_port(oexpr, ot)[0] if ot is not None else oexpr))

        wf = bind_step_outputs(
            abt.Workflow(wf_name, tuple(in_decls), tuple(fixed_bindings), tuple(normalized_outputs))
        )
        if not statics.check_workflow(wf).ok:
            self.decline_reasons.append("the lifted workflow does not type-check")
            return None
        return wf

    def lower(
        self, wf_node: Mapping[str, Any], wf_name: str, *, as_callable: bool = False
    ) -> tuple[abt.Workflow | abt.OpaqueTask | None, tuple[diagnostics.Diagnostic, ...]]:
        self._init_params(wf_node)
        wf = self._lower_portable(wf_node, wf_name)
        if wf is not None:
            return wf, ()
        reason = self.decline_reasons[0] if self.decline_reasons else "it uses a shape outside the lifted subset"
        note = _decline_note(f"workflow {wf_name!r}", reason)
        op_res = lower_opaque_workflow(
            modules=self.env.modules,
            mod_path=self.mod_path,
            wf_node=wf_node,
            wf_name=wf_name,
            param_types=self.param_types,
            param_defaults=self.param_defaults,
            companion_container=self.env.config.every_process.container,
            py_default_to_val=_py_default_to_val,
            resolve_callable=lambda cname: self.env.resolve_callable(self.mod_path, cname),
        )
        if isinstance(op_res, abt.OpaqueTask) and not as_callable:
            return wrap_opaque_workflow(wf_name, "sub", op_res), (note,)
        return op_res, (note,)


def _auto_project_single_record_args(expr: abt.Expr, env: Mapping[str, types.Type]) -> abt.Expr:
    """When `ch = PROC(...)` (a 1-output process) is passed directly as `NEXT_PROC(ch)`, project `ch.<only_out>`."""
    if isinstance(expr, abt.CallExpr):
        ports = {p.name: p.typ for p in expr.target.inputs}
        new_args: list[tuple[str, abt.Expr]] = []
        for aname, ae in expr.args:
            at, _ = statics.check_expr(env, ae)
            want = ports.get(aname)
            rec_t = at.elem if isinstance(at, types.ListT) else at
            proj = (
                _project_field(ae, at, rec_t.items[0][0], f"_proj_{aname}")
                if at is not None and isinstance(rec_t, types.RecordT) and len(rec_t.items) == 1
                else None
            )
            if proj is not None and want == proj[1]:
                new_args.append((aname, proj[0]))
            elif want == types.ANY and at is not None and at != types.ANY:
                new_args.append((aname, abt.BoxExpr(ae)))
            else:
                new_args.append((aname, ae))
        return abt.CallExpr(expr.target, tuple(new_args))
    if isinstance(expr, abt.MapExpr) and isinstance(expr.body, abt.CallExpr):
        ot, _ = statics.check_expr(env, expr.over)
        if isinstance(ot, types.ListT):
            return abt.MapExpr(
                expr.binder, _auto_project_single_record_args(expr.body, dict(env) | {expr.binder: ot.elem}), expr.over
            )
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
            return None, (nf_diag(diagnostics.Code.E104, f"Missing Nextflow script {str(path)!r}", "Check the `.nf` file path.", span),)

        resolved = path.resolve()
        config, config_diags = read_companion_config(resolved.parent, span)
        if config is None:
            return None, config_diags
        bundle, jvm_diags = extract_nf_ast(resolved, span, unit_texts(config))
        if bundle is None or jvm_diags:
            return None, jvm_diags
        config = replace(config, units=bundle.get("units") or {})

        modules: Mapping[str, Mapping[str, Any]] = bundle.get("modules") or {}
        for mod_path, mod in modules.items():
            for flag in mod.get("flags", ()):
                if flag.get("name") == "nextflow.enable.dsl" and _const_val(flag.get("value")) == (True, 1):
                    fspan = diagnostics.SourceSpan(mod_path, int(flag.get("line") or 1), int(flag.get("col") or 1))
                    return None, (
                        nf_diag(
                            diagnostics.Code.E102,
                            "Nextflow DSL1 (`nextflow.enable.dsl = 1`) is banned in Sophios",
                            "Migrate the script to Nextflow DSL2 (`nextflow.enable.dsl = 2` or `nextflow.enable.types = true`).",
                            fspan,
                        ),
                    )

        if raw_errs := bundle.get("errors") or []:
            diags: list[diagnostics.Diagnostic] = []
            for err in raw_errs:
                emsg = str(err.get("message") or "Invalid Nextflow script")
                espan = diagnostics.SourceSpan(
                    str(err.get("file") or resolved), int(err.get("line") or 1), int(err.get("col") or 1)
                )
                is_type_err = any(tok in emsg for tok in _NF_TYPE_ERR_TOKENS)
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
        default_span = span or diagnostics.SourceSpan(str(resolved), 1, 1)
        if entry_mod is None:
            return None, (
                nf_diag(
                    diagnostics.Code.E102,
                    f"Nextflow script {resolved.name!r} produced no AST module",
                    "Ensure the `.nf` file contains a valid Nextflow DSL2 process or workflow.",
                    default_span,
                ),
            )

        mod_env = _ModuleEnv(bundle, config)
        if name is not None:
            target_def = mod_env.resolve_callable(entry_key, name)
            if target_def is None:
                return None, (
                    nf_diag(
                        diagnostics.Code.E104,
                        f"Nextflow script {resolved.name!r} has no process or workflow named {name!r}",
                        f"Check the process/workflow name in {resolved.name!r}.",
                        default_span,
                    ),
                )
            return (target_def if isinstance(target_def, abt.Workflow) else target_def.task), tuple(mod_env.notes)

        workflows = entry_mod.get("workflows") or []
        processes = entry_mod.get("processes") or []
        if (entry_wf := next((w for w in workflows if w.get("entry")), None)) is not None:
            lifted, lift_diags = mod_env.lower_workflow(entry_key, entry_wf, sanitize_ident(resolved.stem))
            return lifted, (*lift_diags, *mod_env.notes)

        named_wfs = [w for w in workflows if not w.get("entry") and w.get("name")]
        if len(named_wfs) == 1 and not processes:
            w = named_wfs[0]
            lifted, lift_diags = mod_env.lower_workflow(entry_key, w, sanitize_ident(str(w["name"])))
            return lifted, (*lift_diags, *mod_env.notes)

        if not workflows and len(processes) == 1:
            spec = _ProcLowerer().lower(
                processes[0], _collect_records(entry_mod), config=config, modules=modules, mod_path=entry_key
            )
            return spec.task, spec.notes

        return None, (
            nf_diag(
                diagnostics.Code.E102,
                f"Nextflow script {resolved.name!r} has {len(processes)} processes and {len(named_wfs)} named workflows "
                "but no entry `workflow {}`",
                "Add an entry `workflow {}` block or select a specific definition via `<file.nf>#<NAME>`.",
                default_span,
            ),
        )
