"""Layer 1: Native DSL2 leaf process compiler (`RANK_0` scalar & `RANK_1` keyed) and Groovy literals.

Every portable task compiles directly to a native Nextflow DSL2 `process` (`input:`/`output:`/`script:`),
parameterized uniformly by `Rank` (`RANK_0` plain ports vs `RANK_1` `tuple val(_k), ...`).
"""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import enum
import math
import re
from typing import Any, assert_never

from sophios import conventions, diagnostics
from sophios.doors.protocols import sanitize_ident
from sophios.kernel import abt, types
from .codec import (
    NF_ENTRYPOINT_READ,
    NF_RUNSCRIPT_READ,
    NF_STUB_MSG,
    OPAQUE_PROC_RE,
    OPAQUE_WF_RE,
    alloc_ident,
    groovy_single_quote,
    render_process_directives,
    task_capability_notes,
    type_spec,
)

__all__ = [
    "Layer1Emitter",
    "NativeOutSpec",
    "NativePortSpec",
    "PortKind",
    "ProcessPlan",
    "Rank",
    "native_process_refusal",
    "g_lit",
    "g_str",
    "val_groovy",
]

_SAFE_BARE_RE = re.compile(r"[A-Za-z0-9_./:@%+=,-]+")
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


class Rank(enum.Enum):
    """Channel rank shared by Layer 1 processes and Layer 2 `Ch[A, T]` combinators."""

    RANK_0 = 0  # Scalar value channel `v` (singleton key erased)
    RANK_1 = 1  # Keyed stream channel `tuple(_k, v)`


class PortKind(enum.Enum):
    """Staging kind for one native Layer-1 process input port."""

    VAL = "val"
    PATH = "path"
    COMP_FILE = "comp_file"
    OPT_PATH = "opt_path"
    LIST_PATH = "list_path"
    OPT_LIST_PATH = "opt_list_path"
    WRITABLE_DIR = "writable_dir"


@dataclass(frozen=True, slots=True)
class NativePortSpec:
    """How Layer 2 feeds one input port into a native Layer-1 process."""

    name: str
    typ: types.Type
    kind: PortKind


@dataclass(frozen=True, slots=True)
class NativeOutSpec:
    """How Layer 2 reads one emitted output from a native Layer-1 process."""

    name: str
    emit_name: str
    typ: types.Type
    is_text: bool
    is_opt: bool
    is_list: bool = False
    comp_emits: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class ProcessPlan:
    """Compiled leaf process metadata returned by Layer 1 to Layer 2."""

    name: str
    rank: Rank
    input_ports: tuple[NativePortSpec, ...] = ()
    outputs: tuple[NativeOutSpec, ...] = ()
    has_done_key: bool = False
    guarded_trigger: bool = False
    tol_codes: frozenset[int] = frozenset()


def g_str(text: str) -> str:
    """Format `text` as a double-quoted Groovy string literal with `$` escaped."""
    escaped = "".join(
        _GROOVY_ESCAPES.get(ord(ch), f"\\u{ord(ch):04x}" if ord(ch) < 32 else ch)
        for ch in text
    )
    return f'"{escaped}"'


def g_lit(obj: Any) -> str:
    """Render a JSON-like Python value as a Groovy literal."""
    if obj is None:
        return "null"
    if isinstance(obj, bool):
        return "true" if obj else "false"
    if isinstance(obj, int):
        return f"{obj}L"
    if isinstance(obj, float):
        return repr(obj)
    if isinstance(obj, str):
        return g_str(obj)
    if isinstance(obj, (list, tuple)):
        return "[" + ", ".join(g_lit(item) for item in obj) + "]"
    if isinstance(obj, Mapping):
        if not obj:
            return "[:]"
        items = ", ".join(f"{g_str(str(k))}: {g_lit(v)}" for k, v in obj.items())
        return f"[{items}]"
    raise TypeError(f"Unsupported Groovy literal object: {obj!r}")


def _g_dquote_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("$", "\\$").replace('"""', '\\"\\"\\"')


def _sh_quote_lit(token: str) -> str:
    return token if _SAFE_BARE_RE.fullmatch(token) else "'" + token.replace("'", "'\"'\"'") + "'"


def val_groovy(val: abt.Val, typ: types.Type | None = None) -> str:
    """Render a Kernel `Val` in Layer-2 native Groovy representation."""
    match val:
        case abt.BoolVal(b):
            return "true" if b else "false"
        case abt.IntVal(n):
            return f"{n}L"
        case abt.FloatVal(x):
            if x == 0.0 and math.copysign(1.0, x) < 0:
                return "Double.valueOf(-0.0d)"
            return f"Double.valueOf({repr(x)}d)"
        case abt.StringVal(s):
            return g_str(s)
        case abt.FileVal(loc, bn, _, fmt, enc, comps):
            if not comps and not (isinstance(typ, types.FileT) and typ.companions):
                return f"nextflow.Nextflow.file([glob: false], {g_str(loc)})"
            ft = typ if isinstance(typ, types.FileT) else None
            eff_fmt = fmt if fmt is not None else (ft.default_fmt if ft else None)
            eff_enc = enc if enc is not None else (ft.enc if ft else None)
            c_lits = [
                f"[{g_str(sfx)}, _nf_file_obj({g_str(cf.loc)}, {g_str(cf.basename)}, null, null, [])]"
                for sfx, cf in comps
            ]
            return f"_nf_file_obj({g_str(loc)}, {g_str(bn)}, {g_lit(eff_fmt)}, {g_lit(eff_enc)}, [{', '.join(c_lits)}])"
        case abt.DirVal(loc):
            return f"nextflow.Nextflow.file([glob: false], {g_str(loc)})"
        case abt.ListVal(items):
            et = typ.elem if isinstance(typ, types.ListT) else None
            return "[" + ", ".join(val_groovy(it, et) for it in items) + "]"
        case abt.MapVal(entries):
            vt = typ.value if isinstance(typ, types.MapT) else None
            body = ", ".join(f"{g_str(k)}: {val_groovy(v, vt)}" for k, v in entries) if entries else ":"
            return f"[{body}]"
        case abt.RecordVal(fields):
            ft_map = typ.fields if isinstance(typ, types.RecordT) else {}
            body = ", ".join(f"{g_str(k)}: {val_groovy(v, ft_map.get(k))}" for k, v in fields) if fields else ":"
            return f"[{body}]"
        case abt.InjVal(lbl, payload):
            pt = typ.arms.get(lbl) if isinstance(typ, types.SumT) else None
            return f"['__tag__': {g_str(lbl)}, '__val__': {val_groovy(payload, pt)}]"
        case abt.DynVal(inner):
            it = abt.runtime_val_type(inner)
            return f"['__kind__': 'Dyn', 'spec': {g_lit(type_spec(it))}, '__val__': {val_groovy(inner, it)}]"
        case _:
            assert_never(val)


def _is_flat_path(typ: types.Type, *, allow_companions: bool = True) -> bool:
    if isinstance(typ, types.FileT):
        return allow_companions or not typ.companions
    if isinstance(typ, types.DirT):
        return typ.of is None
    if types.is_file_or_dir(typ) and isinstance(typ, types.SumT):
        return all(_is_flat_path(arm, allow_companions=allow_companions) for arm in typ.arms.values())
    return False


def _classify_input_port(
    typ: types.Type, *, writable: bool = False, force_comp: bool = False
) -> PortKind | None:
    """Classify a leaf task input port: file-free values -> `VAL`, flat path shapes -> native `path`."""
    if writable:
        return PortKind.WRITABLE_DIR if isinstance(typ, types.DirT) else None
    if force_comp or (isinstance(typ, types.FileT) and bool(typ.companions)):
        return PortKind.COMP_FILE if isinstance(typ, types.FileT) else None
    if not types.contains_path(typ, include_any=True):
        return PortKind.VAL
    if _is_flat_path(typ, allow_companions=False):
        return PortKind.PATH
    if (opt := types.opt_elem(typ)) is not None:
        if _is_flat_path(opt, allow_companions=False):
            return PortKind.OPT_PATH
        if isinstance(opt, types.ListT) and _is_flat_path(opt.elem, allow_companions=False):
            return PortKind.OPT_LIST_PATH
        return None
    if isinstance(typ, types.ListT) and _is_flat_path(typ.elem, allow_companions=False):
        return PortKind.LIST_PATH
    return None


def _is_native_output_type(typ: types.Type) -> bool:
    if not types.contains_path(typ, include_any=True) or _is_flat_path(typ):
        return True
    if (opt := types.opt_elem(typ)) is not None:
        return _is_flat_path(opt, allow_companions=False)
    return isinstance(typ, types.ListT) and _is_flat_path(typ.elem, allow_companions=False)


def _check_native_template(
    tmpl: abt.Template,
    port_types: Mapping[str, types.Type],
    *,
    is_output: bool = False,
    is_glob: bool = False,
) -> bool:
    if is_output and tmpl == (".",):
        return False
    for part in tmpl:
        if isinstance(part, str):
            if is_glob and ("{" in part or "}" in part):
                return False
            continue
        if part.port == "runtime":
            if part.field not in ("cores", "memory"):
                return False
            continue
        pt = port_types.get(part.port)
        if pt is None:
            return False
        base = types.opt_elem(pt) or pt
        match part.field:
            case None:
                continue
            case "basename" if _is_flat_path(base):
                continue
            case ("nameroot" | "nameext") if isinstance(base, types.FileT):
                continue
            case fld if isinstance(base, types.RecordT) and fld in base.fields:
                continue
            case _:
                return False
    return True


def _resolve_ref_type(ref: abt.PortRef, port_types: Mapping[str, types.Type]) -> types.Type | None:
    pt = port_types.get(ref.port)
    if pt is None or ref.field is None:
        return pt
    return pt.fields.get(ref.field) if isinstance(pt, types.RecordT) else None


def _ref_val(ref: abt.PortRef, var_map: Mapping[str, str]) -> str:
    var = var_map[ref.port]
    return var if ref.field is None else f"{var}[{groovy_single_quote(ref.field)}]"


def _check_native_word(word: abt.Word, port_types: Mapping[str, types.Type]) -> bool:
    match word:
        case abt.LitWord():
            return True
        case abt.HoleWord(ref):
            return _check_native_template((ref,), port_types)
        case abt.JoinWord(parts):
            return all(isinstance(p, (abt.LitWord, abt.HoleWord)) and _check_native_word(p, port_types) for p in parts)
        case abt.FlagWord(ref, words):
            st = _resolve_ref_type(ref, port_types)
            return st is not None and all(_check_native_word(w, port_types) for w in words)
        case abt.OptWord(ref, binder, words):
            st = _resolve_ref_type(ref, port_types)
            inner = types.opt_elem(st) if st is not None else None
            if inner is None or binder in port_types:
                return False
            return all(_check_native_word(w, dict(port_types) | {binder: inner}) for w in words)
        case abt.RepeatWord(ref, binder, words):
            st = _resolve_ref_type(ref, port_types)
            if not isinstance(st, types.ListT) or binder in port_types:
                return False
            return all(_check_native_word(w, dict(port_types) | {binder: st.elem}) for w in words)
        case _:
            return False


def native_process_refusal(task: abt.ExecTask | abt.ScriptTask) -> str | None:
    """Return a short reason if `task` is unsupported by the native Layer-1 Nextflow emitter, else None."""
    for p in task.inputs:
        if _classify_input_port(p.typ) is None:
            return f"input port {p.name!r} ({p.typ!r})"
    for o in task.outputs:
        if not _is_native_output_type(o.typ):
            return f"output port {o.name!r} ({o.typ!r})"
    port_types = {p.name: p.typ for p in task.inputs}
    for wp in conventions.writable_output_dir_ports(task):
        if not isinstance(port_types.get(wp), types.DirT):
            return f"writable dir port {wp!r}"
    staged_ports: set[str] = set()
    for st in task.stage:
        match st:
            case abt.StageInput(port, as_name):
                pt = port_types.get(port)
                if port in staged_ports or pt is None or not _is_flat_path(pt, allow_companions=False):
                    return f"staged input {port!r}"
                if not _check_native_template(as_name, port_types):
                    return f"stage path template for {port!r}"
                staged_ports.add(port)
            case abt.StageText(name, content):
                if not _check_native_template(name, port_types) or not _check_native_template(content, port_types):
                    return "staged text template"
            case abt.StageData(port, as_name):
                if port not in port_types or not _check_native_template(as_name, port_types):
                    return f"staged data {port!r}"
            case _:
                assert_never(st)
    for ek, ev in task.env:
        if not _check_native_template(ev, port_types):
            return f"env var {ek!r}"
    if isinstance(task, abt.ExecTask):
        if isinstance(task.cmd, abt.Command) and not _check_native_word(task.cmd.program, port_types):
            return "command program"
        if not all(_check_native_word(a, port_types) for a in task.cmd.args):
            return "command arguments"
    elif task.args and not all(_check_native_word(a, port_types) for a in task.args):
        return "script arguments"
    if task.stdin is not None and (task.stdin.field is not None or not isinstance(port_types.get(task.stdin.port), types.FileT)):
        return f"stdin port {task.stdin.port!r}"
    if task.stdout is not None and not _check_native_template(task.stdout, port_types, is_output=True):
        return "stdout template"
    if task.stderr is not None and not _check_native_template(task.stderr, port_types, is_output=True):
        return "stderr template"
    for out in task.outputs:
        match out.capture:
            case abt.StdoutCapture() | abt.StderrCapture():
                pass
            case abt.PathCapture(tmpl):
                if not _check_native_template(tmpl, port_types, is_output=True):
                    return f"output capture {out.name!r}"
            case abt.GlobCapture(tmpl):
                if isinstance(out.typ, types.FileT) and out.typ.companions:
                    if any(any(c in s for c in "*?[") for s in tmpl if isinstance(s, str)):
                        return f"companion glob capture {out.name!r}"
                if not _check_native_template(tmpl, port_types, is_output=True, is_glob=True):
                    return f"output glob capture {out.name!r}"
            case abt.ReadCapture(src):
                if not isinstance(src, (abt.StdoutCapture, abt.StderrCapture)):
                    if not _check_native_template(src, port_types, is_output=True):
                        return f"read capture {out.name!r}"
            case _:
                return f"output capture {out.name!r}"
    return None


def _format_scalar(expr: str, typ: types.Type) -> str:
    if types.is_enum(typ):
        return f"{expr}.__tag__"
    if isinstance(typ, types.FloatT):
        return f"_nf_float_str({expr})"
    return expr


def _format_val(expr: str, typ: types.Type) -> str:
    if (opt := types.opt_elem(typ)) is not None:
        return f"({expr}.__tag__ == 'Some' ? {_format_scalar(f'{expr}.__val__', opt)} : '')"
    return _format_scalar(expr, typ)


class _TaskEmit:
    """Per-task builder holding shared port/variable state for one native Layer-1 process."""

    def __init__(
        self,
        task: abt.ExecTask | abt.ScriptTask,
        *,
        engine: str,
        rank: Rank,
        tol_codes: frozenset[int],
        guarded_zero_in: bool,
        comp_ports: frozenset[str],
    ) -> None:
        self.task = task
        self.engine = engine
        self.rank = rank
        self.tol_codes = tol_codes
        self.guarded_zero_in = guarded_zero_in
        self.comp_ports = comp_ports
        self.port_types: dict[str, types.Type] = {p.name: p.typ for p in task.inputs}
        self.wports: frozenset[str] = frozenset(conventions.writable_output_dir_ports(task))
        self.stage_as_map: dict[str, abt.Template] = {
            st.port: st.as_name for st in task.stage if isinstance(st, abt.StageInput)
        }
        self.used_vars: set[str] = {"_k", "_go"}
        self.var_map: dict[str, str] = {}
        self.raw_var_map: dict[str, str] = {}
        self.staged_vars: dict[str, str] = {}

    def ref(
        self,
        ref: abt.PortRef,
        *,
        for_output: bool = False,
        port_types: Mapping[str, types.Type] | None = None,
        var_map: Mapping[str, str] | None = None,
    ) -> str:
        pt_map = self.port_types if port_types is None else port_types
        v_map = self.var_map if var_map is None else var_map
        if ref.port == "runtime":
            if ref.field == "cores":
                return "((task.cpus ?: 1) as long).toString()"
            return "((task.memory ? task.memory.toMega() : 1024L) as long).toString()"
        var = v_map[ref.port]
        pt = pt_map[ref.port]
        base = types.opt_elem(pt) or pt
        is_opt = types.opt_elem(pt) is not None
        if ref.port in self.wports:
            if ref.field == "basename":
                return f"{var}_name"
            if for_output and ref.port in self.stage_as_map:
                return self.tmpl(self.stage_as_map[ref.port], for_output=True)
            return self.staged_vars.get(ref.port, f"{var}_name")
        if ref.field is None:
            if for_output and ref.port in self.stage_as_map:
                return self.tmpl(self.stage_as_map[ref.port], for_output=True)
            if not for_output and ref.port in self.staged_vars:
                return self.staged_vars[ref.port]
            return _format_val(var, pt) if not types.contains_path(pt, include_any=True) else var
        if isinstance(base, types.RecordT) and ref.field in base.fields:
            rec_e = f"({var}.__tag__ == 'Some' ? {var}.__val__ : [:])" if is_opt else var
            return _format_val(f"{rec_e}[{groovy_single_quote(ref.field)}]", base.fields[ref.field])
        bn = f"{var}.toString().tokenize('/').last()"
        if ref.field == "basename":
            return bn
        if ref.field == "nameroot":
            return f"({bn}.lastIndexOf('.') > 0 ? {bn}.substring(0, {bn}.lastIndexOf('.')) : {bn})"
        if ref.field == "nameext":
            return f"({bn}.lastIndexOf('.') > 0 ? {bn}.substring({bn}.lastIndexOf('.')) : '')"
        raise AssertionError(f"Unsupported PortRef {ref!r}")

    def tmpl(self, tmpl: abt.Template, *, for_output: bool = False) -> str:
        if not tmpl:
            return "''"
        if len(tmpl) == 1:
            piece = tmpl[0]
            return groovy_single_quote(piece) if isinstance(piece, str) else self.ref(piece, for_output=for_output)
        parts = [
            groovy_single_quote(p) if isinstance(p, str) else f"({self.ref(p, for_output=for_output)}).toString()"
            for p in tmpl
        ]
        return " + ".join(parts)

    def nf_path(self, tmpl: abt.Template) -> str:
        if all(isinstance(p, str) for p in tmpl):
            raw = "".join(p for p in tmpl if isinstance(p, str))
            return groovy_single_quote(raw if raw == "/" else raw.rstrip("/"))
        pieces: list[str] = []
        for idx, piece in enumerate(tmpl):
            if isinstance(piece, str):
                text = piece.rstrip("/") if idx == len(tmpl) - 1 and piece != "/" else piece
                pieces.append(text.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$"))
            else:
                pieces.append(f"${{{self.ref(piece, for_output=True)}}}")
        return '"' + "".join(pieces) + '"'

    def word_sh(
        self,
        word: abt.Word,
        port_types: Mapping[str, types.Type] | None = None,
        var_map: Mapping[str, str] | None = None,
    ) -> str:
        pt_map = self.port_types if port_types is None else port_types
        v_map = self.var_map if var_map is None else var_map
        match word:
            case abt.LitWord(text):
                return groovy_single_quote(_sh_quote_lit(text))
            case abt.HoleWord(ref):
                return f"_nf_sh({self.ref(ref, port_types=pt_map, var_map=v_map)})"
            case abt.JoinWord(parts):
                joined = [
                    groovy_single_quote(p.text)
                    if isinstance(p, abt.LitWord)
                    else f"({self.ref(p.ref, port_types=pt_map, var_map=v_map)}).toString()"
                    for p in parts
                    if isinstance(p, (abt.LitWord, abt.HoleWord))
                ]
                return f"_nf_sh({' + '.join(joined)})"
            case abt.FlagWord(ref, inner_ws):
                fv = _ref_val(ref, v_map)
                st = _resolve_ref_type(ref, pt_map)
                assert st is not None
                cond = f"({fv}.__tag__ == 'Some' && {fv}.__val__)" if types.opt_elem(st) is not None else fv
                inner_sh = " + ' ' + ".join(self.word_sh(iw, pt_map, v_map) for iw in inner_ws)
                return f"({cond} ? ({inner_sh}) : '')"
            case abt.OptWord(ref, binder, inner_ws):
                ov = _ref_val(ref, v_map)
                st = _resolve_ref_type(ref, pt_map)
                inner_t = types.opt_elem(st) if st is not None else None
                assert inner_t is not None
                bvar = f"_b_{sanitize_ident(binder)}"
                inner_sh = " + ' ' + ".join(
                    self.word_sh(iw, dict(pt_map) | {binder: inner_t}, dict(v_map) | {binder: bvar}) for iw in inner_ws
                )
                if isinstance(inner_t, types.ListT) and _is_flat_path(inner_t.elem, allow_companions=False):
                    cond = f"{ov}_has"
                    arg_e = f"({ov} ? (({ov} instanceof List) ? {ov} : [{ov}]) : [])"
                elif not types.contains_path(inner_t, include_any=True):
                    cond = f"{ov}.__tag__ == 'Some'"
                    arg_e = f"{ov}.__val__"
                else:
                    cond = ov
                    arg_e = ov
                return f"({cond} ? ({{ {bvar} -> {inner_sh} }}({arg_e})) : '')"
            case abt.RepeatWord(ref, binder, inner_ws):
                rv = _ref_val(ref, v_map)
                pt = _resolve_ref_type(ref, pt_map)
                assert isinstance(pt, types.ListT)
                bvar = f"_r_{sanitize_ident(binder)}"
                inner_sh = " + ' ' + ".join(
                    self.word_sh(iw, dict(pt_map) | {binder: pt.elem}, dict(v_map) | {binder: bvar}) for iw in inner_ws
                )
                src_e = f"({rv} ? (({rv} instanceof List) ? {rv} : [{rv}]) : [])" if _is_flat_path(pt.elem) else rv
                return f"({src_e}.collect {{ {bvar} -> {inner_sh} }}.join(' '))"
            case _:
                assert_never(word)

    def build_inputs(self) -> tuple[list[NativePortSpec], list[str], bool]:
        """Classify leaf task inputs and emit Nextflow `input:` declarations."""
        kinds: dict[str, PortKind] = {}
        for p in self.task.inputs:
            v = alloc_ident(p.name, self.used_vars, prefix="in")
            self.raw_var_map[p.name] = v
            kind = _classify_input_port(p.typ, writable=p.name in self.wports, force_comp=p.name in self.comp_ports)
            assert kind is not None
            kinds[p.name] = kind
            self.var_map[p.name] = f"(({v} instanceof List) ? {v}[0] : {v})" if kind is PortKind.COMP_FILE else v

        path_count = sum(1 for k in kinds.values() if k is not PortKind.VAL)
        port_specs: list[NativePortSpec] = []
        raw_inputs: list[tuple[str, str]] = []
        for p in self.task.inputs:
            v = self.raw_var_map[p.name]
            kind = kinds[p.name]
            port_specs.append(NativePortSpec(p.name, p.typ, kind))
            match kind:
                case PortKind.WRITABLE_DIR:
                    raw_inputs.append(("val", f"{v}_name"))
                    raw_inputs.append(("path", f"{v}_src, arity: '0..*', stageAs: '__in_{v}/*'"))
                case PortKind.OPT_LIST_PATH:
                    raw_inputs.extend([("val", f"{v}_has"), ("path", f"{v}, arity: '0..*', stageAs: '__in_{v}_?/*'")])
                case PortKind.LIST_PATH:
                    raw_inputs.append(("path", f"{v}, arity: '0..*', stageAs: '__in_{v}_?/*'"))
                case PortKind.COMP_FILE:
                    raw_inputs.append(("path", f"{v}, stageAs: '__in_{v}/*'"))
                case PortKind.PATH | PortKind.OPT_PATH:
                    opts: list[str] = []
                    if kind is PortKind.OPT_PATH:
                        opts.append("arity: '0..*'")
                    if p.name in self.stage_as_map or path_count > 1:
                        opts.append(f"stageAs: '__in_{v}/*'")
                    tail = (", " + ", ".join(opts)) if opts else ""
                    raw_inputs.append(("path", f"{v}{tail}"))
                case PortKind.VAL:
                    raw_inputs.append(("val", v))
                case _:
                    assert_never(kind)

        used_trigger = False
        if self.rank is Rank.RANK_1:
            items = ["val(_k)", *(f"{q}({arg})" for q, arg in raw_inputs)]
            input_lines = [f"    tuple {', '.join(items)}"]
        elif not raw_inputs and self.guarded_zero_in:
            used_trigger = True
            input_lines = ["    val _go"]
        else:
            input_lines = [f"    {q} {arg}" for q, arg in raw_inputs]
        return port_specs, input_lines, used_trigger

    def build_outputs(self) -> tuple[list[NativeOutSpec], list[str], bool, bool, bool]:
        """Emit Nextflow `output:` declarations, companions, and completion keys."""
        stdout_t: abt.Template = (
            self.task.stdout if isinstance(self.task, abt.ExecTask) and self.task.stdout is not None else ("stdout",)
        )
        stderr_t: abt.Template = (
            self.task.stderr if isinstance(self.task, abt.ExecTask) and self.task.stderr is not None else ("stderr",)
        )
        needs_stdout = False
        needs_stderr = False
        used_emits: set[str] = {"_k_done", "_tol"}
        out_specs: list[NativeOutSpec] = []
        output_lines: list[str] = []
        need_done = bool(self.tol_codes)

        def _emit_path(path_body: str, ename: str, *, optional: bool = False) -> str:
            opt_s = ", optional: true" if optional else ""
            if self.rank is Rank.RANK_1:
                return f"    tuple val(_k), path({path_body}), emit: {ename}{opt_s}"
            return f"    path {path_body}{opt_s}, emit: {ename}"

        for out in self.task.outputs:
            ename = alloc_ident(out.name, used_emits, prefix="out")
            is_text = isinstance(out.capture, abt.ReadCapture)
            is_list = isinstance(out.typ, types.ListT)
            is_opt = types.opt_elem(out.typ) is not None
            base = types.opt_elem(out.typ) or (out.typ.elem if isinstance(out.typ, types.ListT) else out.typ)
            if is_opt or is_list:
                need_done = True
            nf_type = "dir" if isinstance(base, types.DirT) else "file"
            extra = ""
            opt_out = bool(self.tol_codes)
            match out.capture:
                case abt.StdoutCapture():
                    needs_stdout = True
                    out_tmpl = stdout_t
                case abt.StderrCapture():
                    needs_stderr = True
                    out_tmpl = stderr_t
                case abt.PathCapture(tmpl):
                    out_tmpl = tmpl
                    if is_opt:
                        opt_out = True
                case abt.GlobCapture(tmpl):
                    out_tmpl = tmpl
                    if is_list:
                        extra = ", arity: '0..*'"
                        opt_out = True
                    elif is_opt or opt_out:
                        opt_out = True
                    else:
                        extra = ", arity: '1'"
                case abt.ReadCapture(src):
                    if isinstance(src, abt.StdoutCapture):
                        needs_stdout = True
                        out_tmpl = stdout_t
                    elif isinstance(src, abt.StderrCapture):
                        needs_stderr = True
                        out_tmpl = stderr_t
                    else:
                        out_tmpl = src
                case _:
                    raise AssertionError(f"Unsupported capture {out.capture!r}")
            raw_lit = "".join(x for x in out_tmpl if isinstance(x, str))
            hid = ", hidden: true" if any(seg.startswith(".") for seg in raw_lit.split("/") if seg) else ""
            if isinstance(out.capture, (abt.StdoutCapture, abt.StderrCapture)):
                hid = ""
            pexpr = self.nf_path(out_tmpl)
            output_lines.append(_emit_path(f"{pexpr}, type: '{nf_type}'{extra}{hid}", ename, optional=opt_out))
            comp_emits: list[tuple[str, str]] = []
            if isinstance(base, types.FileT) and base.companions:
                for cidx, sfx in enumerate(sorted(base.companions)):
                    cemit = alloc_ident(f"{ename}__c{cidx}", used_emits, prefix="comp")
                    output_lines.append(
                        _emit_path(
                            f"{self.nf_path(out_tmpl + (sfx,))}, type: 'file'", cemit, optional=bool(self.tol_codes)
                        )
                    )
                    comp_emits.append((sfx, cemit))
            out_specs.append(NativeOutSpec(out.name, ename, out.typ, is_text, is_opt, is_list, tuple(comp_emits)))

        if self.tol_codes:
            output_lines.append(_emit_path("'.sophios_tol', hidden: true", "_tol", optional=True))
        has_done_key = (self.rank is Rank.RANK_1 and need_done) or bool(self.tol_codes) or (not output_lines)
        if has_done_key:
            done_decl = "    val(_k), emit: _k_done" if self.rank is Rank.RANK_1 else "    val(true), emit: _k_done"
            output_lines.append(done_decl)
        return out_specs, output_lines, needs_stdout, needs_stderr, has_done_key

    def build_script(self, container: str | None, needs_stdout: bool, needs_stderr: bool) -> tuple[list[str], list[str]]:
        """Emit Groovy locals and Bash lines for staging, env, and task execution."""
        groovy_defs: list[str] = []
        bash_lines: list[str] = []

        for st in self.task.stage:
            match st:
                case abt.StageInput(port, as_name, writable):
                    v = self.raw_var_map[port]
                    sv = f"_st_{v}"
                    groovy_defs.append(f"    def {sv} = {self.tmpl(as_name)}")
                    bash_lines.extend([
                        f"    if [ -e ${{_nf_sh({sv})}} ] || [ -L ${{_nf_sh({sv})}} ]; then echo StageInput_exists >&2; exit 1; fi",
                        f'    mkdir -p "\\$(dirname -- ${{_nf_sh({sv})}})"',
                    ])
                    if port in self.wports:
                        bash_lines.append(
                            f'    ${{{v}_src ? "cp -RL -- ${{_nf_sh({v}_src)}} ${{_nf_sh({sv})}}" : "mkdir -p -- ${{_nf_sh({sv})}}"}}'
                        )
                    elif writable:
                        bash_lines.append(f"    cp -RL -- ${{_nf_sh({v})}} ${{_nf_sh({sv})}}")
                    else:
                        bash_lines.append(
                            f'    ${{{v}.toString().startsWith("/") ? '
                            f'"ln -s -- ${{_nf_sh({v})}} ${{_nf_sh({sv})}}" : '
                            f'"ln -s -- \\"\\$PWD\\"/${{_nf_sh({v})}} ${{_nf_sh({sv})}}"}}'
                        )
                    self.staged_vars[port] = sv
                case abt.StageText(name, content):
                    nv = alloc_ident("st_name", self.used_vars, prefix="st")
                    bv = alloc_ident("st_body", self.used_vars, prefix="st")
                    groovy_defs.extend([f"    def {nv} = {self.tmpl(name)}", f"    def {bv} = {self.tmpl(content)}"])
                    bash_lines.extend([
                        f'    mkdir -p "\\$(dirname -- ${{_nf_sh({nv})}})"',
                        f"    printf '%s' ${{_nf_sh({bv})}} > ${{_nf_sh({nv})}}",
                    ])
                case abt.StageData(port, as_name):
                    v = self.raw_var_map[port]
                    nv = alloc_ident("st_name", self.used_vars, prefix="st")
                    bv = alloc_ident("st_data", self.used_vars, prefix="st")
                    spec_lit = g_lit(type_spec(self.port_types[port]))
                    groovy_defs.extend([
                        f"    def {nv} = {self.tmpl(as_name)}",
                        f"    def {bv} = _nf_stage_data({v}, {spec_lit})",
                    ])
                    bash_lines.extend([
                        f'    mkdir -p "\\$(dirname -- ${{_nf_sh({nv})}})"',
                        f"    printf '%s' ${{_nf_sh({bv})}} > ${{_nf_sh({nv})}}",
                    ])
                case _:
                    assert_never(st)

        if self.engine == "singularity" and container is not None:
            bash_lines.append('    export HOME="\\$PWD"')
        for ek, ev in self.task.env:
            bash_lines.append(f"    export {ek}=${{_nf_sh({self.tmpl(ev)})}}")

        def _emit_words(word_seq: Sequence[abt.Word], tokens: list[str]) -> None:
            for w in word_seq:
                match w:
                    case abt.LitWord(text):
                        tokens.append(_g_dquote_escape(_sh_quote_lit(text)))
                    case abt.HoleWord(ref):
                        tokens.append(f"${{_nf_sh({self.ref(ref)})}}")
                    case abt.JoinWord():
                        tokens.append(f"${{{self.word_sh(w)}}}")
                    case abt.FlagWord(ref, _) | abt.OptWord(ref, _, _) | abt.RepeatWord(ref, _, _):
                        wv = alloc_ident(f"w_{ref.port}", self.used_vars, prefix="w")
                        groovy_defs.append(f"    def {wv} = {self.word_sh(w)}")
                        tokens.append(f"${{{wv}}}")
                    case _:
                        assert_never(w)

        redirs: list[str] = []
        if self.task.stdin is not None:
            redirs.append(f"< ${{_nf_sh({self.ref(self.task.stdin)})}}")
        if self.task.stdout is not None:
            redirs.append(f"> ${{_nf_sh({self.tmpl(self.task.stdout)})}}")
        elif needs_stdout:
            redirs.append("> stdout")
        if self.task.stderr is not None:
            redirs.append(f"2> ${{_nf_sh({self.tmpl(self.task.stderr)})}}")
        elif needs_stderr:
            redirs.append("2> stderr")

        if isinstance(self.task, abt.ExecTask):
            is_ep = isinstance(self.task.cmd, abt.Entrypoint)
            cmd = self.task.cmd
            words = [cmd.program, *cmd.args] if isinstance(cmd, abt.Command) else list(cmd.args)
            cmd_tokens: list[str] = []
            if is_ep:
                ep_read = NF_RUNSCRIPT_READ if self.engine == "singularity" else NF_ENTRYPOINT_READ
                bash_lines.append("    " + _g_dquote_escape(ep_read))
                cmd_tokens.append(_g_dquote_escape('${__sophios_entrypoint[@]+"${__sophios_entrypoint[@]}"}'))
            _emit_words(words, cmd_tokens)
            cmd_line = " ".join(cmd_tokens)
            exec_line = f"( {cmd_line} ) {' '.join(redirs)}" if redirs else cmd_line
        else:
            interp_q = " ".join(_g_dquote_escape(_sh_quote_lit(tok)) for tok in self.task.interp)
            script_tokens: list[str] = [interp_q, ".sophios_script"]
            _emit_words(self.task.args, script_tokens)
            if self.task.body.endswith("\n") and "__SOPHIOS_EOF__" not in self.task.body and '"""' not in self.task.body:
                bash_lines.append("    cat <<'__SOPHIOS_EOF__' > .sophios_script")
                bash_lines.extend(_g_dquote_escape(ln) for ln in self.task.body.splitlines())
                bash_lines.append("__SOPHIOS_EOF__")
            else:
                groovy_defs.append(f"    def _script_body = {groovy_single_quote(self.task.body)}")
                bash_lines.append("    printf '%s' ${_nf_sh(_script_body)} > .sophios_script")
            exec_line = " ".join(script_tokens) + ((" " + " ".join(redirs)) if redirs else "")

        if self.tol_codes:
            bash_lines.extend([
                "    set +e",
                f"    {exec_line}",
                "    __sophios_rc=\\$?",
                "    set -e",
                f"    {_nf_tolerate_guard(self.tol_codes)}",
            ])
        else:
            bash_lines.append(f"    {exec_line}")
        return groovy_defs, bash_lines


def _nf_tolerate_guard(codes: frozenset[int]) -> str:
    """Return a compact POSIX shell snippet trapping tolerated exit codes into `.sophios_tol`."""
    if codes == conventions.TOLERATE_ANY_CODES:
        return 'if [ "\\$__sophios_rc" -ne 0 ]; then printf \'%s\' "\\$__sophios_rc" > .sophios_tol; fi'
    runs = conventions.tolerate_code_runs(codes)
    if all(hi - lo < 3 for lo, hi in runs):
        pat = "|".join(str(c) for c in sorted(codes))
        return (
            f'if [ "\\$__sophios_rc" -ne 0 ]; then case "\\$__sophios_rc" in '
            f'{pat}) printf \'%s\' "\\$__sophios_rc" > .sophios_tol ;; '
            f'*) exit "\\$__sophios_rc" ;; esac; fi'
        )
    clauses: list[str] = []
    for lo, hi in runs:
        if lo == hi:
            clauses.append(f'[ "\\$__sophios_rc" -eq {lo} ]')
        else:
            clauses.append(f'([ "\\$__sophios_rc" -ge {lo} ] && [ "\\$__sophios_rc" -le {hi} ])')
    cond = " || ".join(clauses)
    return (
        f'if [ "\\$__sophios_rc" -ne 0 ]; then if {cond}; '
        f'then printf \'%s\' "\\$__sophios_rc" > .sophios_tol; else exit "\\$__sophios_rc"; fi; fi'
    )


class Layer1Emitter:
    """Leaf process emitter producing native DSL2 and opaque Nextflow processes."""

    def __init__(self, *, engine: str = "docker") -> None:
        self._engine = engine
        self._proc_names_used: set[str] = set()
        self._proc_seq = 0
        self.proc_blocks: list[str] = []
        self.wf_blocks: list[str] = []
        self.include_lines: list[str] = []
        self.extra_files: dict[str, str] = {}
        self.config_rules: list[str] = []
        self.process_names: dict[str, str] = {}
        self.process_containers: dict[str, str] = {}
        self.notes: list[diagnostics.Diagnostic] = []

    def emit_task(
        self,
        task: abt.ExecTask | abt.ScriptTask,
        tol_codes: frozenset[int],
        *,
        rank: Rank,
        step_label: str,
        extra_labels: frozenset[str] = frozenset(),
        guarded_zero_in: bool = False,
        comp_ports: frozenset[str] = frozenset(),
    ) -> ProcessPlan:
        """Emit a native DSL2 Layer-1 `process` for `task`."""
        self.notes.extend(task_capability_notes(task, extra_labels=extra_labels))
        pname = alloc_ident(task.name, self._proc_names_used, prefix="P", upper=True)
        container = task.cmd.container if isinstance(task, abt.ExecTask) else task.container
        self.process_names[pname] = step_label or task.name
        if container is not None:
            self.process_containers[pname] = container

        builder = _TaskEmit(
            task,
            engine=self._engine,
            rank=rank,
            tol_codes=tol_codes,
            guarded_zero_in=guarded_zero_in,
            comp_ports=comp_ports,
        )
        port_specs, input_lines, used_trigger = builder.build_inputs()
        out_specs, output_lines, needs_stdout, needs_stderr, has_done_key = builder.build_outputs()
        groovy_defs, bash_lines = builder.build_script(container, needs_stdout, needs_stderr)

        directives = render_process_directives(task, self._engine, extra_labels=extra_labels)
        proc_parts: list[str] = [f"process {pname} {{"]
        if directives:
            proc_parts.extend([*directives, ""])
        if input_lines:
            proc_parts.extend(["    input:", *input_lines, ""])
        if output_lines:
            proc_parts.extend(["    output:", *output_lines, ""])
        proc_parts.extend([
            "    script:", *groovy_defs, '    """', *bash_lines, '    """', "",
            "    stub:", f"    \"echo '{NF_STUB_MSG}' >&2; exit 1\"", "}",
        ])
        self.proc_blocks.append("\n".join(proc_parts))
        return ProcessPlan(
            name=pname,
            rank=rank,
            input_ports=tuple(port_specs),
            outputs=tuple(out_specs),
            has_done_key=has_done_key,
            guarded_trigger=used_trigger,
            tol_codes=tol_codes,
        )

    def emit_opaque(
        self,
        task: abt.OpaqueTask,
        *,
        step_label: str,
        extra_labels: frozenset[str] = frozenset(),
    ) -> str:
        """Emit an `OpaqueTask('nextflow')` bundled include or inline DSL2 process/workflow."""
        assert isinstance(task.payload, Mapping)
        if opaque_labels := (task.labels | extra_labels):
            names = ", ".join(sorted(opaque_labels))
            self.notes.append(
                diagnostics.Diagnostic(
                    diagnostics.Severity.NOTE,
                    diagnostics.Code.E303,
                    (
                        f"Ignoring scheduling labels ({names}) on imported Nextflow process {task.name!r}: "
                        "opaque Nextflow blocks are kept verbatim."
                    ),
                    target="nextflow",
                )
            )
        payload = task.payload
        is_wf = bool(payload.get("is_workflow"))
        self._proc_seq += 1
        if (
            isinstance(payload.get("entry_rel"), str)
            and isinstance(payload.get("entry_name"), str)
            and isinstance(payload.get("module_files"), Mapping)
        ):
            entry_name = str(payload["entry_name"])
            alias = f"OPAQUE_{sanitize_ident(entry_name)}_{self._proc_seq}"
            for key in ("module_files", "bin_files"):
                if isinstance(files_map := payload.get(key), Mapping):
                    self.extra_files.update({str(k): str(v) for k, v in files_map.items()})
            inc_path = "./" + str(payload["entry_rel"]).removesuffix(".nf")
            self.include_lines.append(f"include {{ {entry_name} as {alias} }} from {g_str(inc_path)}")
            pcont = payload.get("process_container")
            eff_cont = pcont if isinstance(pcont, str) and pcont else task.container
            if not is_wf:
                self.process_names[alias] = step_label or entry_name
                if eff_cont is not None:
                    self.process_containers[alias] = eff_cont
            cfg_items: list[str] = []
            if not is_wf and payload.get("scatter_safe", True):
                cfg_items.append("fair = true")
            if isinstance(pcont, str) and pcont:
                cfg_items.append(f"container = {g_str(pcont)}")
            if cfg_items:
                sel = f"(.+:)?{alias}(:.*)?" if is_wf else f"(.+:)?{alias}"
                self.config_rules.append(f"    withName: {g_str(sel)} {{ {'; '.join(cfg_items)} }}")
            return alias

        raw_text = str(payload["text"]).strip()
        if is_wf:
            mw = OPAQUE_WF_RE.search(raw_text)
            assert mw is not None
            wname = f"OPAQUE_{sanitize_ident(mw.group(1) or task.name)}_{self._proc_seq}"
            self.wf_blocks.append(OPAQUE_WF_RE.sub(f"workflow {wname} {{", raw_text, count=1))
            return wname

        m = OPAQUE_PROC_RE.search(raw_text)
        assert m is not None
        orig_name = m.group(1)
        pname = f"OPAQUE_{sanitize_ident(orig_name)}_{self._proc_seq}"
        self.process_names[pname] = step_label or orig_name
        if task.container is not None:
            self.process_containers[pname] = task.container
        rewritten = OPAQUE_PROC_RE.sub(f"process {pname}", raw_text, count=1)
        if payload.get("scatter_safe", True) and not re.search(r"(?m)^\s*fair\b", rewritten):
            rewritten = re.sub(rf"(process\s+{re.escape(pname)}\s*\{{)", r"\1\n    fair true", rewritten, count=1)
        self.proc_blocks.append(rewritten)
        return pname
