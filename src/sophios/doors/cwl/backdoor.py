"""Standard CWL v1.2 back door lowering Kernel ABTs to multi-file CWL v1.2 bundles."""
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import math
from typing import Any, assert_never

from sophios import diagnostics
from sophios.doors.protocols import (
    Artifact,
    Lowered,
    Refused,
    TargetReport,
    alloc_secret_ports,
    child_exprs,
    lower_code_task,
    lower_tolerate_workflows,
    sanitize_ident,
    tolerate_codes_tag,
    workflow_secrets,
)
from sophios.kernel import abt, statics, types
from ._bundle import flatten_cwl_artifact
from .audit import audit_cwl_workflow, relocation_key
from .codec import (
    CWL_MAX_SAFE_INT,
    CwlIntOverflowError,
    EdamCodec,
    check_cwl_type,
    decode_cwl,
    dump_cwl,
    encode_cwl,
    parse_cwl_main_doc,
    to_cwl_type,
    wire_test_js,
)

__all__ = ["CWL_MAX_SAFE_INT", "CwlBackdoor", "CwlIntOverflowError", "decode_cwl", "encode_cwl"]


def _render_pred_js(pred: abt.Pred, env: Mapping[str, types.Type], js_vars: Mapping[str, str]) -> str:
    """Compile Kernel `abt.Pred` into exact-semantics CWL JavaScript expressions."""
    match pred:
        case abt.PLit(val):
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
                case abt.ListVal() | abt.MapVal() | abt.RecordVal():
                    return json.dumps(encode_cwl(val, pred.of or abt.runtime_val_type(val)))
                case _:
                    return "null"
        case abt.PVar(name):
            return js_vars.get(name, f"inputs[{json.dumps(name)}]")
        case abt.PField(target, fld):
            return f"({_render_pred_js(target, env, js_vars)}[{json.dumps(fld)}])"
        case abt.PIndex(target, idx):
            tt, _ = statics.check_pred(env, target)
            ts = _render_pred_js(target, env, js_vars)
            is_ = _render_pred_js(idx, env, js_vars)
            if isinstance(tt, types.MapT):
                return (
                    f"(function(m,k){{var o=JSON.parse(m);"
                    f"if(!Object.prototype.hasOwnProperty.call(o,k))throw new Error('KEY_NOT_FOUND');"
                    f"return o[k];}})({ts},{is_})"
                )
            return f"(function(a,i){{if(i<0||i>=a.length)throw new Error('INDEX_OUT_OF_BOUNDS');return a[i];}})({ts},{is_})"
        case abt.PLen(target):
            tt, _ = statics.check_pred(env, target)
            ts = _render_pred_js(target, env, js_vars)
            if isinstance(tt, types.MapT):
                return f"(Object.keys(JSON.parse({ts})).length)"
            return f"({ts}.length)"
        case abt.PHas(target, key):
            ts = _render_pred_js(target, env, js_vars)
            ks = _render_pred_js(key, env, js_vars)
            return f"(Object.prototype.hasOwnProperty.call(JSON.parse({ts}), {ks}))"
        case abt.PIsTag(target, lbl):
            tt, _ = statics.check_pred(env, target)
            ts = _render_pred_js(target, env, js_vars)
            match tt:
                case types.SumT() if types.is_opt(tt):
                    return f"({ts} === null)" if lbl == "Null" else f"({ts} !== null)"
                case types.SumT() if types.is_enum(tt):
                    return f"({ts} === {json.dumps(lbl)})"
                case types.SumT() if lbl in tt.arms:
                    return wire_test_js(ts, tt.arms[lbl])
                case _:
                    return "false"
        case abt.PNot(op):
            return f"(!({_render_pred_js(op, env, js_vars)}))"
        case abt.PAnd(l, r):
            return f"({_render_pred_js(l, env, js_vars)} && {_render_pred_js(r, env, js_vars)})"
        case abt.POr(l, r):
            return f"({_render_pred_js(l, env, js_vars)} || {_render_pred_js(r, env, js_vars)})"
        case abt.PCmp(op, l, r):
            ls = _render_pred_js(l, env, js_vars)
            rs = _render_pred_js(r, env, js_vars)
            js_op = "===" if op == "==" else ("!==" if op == "!=" else op)
            return f"({ls} {js_op} {rs})"
        case _:
            assert_never(pred)


@dataclass(slots=True)
class _BindingRef:
    """How a Kernel `let` binder is wired: one CWL source, or a lazy Record (or List* of Records) kept as ports."""

    typ: types.Type
    source: str | None = None
    step_ports: dict[str, str] | None = None


def _contains_cwl_expr(node: Any) -> bool:
    match node:
        case str():
            return "$(" in node or "${" in node
        case list():
            return any(_contains_cwl_expr(it) for it in node)
        case Mapping():
            return any(_contains_cwl_expr(v) for v in node.values())
        case _:
            return False


def _unwrap_file_type(typ: types.Type) -> types.FileT | None:
    cur: types.Type = typ
    while True:
        if isinstance(cur, types.FileT):
            return cur
        if isinstance(cur, types.ListT):
            cur = cur.elem
        elif types.is_opt(cur):
            cur = cur.arms["Some"]
        else:
            return None


def _is_non_null_raw_cwl(raw_type: Any) -> bool:
    if isinstance(raw_type, str):
        return not raw_type.endswith("?") and raw_type not in {"null", "Any"}
    if isinstance(raw_type, list):
        return "null" not in raw_type
    return isinstance(raw_type, Mapping)


def _has_narrow_numeric(raw_type: Any) -> bool:
    match raw_type:
        case str():
            return raw_type.rstrip("?[]") in {"int", "float"}
        case list():
            return any(_has_narrow_numeric(item) for item in raw_type)
        case Mapping():
            return _has_narrow_numeric(raw_type.get("type")) or _has_narrow_numeric(raw_type.get("items"))
        case _:
            return False


def _opaque_port_types(payload: object) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read raw CWL input/output type specs from an `Opaque('cwl')` payload."""
    if not isinstance(payload, Mapping) or not isinstance(raw_text := payload.get("text"), str):
        return {}, {}
    doc = parse_cwl_main_doc(raw_text)
    if doc is None:
        return {}, {}

    def _caller_type(spec: Any) -> Any:
        if not (isinstance(spec, Mapping) and "type" in spec):
            return spec
        raw = spec["type"]
        if "default" not in spec or not _is_non_null_raw_cwl(raw):
            return raw
        return ["null", *raw] if isinstance(raw, list) else ["null", raw]

    def _extract(section: Any) -> dict[str, Any]:
        if isinstance(section, Mapping):
            return {str(k): _caller_type(v) for k, v in section.items()}
        if isinstance(section, list):
            return {
                str(it["id"]): _caller_type(it)
                for it in section
                if isinstance(it, Mapping) and "id" in it and "type" in it
            }
        return {}

    return _extract(doc.get("inputs")), _extract(doc.get("outputs"))


def _const_step_val(expr: abt.Expr) -> tuple[abt.Val, types.Type] | None:
    match expr:
        case abt.Lit(val, of):
            return val, (of if of is not None else abt.runtime_val_type(val))
        case abt.InjExpr(lbl, payload, as_type):
            if types.is_enum(as_type):
                return abt.InjVal(lbl, abt.UNIT_VAL), as_type
            return (abt.InjVal(lbl, sub[0]), as_type) if (sub := _const_step_val(payload)) is not None else None
        case abt.BoxExpr(inner):
            return (abt.DynVal(sub[0]), types.ANY) if (sub := _const_step_val(inner)) is not None else None
        case abt.WidenExpr(inner, to_type):
            return (sub[0], to_type) if (sub := _const_step_val(inner)) is not None else None
        case abt.ListExpr(items, elem_t):
            vals = [sub[0] for it in items if (sub := _const_step_val(it)) is not None]
            return (abt.ListVal(tuple(vals)), types.ListT(elem_t)) if len(vals) == len(items) else None
        case _:
            return None


def _any_val(val: abt.Val, pred: Callable[[abt.Val], bool]) -> bool:
    if pred(val):
        return True
    match val:
        case abt.ListVal(items):
            return any(_any_val(x, pred) for x in items)
        case abt.MapVal(items) | abt.RecordVal(items):
            return any(_any_val(v, pred) for _, v in items)
        case abt.InjVal(_, payload) | abt.DynVal(payload):
            return _any_val(payload, pred)
        case _:
            return False


def _fold_call_arg(aexpr: abt.Expr, decl: abt.PortDecl | None) -> tuple[bool, Any]:
    is_lit_null = (isinstance(aexpr, abt.InjExpr) and types.is_opt(aexpr.as_type) and aexpr.label == "Null") or (
        isinstance(aexpr, abt.Lit)
        and isinstance(aexpr.value, abt.InjVal)
        and aexpr.value.label == "Null"
        and decl is not None
        and types.is_opt(decl.typ)
    )
    if is_lit_null:
        if decl is None or decl.default is None or (isinstance(decl.default, abt.InjVal) and decl.default.label == "Null"):
            return True, None
        return False, None
    if (cv := _const_step_val(aexpr)) is not None and not _any_val(
        cv[0], lambda v: isinstance(v, abt.RecordVal) and any(k == "class" for k, _ in v.items)
    ):
        enc = encode_cwl(cv[0], cv[1], for_doc=True)
        if enc is not None:
            return True, {"default": enc}
    return False, None


def _collect_after_targets(wf: abt.Workflow) -> set[str]:
    """Collect all binding names referenced by any `AfterExpr` directly inside `wf`."""
    targets: set[str] = set()

    def _walk(expr: abt.Expr) -> None:
        if isinstance(expr, abt.AfterExpr):
            targets.update(expr.deps)
        for ch in child_exprs(expr):
            _walk(ch)

    for b in wf.bindings:
        _walk(b.expr)
    for _, oe in wf.outputs:
        _walk(oe)
    return targets


# ----------------------------------------------------------------------
# Layer 1: Leaf CommandLineTool Emitter (exact dual of CwlImporter)
# ----------------------------------------------------------------------


def _src_type(ref: abt.PortRef, port_types: Mapping[str, types.Type]) -> types.Type | None:
    pt = port_types.get(ref.port)
    if ref.field is None or pt is None:
        return pt
    return pt.fields.get(ref.field) if isinstance(pt, types.RecordT) else None


def _ref_obj_js(ref: abt.PortRef, js_vars: Mapping[str, str] | None = None) -> str:
    base = js_vars[ref.port] if (js_vars is not None and ref.port in js_vars) else f"inputs[{json.dumps(ref.port)}]"
    return f"{base}[{json.dumps(ref.field)}]" if ref.field is not None else base


def _port_js(
    ref: abt.PortRef, port_types: Mapping[str, types.Type],
    js_vars: Mapping[str, str] | None = None, staged_as: Mapping[str, str] | None = None,
) -> str:
    if ref.port == "runtime":
        return "runtime.cores" if ref.field == "cores" else "runtime.ram"
    if ref.field is None and staged_as is not None and ref.port in staged_as:
        return staged_as[ref.port]
    obj = _ref_obj_js(ref, js_vars)
    st = _src_type(ref, port_types) if ref.field is not None else port_types.get(ref.port)
    st = st.arms["Some"] if types.is_opt(st) else st
    return f"{obj}.path" if types.is_file_or_dir(st) else obj


def _str_js(
    ref: abt.PortRef, port_types: Mapping[str, types.Type],
    js_vars: Mapping[str, str] | None = None, staged_as: Mapping[str, str] | None = None,
) -> str:
    expr = _port_js(ref, port_types, js_vars, staged_as)
    st = _src_type(ref, port_types)
    if types.is_opt(st):
        st = st.arms["Some"]
    if isinstance(st, types.FloatT):
        return f"(function(v){{return Math.abs(v)<1e16&&Number.isInteger(v)?v.toFixed(1):String(v);}})({expr})"
    return f"String({expr})"


def _tmpl_js(
    tmpl: abt.Template, port_types: Mapping[str, types.Type],
    js_vars: Mapping[str, str] | None = None, staged_as: Mapping[str, str] | None = None,
) -> str:
    if not tmpl:
        return '""'
    return " + ".join(
        json.dumps(p) if isinstance(p, str) else _str_js(p, port_types, js_vars, staged_as) for p in tmpl
    )


def _tmpl_str_or_js(
    tmpl: abt.Template, port_types: Mapping[str, types.Type], staged_as: Mapping[str, str] | None = None,
) -> str:
    if all(isinstance(part, str) for part in tmpl):
        lit = "".join(part for part in tmpl if isinstance(part, str))
        if "$(" not in lit and "${" not in lit:
            return lit
    return f"$({_tmpl_js(tmpl, port_types, staged_as=staged_as)})"


def _word_to_js_array(
    word: abt.Word, port_types: Mapping[str, types.Type],
    js_vars: Mapping[str, str] | None = None, staged_as: Mapping[str, str] | None = None,
) -> str:
    active = dict(js_vars) if js_vars is not None else {}

    def _concat(ws: tuple[abt.Word, ...], pt: Mapping[str, types.Type], env: Mapping[str, str]) -> str:
        arrs = [_word_to_js_array(w, pt, env, staged_as) for w in ws]
        return f"[].concat({', '.join(arrs)})" if arrs else "[]"

    match word:
        case abt.LitWord(text):
            return f"[{json.dumps(text)}]"
        case abt.HoleWord(ref):
            return f"[{_str_js(ref, port_types, active, staged_as)}]"
        case abt.JoinWord(parts):
            pieces = [
                json.dumps(p.text) if isinstance(p, abt.LitWord) else _str_js(p.ref, port_types, active, staged_as)
                for p in parts
            ]
            return f"[{' + '.join(pieces)}]"
        case abt.FlagWord(src, words):
            return f"({_ref_obj_js(src, active)} === true ? ({_concat(words, port_types, active)}) : [])"
        case abt.OptWord(src, binder, words):
            st = _src_type(src, port_types)
            js_var = f"_w_{binder}"
            sub_pt = dict(port_types) | {binder: st.arms["Some"] if types.is_opt(st) else types.ANY}
            joined = _concat(words, sub_pt, active | {binder: js_var})
            src_js = _ref_obj_js(src, active)
            return f"({src_js} !== null ? (function({js_var}){{ return {joined}; }})({src_js}) : [])"
        case abt.RepeatWord(src, binder, words):
            st = _src_type(src, port_types)
            js_var = f"_w_{binder}"
            sub_pt = dict(port_types) | {binder: st.elem if isinstance(st, types.ListT) else types.ANY}
            joined = _concat(words, sub_pt, active | {binder: js_var})
            return f"({_ref_obj_js(src, active)}.reduce(function(_acc, {js_var}){{ return _acc.concat({joined}); }}, []))"
        case _:
            assert_never(word)


def _needs_reqs(needs: abt.Needs) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    reqs: list[dict[str, Any]] = []
    hints: list[dict[str, Any]] = []
    ns: dict[str, str] = {}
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
        ns["cwltool"] = "http://commonwl.org/cwltool#"
        hints.append({"class": "cwltool:CUDARequirement", **cuda})
    return reqs, hints, ns


def _js_guard(expr: str, v: str, cond: str, label: str) -> str:
    return f"(function({v}){{if({cond})throw new Error('CaptureFailed: expected {label}');return {v};}})({expr})"


def _cwl_read_wire_js(expr: str, typ: types.Type, depth: int = 0, *, check: bool = False) -> str:
    """Convert parsed JSON `expr` to CWL wire shape; validate inner values under `Map` (CWL wire is `string`)."""
    v = f"_rv{depth}"
    not_obj = f"!{v}||typeof {v}!=='object'||Array.isArray({v})"
    match typ:
        case types.BoolT() if check:
            return _js_guard(expr, v, f"typeof {v}!=='boolean'", "Bool")
        case types.IntT():
            return _js_guard(
                expr,
                v,
                f"typeof {v}!=='number'||!isFinite({v})||Math.floor({v})!=={v}||Math.abs({v})>{CWL_MAX_SAFE_INT}",
                "Int",
            )
        case types.FloatT() if check:
            return _js_guard(expr, v, f"typeof {v}!=='number'||!isFinite({v})", "Float")
        case types.StringT() if check:
            return _js_guard(expr, v, f"typeof {v}!=='string'", "String")
        case types.ListT(elem):
            it = f"_ri{depth}"
            sub = _cwl_read_wire_js(it, elem, depth + 1, check=check)
            if not check and sub == it:
                return expr
            guard = f"if(!Array.isArray({v}))throw new Error('CaptureFailed: expected List');"
            return f"(function({v}){{{guard}return {v}.map(function({it}){{return {sub};}});}})({expr})"
        case types.MapT(val_t):
            k = f"_rk{depth}"
            o = f"_ro{depth}"
            sub = _cwl_read_wire_js(f"{v}[{k}]", val_t, depth + 1, check=True)
            return (
                f"(function({v}){{if({not_obj})throw new Error('CaptureFailed: expected Map');"
                f"var {o}={{}};Object.keys({v}).sort().forEach(function({k}){{{o}[{k}]={sub};}});"
                f"return JSON.stringify({o});}})({expr})"
            )
        case types.RecordT(()):
            return (
                f"(function({v}){{if({v}!==null&&({not_obj}||Object.keys({v}).length!==0))"
                f"throw new Error('CaptureFailed: expected Unit');return null;}})({expr})"
            )
        case types.RecordT(items):
            o = f"_ro{depth}"
            pairs = [(fn, _cwl_read_wire_js(f"{v}[{json.dumps(fn)}]", ft, depth + 1, check=check)) for fn, ft in items]
            guard = f"if({not_obj}||Object.keys({v}).length!=={len(items)})throw new Error('CaptureFailed: expected Record');"
            assigns = "".join(
                f"if(!Object.prototype.hasOwnProperty.call({v},{json.dumps(fn)}))"
                f"throw new Error('CaptureFailed: missing field {fn}');{o}[{json.dumps(fn)}]={sub};"
                for fn, sub in pairs
            )
            return f"(function({v}){{{guard}var {o}={{}};{assigns}return {o};}})({expr})"
        case types.SumT() as st if types.is_opt(st):
            inner = _cwl_read_wire_js(v, st.arms["Some"], depth + 1, check=check)
            return expr if (not check and inner == v) else f"(function({v}){{return {v}===null?null:{inner};}})({expr})"
        case types.SumT(items) if types.is_enum(typ):
            if not check:
                return expr
            lits = json.dumps([lbl for lbl, _ in items])
            return _js_guard(expr, v, f"typeof {v}!=='string'||{lits}.indexOf({v})===-1", "Enum")
        case types.SumT(items):
            k = f"_rk{depth}"
            cases = "".join(
                f"if({k}==={json.dumps(lbl)})return {_cwl_read_wire_js(f'{v}[{k}]', at, depth + 1, check=check)};"
                for lbl, at in items
            )
            return (
                f"(function({v}){{if({not_obj}||Object.keys({v}).length!==1)"
                f"throw new Error('CaptureFailed: expected Sum');"
                f"var {k}=Object.keys({v})[0];{cases}throw new Error('CaptureFailed: unknown Sum arm');}})({expr})"
            )
        case _:
            return expr


def _capture_output(
    out: abt.OutputDecl,
    port_types: Mapping[str, types.Type],
    tol: bool,
    *,
    stdout_glob: str = "stdout",
    stderr_glob: str = "stderr",
) -> tuple[dict[str, Any], str | None, str | None]:
    out_type = types.opt_t(out.typ) if tol and not types.is_opt(out.typ) else out.typ
    entry: dict[str, Any] = {"type": to_cwl_type(out_type, f"out_{out.name}")}
    file_t = _unwrap_file_type(out.typ)
    is_nullable = types.is_opt(out_type)
    if file_t is not None and file_t.companions:
        entry["secondaryFiles"] = sorted(file_t.companions)
    edam = EdamCodec.to_edam(file_t.fmt) if file_t is not None else None
    if edam is not None and not is_nullable:
        entry["format"] = edam
    stamp_fmt = edam if (edam is not None and is_nullable) else None
    ret_one = f"var f = self[0]; f.format = {json.dumps(stamp_fmt)}; return f;" if stamp_fmt else "return self[0];"
    stdout_name: str | None = None
    stderr_name: str | None = None

    single_eval = (
        f"${{ if (self.length !== 1) return null; {ret_one} }}"
        if tol
        else "${ if (self.length !== 1) throw new Error('CaptureFailed: ' + self.length); return self[0]; }"
    )
    opt_eval = (
        f"${{ if (self.length === 0) return null; if (self.length === 1) {{ {ret_one} }}"
        " throw new Error('CaptureFailed: ambiguous Opt path'); }"
    )
    match out.capture:
        case abt.StdoutCapture() | abt.StderrCapture():
            if isinstance(out.capture, abt.StdoutCapture):
                stdout_name = gexpr = stdout_glob
            else:
                stderr_name = gexpr = stderr_glob
            ob: dict[str, Any] = {"glob": gexpr}
            if tol:
                ob["outputEval"] = f"${{ if (!self.length) return null; {ret_one} }}"
            entry["outputBinding"] = ob
        case abt.PathCapture(tmpl):
            gexpr = f"$({_tmpl_js(tmpl, port_types)})"
            entry["outputBinding"] = {"glob": gexpr, "outputEval": opt_eval if types.is_opt(out.typ) else single_eval}
        case abt.GlobCapture(tmpl):
            gexpr = f"$({_tmpl_js(tmpl, port_types)})"
            if isinstance(out.typ, types.ListT):
                stamp = f" for (var i = 0; i < xs.length; i++) xs[i].format = {json.dumps(stamp_fmt)};" if stamp_fmt else ""
                eval_js = (
                    "${ var xs = self.slice().sort(function(a, b) {"
                    f" var ka = a.path, kb = b.path; return ka < kb ? -1 : (ka > kb ? 1 : 0); }});{stamp} return xs; }}"
                )
            else:
                eval_js = opt_eval if types.is_opt(out.typ) else single_eval
            entry["outputBinding"] = {"glob": gexpr, "outputEval": eval_js}
        case abt.ReadCapture(source):
            if isinstance(source, abt.StdoutCapture):
                stdout_name = gexpr = stdout_glob
            elif isinstance(source, abt.StderrCapture):
                stderr_name = gexpr = stderr_glob
            else:
                gexpr = f"$({_tmpl_js(source, port_types)})"
            miss = "return null;" if tol else "throw new Error('CaptureFailed: missing read file');"
            if out.typ == types.STRING:
                body = "return self[0].contents;"
            else:
                decoded = _cwl_read_wire_js("_parsed", out.typ)
                body = (
                    "var _parsed; try { _parsed = JSON.parse(self[0].contents.trim()); } "
                    "catch (_e) { throw new Error('CaptureFailed: invalid JSON'); } "
                    f"return {decoded};"
                )
            text_js = (
                f"${{ if (self.length !== 1) {miss}"
                " if (self[0].size > 65536) throw new Error('CaptureFailed: read > 64KiB');"
                f" {body} }}"
            )
            entry["outputBinding"] = {"glob": gexpr, "loadContents": True, "outputEval": text_js}
        case None:
            raise AssertionError(f"Task output {out.name!r} missing capture")
        case _:
            assert_never(out.capture)
    return entry, stdout_name, stderr_name


def _cwl_word_args(
    words: Sequence[abt.Word],
    port_types: Mapping[str, types.Type],
    staged_as: Mapping[str, str],
) -> list[Any]:
    out: list[Any] = []
    for w in words:
        if isinstance(w, abt.LitWord):
            out.append({"valueFrom": f"$({json.dumps(w.text)})"} if ("$(" in w.text or "${" in w.text) else w.text)
        else:
            out.append({"valueFrom": f"$({_word_to_js_array(w, port_types, staged_as=staged_as)})"})
    return out


def _cwl_data_obj_js(expr: str, typ: types.Type, depth: int = 0) -> str:
    """Convert a CWL wire value at `expr` into a JSON-ready JS object (exact inverse of `_cwl_read_wire_js`)."""
    v = f"_sv{depth}"
    match typ:
        case types.BoolT() | types.IntT() | types.FloatT() | types.StringT() | types.AnyT():
            return expr
        case types.RecordT(()):
            return "null"
        case types.ListT(elem):
            it = f"_si{depth}"
            sub = _cwl_data_obj_js(it, elem, depth + 1)
            return expr if sub == it else f"({expr}).map(function({it}){{return {sub};}})"
        case types.MapT(val_t):
            k = f"_sk{depth}"
            o = f"_so{depth}"
            sub = _cwl_data_obj_js(f"{v}[{k}]", val_t, depth + 1)
            if sub == f"{v}[{k}]":
                return f"JSON.parse({expr})"
            return (
                f"(function({v}){{var {o}={{}};Object.keys({v}).forEach(function({k}){{{o}[{k}]={sub};}});"
                f"return {o};}})(JSON.parse({expr}))"
            )
        case types.RecordT(items):
            pairs = [(fn, _cwl_data_obj_js(f"{v}[{json.dumps(fn)}]", ft, depth + 1)) for fn, ft in items]
            if all(sub == f"{v}[{json.dumps(fn)}]" for fn, sub in pairs):
                return expr
            body = ",".join(f"{json.dumps(fn)}:{sub}" for fn, sub in pairs)
            return f"(function({v}){{return {{{body}}};}})({expr})"
        case types.SumT() as st if types.is_opt(st):
            inner = _cwl_data_obj_js(v, st.arms["Some"], depth + 1)
            return expr if inner == v else f"(function({v}){{return {v}===null?null:{inner};}})({expr})"
        case types.SumT() as st if types.is_enum(st):
            return expr
        case types.SumT(items):
            branches = "".join(
                f"if({wire_test_js(v, at, depth + 1)})return {{{json.dumps(lbl)}:{_cwl_data_obj_js(v, at, depth + 1)}}};"
                for lbl, at in items
            )
            return f"(function({v}){{{branches}throw new Error('StageData: unknown Sum arm');}})({expr})"
        case _:
            return expr


_CWLTOOL_NS = "http://commonwl.org/cwltool#"


def _render_portable_tool_doc(
    task: abt.ExecTask | abt.ScriptTask, tolerate_codes: frozenset[int] | None, *, emit_done: bool = False
) -> dict[str, Any]:
    port_types = {p.name: p.typ for p in task.inputs}
    secret_ports = alloc_secret_ports(task.secrets, port_types)
    reqs, hints, ns = _needs_reqs(task.needs)
    staged_as: dict[str, str] = {
        st.port: _tmpl_js(st.as_name, port_types)
        for st in task.stage
        if isinstance(st, abt.StageInput)
    }
    env_defs = [{"envName": k, "envValue": _tmpl_str_or_js(v, port_types, staged_as)} for k, v in task.env]
    for sec, port_id in secret_ports.items():
        env_defs.append({"envName": sec, "envValue": f"$(inputs.{port_id})"})
    if env_defs:
        reqs.append({"class": "EnvVarRequirement", "envDef": env_defs})
    if secret_ports:
        ns["cwltool"] = _CWLTOOL_NS
        hints.append({"class": "cwltool:Secrets", "secrets": list(secret_ports.values())})
    container = task.cmd.container if isinstance(task, abt.ExecTask) else task.container
    if container is not None:
        reqs.append({"class": "DockerRequirement", "dockerPull": container})

    listing: list[dict[str, Any]] = []
    if isinstance(task, abt.ScriptTask):
        script_entry = f"$({json.dumps(task.body)})" if ("$(" in task.body or "${" in task.body) else task.body
        listing.append({"entryname": ".sophios_script.sh", "entry": script_entry})
        base_cmd = list(task.interp)
        cwl_args: list[Any] = [".sophios_script.sh", *_cwl_word_args(task.args, port_types, staged_as)]
    else:
        match task.cmd:
            case abt.Command(prog, args):
                base_cmd = [prog.text] if isinstance(prog, abt.LitWord) else []
                arg_words = args if isinstance(prog, abt.LitWord) else (prog, *args)
            case abt.Entrypoint(_, args):
                base_cmd = []
                arg_words = args
            case _:
                assert_never(task.cmd)
        cwl_args = _cwl_word_args(arg_words, port_types, staged_as)
    stdin_s = f"$({_port_js(task.stdin, port_types)})" if task.stdin is not None else None
    stdout_s = _tmpl_str_or_js(task.stdout, port_types) if task.stdout else None
    stderr_s = _tmpl_str_or_js(task.stderr, port_types) if task.stderr else None

    for st in task.stage:
        match st:
            case abt.StageInput(port, as_name, writable):
                stage_entry: dict[str, Any] = {
                    "entry": f"$(inputs[{json.dumps(port)}])",
                    "entryname": _tmpl_str_or_js(as_name, port_types),
                }
                if writable:
                    stage_entry["writable"] = True
                listing.append(stage_entry)
            case abt.StageText(name_t, content_t):
                listing.append({
                    "entryname": _tmpl_str_or_js(name_t, port_types),
                    "entry": _tmpl_str_or_js(content_t, port_types),
                })
            case abt.StageData(port, as_name):
                pt = port_types[port]
                ref_js = f"inputs[{json.dumps(port)}]"
                data_entry = f"$({ref_js})" if pt == types.STRING else f"$(JSON.stringify({_cwl_data_obj_js(ref_js, pt)}))"
                listing.append({
                    "entryname": _tmpl_str_or_js(as_name, port_types),
                    "entry": data_entry,
                })
            case _:
                assert_never(st)
    if listing:
        reqs.append({"class": "InitialWorkDirRequirement", "listing": listing})

    cwl_inputs: dict[str, Any] = {}
    for p in task.inputs:
        idef: dict[str, Any] = {"type": to_cwl_type(p.typ, f"in_{p.name}")}
        if (in_file_t := _unwrap_file_type(p.typ)) is not None and in_file_t.companions:
            idef["secondaryFiles"] = sorted(in_file_t.companions)
        cwl_inputs[p.name] = idef
    for port_id in secret_ports.values():
        cwl_inputs[port_id] = {"type": "string"}

    tol = tolerate_codes is not None
    cwl_outputs: dict[str, Any] = {}
    for out in task.outputs:
        oentry, so, se = _capture_output(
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
    if _contains_cwl_expr(doc) or _contains_cwl_expr(reqs):
        reqs = [{"class": "InlineJavascriptRequirement"}, *reqs]
    if reqs:
        doc["requirements"] = reqs
    return doc


# ----------------------------------------------------------------------
# Layer 2: Flat CWL v1.2 Workflow Compiler + Static Scatter Recognizer
# ----------------------------------------------------------------------


def _peel_field_chain(expr: abt.Expr) -> tuple[str, tuple[str, ...]] | None:
    """Peel `Widen/Box/FieldExpr*` down to `(var_name, field_chain)`, or None."""
    fields: list[str] = []
    cur = expr
    while True:
        match cur:
            case abt.WidenExpr(inner, _) | abt.BoxExpr(inner):
                cur = inner
            case abt.FieldExpr(inner, fld):
                fields.append(fld)
                cur = inner
            case abt.Var(name):
                fields.reverse()
                return name, tuple(fields)
            case _:
                return None


def _peel_column_proj(expr: abt.Expr) -> tuple[abt.Expr, str, int] | None:
    """Match `Map(b0, Map(b1, ..., FieldExpr(Var(bk), fld), Var(b0)), over)` -> `(over, fld, depth)`."""
    if not isinstance(expr, abt.MapExpr):
        return None
    root_over = expr.over
    binders = [expr.binder]
    cur = expr.body
    while isinstance(cur, abt.MapExpr):
        if not isinstance(cur.over, abt.Var) or cur.over.name != binders[-1]:
            return None
        binders.append(cur.binder)
        cur = cur.body
    if isinstance(cur, abt.FieldExpr) and isinstance(cur.target, abt.Var) and cur.target.name == binders[-1]:
        return root_over, cur.field, len(binders)
    return None


class _CwlBundle:
    """Shared file table and unique-id generator across a compiled CWL workflow bundle."""

    def __init__(self, files: dict[str, str], relocated: Mapping[tuple[str, str], str] | None = None) -> None:
        self.files = files
        self.relocated = relocated or {}
        self._counter = 0

    def fresh(self, prefix: str) -> str:
        self._counter += 1
        return f"_{prefix}_{self._counter}"

    def write_tool(self, base: str, content: str, tag: str = "t") -> str:
        rel = f"_tools/{sanitize_ident(base)}.cwl"
        if rel in self.files and self.files[rel] != content:
            rel = f"_tools/{sanitize_ident(base)}_{self.fresh(tag)}.cwl"
        self.files[rel] = content
        return rel

    def emit_task(
        self,
        task: abt.Task,
        tolerate_codes: frozenset[int] | None = None,
        *,
        emit_done: bool = False,
        step_label: str = "",
    ) -> str:
        match task:
            case abt.OpaqueTask(name, _, payload):
                assert isinstance(payload, Mapping) and "text" in payload
                raw = self.relocated.get(relocation_key(payload), str(payload["text"]))
                return self.write_tool(name, raw, "o")
            case abt.ExecTask() | abt.ScriptTask() | abt.CodeTask():
                portable = lower_code_task(task) if isinstance(task, abt.CodeTask) else task
                doc = _render_portable_tool_doc(portable, tolerate_codes, emit_done=emit_done)
                if tolerate_codes and step_label:
                    doc["label"] = step_label
                suffix = f"_tol_{tolerate_codes_tag(tolerate_codes)}" if tolerate_codes else ""
                if emit_done and not portable.outputs:
                    suffix = f"{suffix}_done"
                return self.write_tool(f"{portable.name}{suffix}", dump_cwl(doc))
            case _:
                assert_never(task)

    def emit_expr_tool(
        self, name: str, in_cwl_types: Mapping[str, Any], out_cwl_type: Any, js_body: str
    ) -> str:
        doc: dict[str, Any] = {
            "cwlVersion": "v1.2",
            "class": "ExpressionTool",
            "requirements": [{"class": "InlineJavascriptRequirement"}],
            "inputs": {k: {"type": t} for k, t in in_cwl_types.items()},
            "outputs": {"result": {"type": out_cwl_type}},
            "expression": f"${{ {js_body} }}",
        }
        return self.write_tool(name, dump_cwl(doc))

    def emit_workflow(
        self,
        wf: abt.Workflow,
        *,
        is_root: bool = True,
        narrow_inputs: Mapping[str, types.Type] | None = None,
        emit_done: bool = False,
        label_prefix: str = "",
        fixed_label: str | None = None,
    ) -> str:
        return _WorkflowEmit(
            self,
            wf,
            is_root=is_root,
            narrow_inputs=narrow_inputs,
            emit_done=emit_done,
            label_prefix=label_prefix,
            fixed_label=fixed_label,
        ).emit()


class _WorkflowEmit:
    """Flat single-workflow CWL v1.2 compiler (zero nested expression-lowering closures)."""

    def __init__(
        self,
        bundle: _CwlBundle,
        wf: abt.Workflow,
        *,
        is_root: bool = True,
        narrow_inputs: Mapping[str, types.Type] | None = None,
        emit_done: bool = False,
        label_prefix: str = "",
        fixed_label: str | None = None,
    ) -> None:
        self.bundle = bundle
        self.wf = wf
        self.is_root = is_root
        self.narrow = narrow_inputs or {}
        self.emit_done = emit_done
        self.label_prefix = label_prefix
        self.fixed_label = fixed_label
        self._cur_step_label = fixed_label or ""
        self.after_targets = _collect_after_targets(wf)
        self.bound = {b.var: b.expr for b in wf.bindings}
        self.readers = Counter(
            name for expr in (*self.bound.values(), *(oe for _, oe in wf.outputs)) for name in abt.free_vars_expr(expr)
        )
        self.cwl_inputs: dict[str, Any] = {}
        self.secret_ports = alloc_secret_ports(workflow_secrets(wf), {p.name for p in wf.inputs})
        self.steps: dict[str, dict[str, Any]] = {}
        self.env_types: dict[str, types.Type] = {}
        self.env_refs: dict[str, _BindingRef] = {}
        self.reqs: set[str] = {
            "InlineJavascriptRequirement",
            "StepInputExpressionRequirement",
            "MultipleInputFeatureRequirement",
        }

    def _wire_secrets(self, step_in: dict[str, Any], target: abt.Task | abt.Workflow) -> None:
        if isinstance(target, abt.Workflow):
            callee_secrets = workflow_secrets(target)
        elif isinstance(target, (abt.ExecTask, abt.ScriptTask, abt.CodeTask)):
            callee_secrets = target.secrets
        else:
            callee_secrets = frozenset()
        if not callee_secrets:
            return
        callee_ports = alloc_secret_ports(callee_secrets, {p.name for p in target.inputs})
        for sec, port_id in callee_ports.items():
            step_in[port_id] = self.secret_ports[sec]

    def _add_step(
        self,
        hint: str,
        run_path: str,
        in_map: Mapping[str, Any],
        outs: list[str],
        after_deps: tuple[str, ...],
        when_js: str | None = None,
        when_in: Mapping[str, tuple[str, types.Type]] | None = None,
        scatter: str | list[str] | None = None,
        scatter_method: str | None = None,
    ) -> str:
        sid = sanitize_ident(hint)
        if sid in self.steps:
            sid = f"{sid}_{self.bundle.fresh('s')}"
        step_in = dict(in_map)
        if when_in:
            for k, (src, _) in when_in.items():
                step_in.setdefault(k, src)
        after_guards: list[str] = []
        for idx, dep in enumerate(after_deps):
            if dep in self.env_refs:
                dref = self.env_refs[dep]
                dsrc = dref.source if dref.source is not None else next(iter((dref.step_ports or {}).values()), None)
                if dsrc is not None:
                    akey = f"_after_{idx}"
                    step_in[akey] = dsrc
                    after_guards.append(f"(inputs[{json.dumps(akey)}] === null || true)")
        if after_guards:
            ag_js = " && ".join(after_guards)
            when_js = f"({when_js}) && ({ag_js})" if when_js is not None else ag_js
        sdoc: dict[str, Any] = {"run": run_path, "in": step_in, "out": outs}
        if scatter is not None:
            sdoc["scatter"] = scatter
        if scatter_method is not None:
            sdoc["scatterMethod"] = scatter_method
        if when_js is not None:
            sdoc["when"] = f"$({when_js})"
        self.steps[sid] = sdoc
        return sid

    def _emit_js_step(
        self,
        tool_name: str,
        step_hint: str,
        in_types: Mapping[str, types.Type],
        in_sources: Mapping[str, Any],
        out_type: types.Type,
        js_body: str,
        after_deps: tuple[str, ...] = (),
    ) -> _BindingRef:
        tpath = self.bundle.emit_expr_tool(
            tool_name,
            {k: to_cwl_type(t, f"in_{k}") for k, t in in_types.items()},
            to_cwl_type(out_type, f"out_{tool_name}"),
            js_body,
        )
        sid = self._add_step(step_hint, tpath, in_sources, ["result"], after_deps)
        return _BindingRef(out_type, source=f"{sid}/result")

    def _emit_const(
        self, tool_name: str, step_hint: str, out_type: types.Type, js_val: str, after_deps: tuple[str, ...] = ()
    ) -> _BindingRef:
        return self._emit_js_step(tool_name, step_hint, {}, {}, out_type, f"return {{result: {js_val}}};", after_deps)

    def _emit_cast_step(
        self,
        tool_name: str,
        step_hint: str,
        in_cwl_t: Any,
        out_cwl_t: Any,
        source: str,
        js_body: str = "return {result: inputs.v};",
    ) -> str:
        tpath = self.bundle.emit_expr_tool(tool_name, {"v": in_cwl_t}, out_cwl_t, js_body)
        sid = self._add_step(step_hint, tpath, {"v": source}, ["result"], ())
        return f"{sid}/result"

    def _wrap_pass(self, hint: str, ref: _BindingRef, after_deps: tuple[str, ...]) -> _BindingRef:
        src = self._materialize(ref, f"{hint}_pass_m")
        return self._emit_js_step(
            f"pass_{hint}", hint, {"v": ref.typ}, {"v": src}, ref.typ, "return {result: inputs.v};", after_deps
        )

    def _materialize(self, ref: _BindingRef, hint: str) -> str:
        """Pack a lazy port-split Record (or List* of Records) into one CWL source."""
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
            uref = self._emit_const(f"unit_{hint}", hint, types.UNIT, "null")
            assert uref.source is not None
            return uref.source
        in_t: dict[str, types.Type] = {}
        for field, ft in rec_t.items:
            for _ in range(depth):
                ft = types.ListT(ft)
            in_t[field] = ft
        fjs = ", ".join(f"{json.dumps(k)}: inputs[{json.dumps(k)}]" for k in in_t)
        if depth == 0:
            body = f"return {{result: {{{fjs}}}}};"
        else:
            zip_js = (
                "function zip(c, d) { if (d === 0) return c; var ks = Object.keys(c), out = [];"
                " for (var i = 0; i < c[ks[0]].length; i++) { var row = {};"
                " for (var j = 0; j < ks.length; j++) row[ks[j]] = c[ks[j]][i]; out.push(zip(row, d - 1)); }"
                " return out; }"
            )
            body = f"{zip_js} return {{result: zip({{{fjs}}}, {depth})}};"
        pref = self._emit_js_step(f"pack_{hint}", hint, in_t, dict(ref.step_ports), ref.typ, body)
        assert pref.source is not None
        return pref.source

    def _emit_pick(self, hint: str, sources: list[str], res_t: types.Type) -> _BindingRef:
        if res_t == types.UNIT:
            in_t: types.Type = types.ListT(types.ANY)
            js = "return {result: null};"
            mode = "all_non_null"
        elif types.is_opt(res_t):
            in_t = types.ListT(res_t.arms["Some"])
            js = "return {result: inputs.v.length > 0 ? inputs.v[0] : null};"
            mode = "all_non_null"
        else:
            in_t = res_t
            js = "return {result: inputs.v};"
            mode = "first_non_null"
        in_src = {"v": {"source": sources, "pickValue": mode}}
        return self._emit_js_step(f"pick_{hint}", self.bundle.fresh(f"{hint}_pick"), {"v": in_t}, in_src, res_t, js)

    def _lower_when_vars(
        self,
        pred: abt.Pred,
        step_hint: str,
        prefix: str,
        fv_names: dict[str, str],
        when_in: dict[str, tuple[str, types.Type]],
    ) -> str:
        js_vars: dict[str, str] = {}
        for fv in sorted(abt.free_vars_pred(pred)):
            if fv not in fv_names:
                pname = self.bundle.fresh(prefix)
                fv_names[fv] = pname
                when_in[pname] = (self._materialize(self.env_refs[fv],
                                  f"{step_hint}_{prefix}_{fv}"), self.env_types[fv])
            js_vars[fv] = f"inputs[{json.dumps(fv_names[fv])}]"
        return _render_pred_js(pred, self.env_types, js_vars)

    def _emit_subwf_step(
        self,
        tag: str,
        body: abt.Expr,
        step_hint: str,
        after_deps: tuple[str, ...],
        *,
        when_js: str | None = None,
        when_in: Mapping[str, tuple[str, types.Type]] | None = None,
        scatter: str | None = None,
        extra_bind: tuple[str, str, types.Type, types.Type] | None = None,
        always_bind: bool = False,
    ) -> _BindingRef:
        self.reqs.add("SubworkflowFeatureRequirement")
        used_vars = abt.free_vars_expr(body)
        bound_name = extra_bind[0] if extra_bind is not None else None
        fvs = sorted((used_vars - ({bound_name} if bound_name else set())) & set(self.env_types))
        sub_inputs: list[abt.PortDecl] = []
        sub_narrow: dict[str, types.Type] = {}
        step_in: dict[str, Any] = {}
        if extra_bind is not None and (always_bind or extra_bind[0] in used_vars):
            binder, ssrc, scrut_t, arm_t = extra_bind
            sub_inputs.append(abt.PortDecl(binder, arm_t))
            if arm_t != scrut_t:
                sub_narrow[binder] = scrut_t
            step_in[binder] = ssrc
        for fv in fvs:
            sub_inputs.append(abt.PortDecl(fv, self.env_types[fv]))
            step_in[fv] = self._materialize(self.env_refs[fv], f"{step_hint}_cap_{fv}")
        sub_wf = abt.Workflow(
            f"{step_hint}_{tag}_{self.bundle.fresh(tag[0])}",
            tuple(sub_inputs),
            (abt.Binding("_res", body, abt.StepMeta(step_hint)),),
            (("result", abt.Var("_res")),),
        )
        sub_checked = statics.check_workflow(sub_wf)
        assert sub_checked.ok
        sub_path = self.bundle.emit_workflow(
            sub_wf,
            is_root=False,
            narrow_inputs=sub_narrow,
            label_prefix=self.label_prefix,
            fixed_label=self._cur_step_label,
        )
        self._wire_secrets(step_in, sub_wf)
        sid = self._add_step(step_hint, sub_path, step_in, ["result"], after_deps, when_js, when_in, scatter=scatter)
        res_t = sub_checked.output_types["result"]
        return _BindingRef(types.ListT(res_t) if scatter is not None else res_t, source=f"{sid}/result")

    def _lower_call_args(
        self,
        args: tuple[tuple[str, abt.Expr], ...],
        decl_by_name: Mapping[str, abt.PortDecl],
        opaque_in: Mapping[str, Any],
        step_hint: str,
    ) -> dict[str, Any]:
        step_in: dict[str, Any] = {}
        for aname, aexpr in args:
            folded, folded_spec = _fold_call_arg(aexpr, decl_by_name.get(aname))
            if folded:
                if folded_spec is not None:
                    step_in[aname] = folded_spec
                continue
            aref = self._lower_expr(aexpr, f"{step_hint}_{aname}")
            mat = self._materialize(aref, f"{step_hint}_{aname}_m")
            raw_t = opaque_in.get(aname)
            cast_js: str | None = None
            if raw_t is not None and types.is_opt(aref.typ) and _is_non_null_raw_cwl(raw_t):
                cast_js = "if (inputs.v === null) throw new Error('TYPE_MISMATCH'); return {result: inputs.v};"
            elif raw_t is not None and _has_narrow_numeric(raw_t):
                cast_js = "return {result: inputs.v};"
            if cast_js is not None:
                step_in[aname] = self._emit_cast_step(
                    f"cast_in_{step_hint}_{aname}", f"{step_hint}_{aname}_c", to_cwl_type(
                        aref.typ, f"ci_{aname}"), raw_t, mat, cast_js
                )
            else:
                step_in[aname] = mat
        return step_in

    def _lower_call(
        self,
        target: abt.Task | abt.Workflow,
        args: tuple[tuple[str, abt.Expr], ...],
        step_hint: str,
        after_deps: tuple[str, ...],
        need_done: bool,
    ) -> _BindingRef:
        opaque_in: dict[str, Any] = {}
        opaque_out: dict[str, Any] = {}
        if isinstance(target, abt.Workflow):
            self.reqs.add("SubworkflowFeatureRequirement")
            out_types = statics.check_workflow(target).output_types
            add_done = need_done and not out_types
            tpath = self.bundle.emit_workflow(
                target, is_root=False, emit_done=add_done, label_prefix=self._cur_step_label
            )
        else:
            if isinstance(target, abt.OpaqueTask):
                if isinstance(target.payload, Mapping) and target.payload.get("is_workflow"):
                    self.reqs.add("SubworkflowFeatureRequirement")
                opaque_in, opaque_out = _opaque_port_types(target.payload)
            out_types = {o.name: o.typ for o in target.outputs}
            add_done = need_done and not out_types and not isinstance(target, abt.OpaqueTask)
            tpath = self.bundle.emit_task(target, emit_done=add_done)

        decls = {p.name: p for p in target.inputs}
        step_in = self._lower_call_args(args, decls, opaque_in, step_hint)
        self._wire_secrets(step_in, target)
        out_names = [*out_types, "_done"] if add_done else list(out_types)
        sid = self._add_step(step_hint, tpath, step_in, out_names, after_deps)
        step_ports: dict[str, str] = {}
        for on, ot in out_types.items():
            raw_src = f"{sid}/{on}"
            if on in opaque_out and _has_narrow_numeric(opaque_out[on]):
                step_ports[on] = self._emit_cast_step(
                    f"cast_out_{step_hint}_{on}", f"{step_hint}_{on}_c", opaque_out[on], to_cwl_type(
                        ot, f"co_{on}"), raw_src
                )
            else:
                step_ports[on] = raw_src
        return _BindingRef(types.RecordT(out_types), source=f"{sid}/_done" if add_done else None, step_ports=step_ports)

    def _try_direct_scatter(
        self, expr: abt.MapExpr, step_hint: str, after_deps: tuple[str, ...], *, flatten: bool = False
    ) -> _BindingRef | None:
        """Statically recognize 1- or 2-level `MapExpr` directly over a `CallExpr` for native CWL `scatter:`."""
        loops: list[tuple[str, abt.Expr]] = [(expr.binder, expr.over)]
        body = expr.body
        if isinstance(body, abt.MapExpr) and expr.binder not in abt.free_vars_expr(body.over):
            loops.append((body.binder, body.over))
            body = body.body
        if not isinstance(body, abt.CallExpr) or (flatten and len(loops) != 2):
            return None
        target = body.target
        if isinstance(target, abt.Workflow):
            return None
        if isinstance(target, abt.OpaqueTask):
            opaque_in, opaque_out = _opaque_port_types(target.payload)
            needs_cast = any(_has_narrow_numeric(t) for t in (*opaque_in.values(), *opaque_out.values())) or any(
                types.is_opt(p.typ) and _is_non_null_raw_cwl(opaque_in.get(p.name)) for p in target.inputs
            )
            if needs_cast or (isinstance(target.payload, Mapping) and target.payload.get("is_workflow")):
                return None

        binder_idx = {b: i for i, (b, _) in enumerate(loops)}
        binder_set = set(binder_idx)
        arg_plans: list[tuple[str, str, Any]] = []
        loop_ports: dict[int, list[str]] = {i: [] for i in range(len(loops))}
        loop_fields: dict[int, list[tuple[str, ...]]] = {i: [] for i in range(len(loops))}
        for aname, aexpr in body.args:
            if not (abt.free_vars_expr(aexpr) & binder_set):
                arg_plans.append((aname, "const", aexpr))
                continue
            peeled = _peel_field_chain(aexpr)
            if peeled is None or peeled[0] not in binder_idx:
                return None
            l_idx = binder_idx[peeled[0]]
            fields = peeled[1]
            over_l = loops[l_idx][1]
            if isinstance(over_l, abt.ZipExpr) and (
                not fields or fields[0] not in {f"_{j}" for j in range(len(over_l.lists))}
            ):
                return None
            loop_ports[l_idx].append(aname)
            loop_fields[l_idx].append(fields)
            arg_plans.append((aname, "loop", (l_idx, fields)))

        if any(not ps for ps in loop_ports.values()) or (len(loops) == 2 and any(len(ps) != 1 for ps in loop_ports.values())):
            return None

        loop_srcs: list[tuple[str | None, dict[str, str] | None]] = []
        for i, (_, over_e) in enumerate(loops):
            if isinstance(over_e, abt.ZipExpr):
                cols = {
                    f"_{j}": self._materialize(self._lower_expr(it, f"{step_hint}_z{i}_{j}"), f"{step_hint}_z{i}_{j}_m")
                    for j, it in enumerate(over_e.lists)
                }
                loop_srcs.append((None, cols))
            else:
                oref = self._lower_expr(over_e, f"{step_hint}_over{i}")
                if oref.source is None and oref.step_ports is not None and all(
                    bool(fs) and fs[0] in oref.step_ports for fs in loop_fields[i]
                ):
                    loop_srcs.append((None, dict(oref.step_ports)))
                else:
                    loop_srcs.append((self._materialize(oref, f"{step_hint}_over{i}_m"), None))

        decl_by_name = {p.name: p for p in target.inputs}
        step_in: dict[str, Any] = {}
        scatter_ports: list[str] = []
        for aname, kind, data in arg_plans:
            if kind == "const":
                folded, fspec = _fold_call_arg(data, decl_by_name.get(aname))
                if folded:
                    if fspec is not None:
                        step_in[aname] = fspec
                else:
                    step_in[aname] = self._materialize(self._lower_expr(
                        data, f"{step_hint}_{aname}"), f"{step_hint}_{aname}_m")
            else:
                l_idx, fields = data
                raw_src, cols = loop_srcs[l_idx]
                if cols is not None:
                    src = cols[fields[0]]
                    rest = fields[1:]
                else:
                    assert raw_src is not None
                    src = raw_src
                    rest = fields
                if rest:
                    read = "".join(f"[{json.dumps(f)}]" for f in rest)
                    step_in[aname] = {"source": src, "valueFrom": f"$(self{read})"}
                else:
                    step_in[aname] = src
                scatter_ports.append(aname)

        if len(loops) == 2:
            ordered_ports = [loop_ports[0][0], loop_ports[1][0]]
            method: str | None = "flat_crossproduct" if flatten else "nested_crossproduct"
        else:
            ordered_ports = sorted(scatter_ports)
            method = "dotproduct" if len(ordered_ports) > 1 else None

        self.reqs.add("ScatterFeatureRequirement")
        tpath = self.bundle.emit_task(target)
        self._wire_secrets(step_in, target)
        out_types = {o.name: o.typ for o in target.outputs}
        sid = self._add_step(
            step_hint,
            tpath,
            step_in,
            list(out_types),
            after_deps,
            scatter=ordered_ports[0] if len(ordered_ports) == 1 else ordered_ports,
            scatter_method=method,
        )
        res_t: types.Type = types.RecordT(out_types)
        for _ in range(1 if flatten else len(loops)):
            res_t = types.ListT(res_t)
        return _BindingRef(res_t, step_ports={on: f"{sid}/{on}" for on in out_types})

    def _lower_map(self, expr: abt.MapExpr, step_hint: str, after_deps: tuple[str, ...]) -> _BindingRef:
        pre_over: _BindingRef | None = None
        proj = None if after_deps else _peel_column_proj(expr)
        if proj is not None:
            root_over, fld, depth = proj
            if isinstance(root_over, abt.Var):
                oref: _BindingRef | None = self.env_refs[root_over.name]
            elif depth == 1:
                oref = self._lower_expr(root_over, f"{step_hint}_proj")
            else:
                oref = None
            if oref is not None and oref.step_ports is not None and fld in oref.step_ports:
                cur_t = oref.typ
                for _ in range(depth):
                    assert isinstance(cur_t, types.ListT)
                    cur_t = cur_t.elem
                assert isinstance(cur_t, types.RecordT)
                out_t: types.Type = cur_t.fields[fld]
                for _ in range(depth):
                    out_t = types.ListT(out_t)
                return _BindingRef(out_t, source=oref.step_ports[fld])
            if depth == 1:
                pre_over = oref
        elif (direct := self._try_direct_scatter(expr, step_hint, after_deps)) is not None:
            return direct

        self.reqs.add("ScatterFeatureRequirement")
        over_ref = pre_over if pre_over is not None else self._lower_expr(expr.over, f"{step_hint}_over")
        assert isinstance(over_ref.typ, types.ListT)
        osrc = self._materialize(over_ref, f"{step_hint}_over_m")
        return self._emit_subwf_step(
            "map", expr.body, step_hint, after_deps,
            scatter=expr.binder, extra_bind=(expr.binder, osrc, over_ref.typ.elem, over_ref.typ.elem), always_bind=True,
        )

    def _lower_expr(
        self, expr: abt.Expr, step_hint: str, after_deps: tuple[str, ...] = (), need_done: bool = False
    ) -> _BindingRef:
        match expr:
            case abt.Var(name):
                ref = self.env_refs[name]
                return self._wrap_pass(step_hint, ref, after_deps) if after_deps else ref
            case abt.WidenExpr(inner, to_type):
                ref = self._lower_expr(inner, step_hint, after_deps, need_done)
                return _BindingRef(to_type, source=ref.source, step_ports=ref.step_ports)
            case abt.BoxExpr(inner):
                ref = self._lower_expr(inner, step_hint, after_deps, need_done)
                src = self._materialize(ref, f"{step_hint}_box") if ref.source is None else ref.source
                return _BindingRef(types.ANY, source=src)
            case abt.UnboxExpr(inner, to_type):
                iref = self._lower_expr(inner, f"{step_hint}_in")
                src = self._materialize(iref, f"{step_hint}_mat")
                chk = wire_test_js("inputs.v", to_type)
                js = f"if (!({chk})) throw new Error('TYPE_MISMATCH'); return {{result: inputs.v}};"
                return self._emit_js_step(f"unbox_{step_hint}", step_hint, {"v": types.ANY}, {"v": src}, to_type, js, after_deps)
            case abt.Lit(val, of):
                lt = of if of is not None else abt.runtime_val_type(val)
                if _any_val(val, lambda v: isinstance(v, (abt.FileVal, abt.DirVal))):
                    lit_in = self.bundle.fresh("_lit")
                    while lit_in in self.cwl_inputs:
                        lit_in = self.bundle.fresh("_lit")
                    self.cwl_inputs[lit_in] = {
                        "type": to_cwl_type(lt, f"wf_in_{lit_in}"),
                        "default": encode_cwl(val, lt, for_doc=True),
                    }
                    ref = _BindingRef(lt, source=lit_in)
                    return self._wrap_pass(step_hint, ref, after_deps) if after_deps else ref
                return self._emit_const(f"lit_{step_hint}", step_hint, lt, json.dumps(encode_cwl(val, lt)), after_deps)
            case abt.FieldExpr(target, fld):
                tref = self._lower_expr(target, f"{step_hint}_t")
                assert isinstance(tref.typ, types.RecordT)
                ft = tref.typ.fields[fld]
                if tref.step_ports is not None and fld in tref.step_ports and not after_deps:
                    return _BindingRef(ft, source=tref.step_ports[fld])
                src = self._materialize(tref, f"{step_hint}_mat")
                js = f"return {{result: inputs.r[{json.dumps(fld)}]}};"
                return self._emit_js_step(f"field_{step_hint}", step_hint, {"r": tref.typ}, {"r": src}, ft, js, after_deps)
            case abt.InjExpr(lbl, payload, as_type):
                if types.is_opt(as_type) and lbl == "Null":
                    return self._emit_const(f"null_{step_hint}", step_hint, as_type, "null", after_deps)
                if types.is_enum(as_type):
                    return self._emit_const(f"enum_{step_hint}", step_hint, as_type, json.dumps(lbl), after_deps)
                pref = self._lower_expr(payload, step_hint, after_deps)
                if types.is_opt(as_type):
                    return _BindingRef(as_type, source=self._materialize(pref, f"{step_hint}_some"))
                return _BindingRef(as_type, source=pref.source, step_ports=pref.step_ports)
            case abt.RecordExpr(f_exprs):
                if not f_exprs:
                    return self._emit_const(f"unit_{step_hint}", step_hint, types.UNIT, "null", after_deps)
                in_t: dict[str, types.Type] = {}
                in_s: dict[str, Any] = {}
                for fn, fe in f_exprs:
                    fr = self._lower_expr(fe, f"{step_hint}_{fn}")
                    in_t[fn] = fr.typ
                    in_s[fn] = self._materialize(fr, f"{step_hint}_{fn}_m")
                fields_js = ", ".join(f"{json.dumps(fn)}: inputs[{json.dumps(fn)}]" for fn in in_t)
                js = f"return {{result: {{{fields_js}}}}};"
                return self._emit_js_step(f"rec_{step_hint}", step_hint, in_t, in_s, types.RecordT(in_t), js, after_deps)
            case abt.ListExpr(items, elem_t):
                in_t = {}
                in_s = {}
                for idx, it in enumerate(items):
                    ir = self._lower_expr(it, f"{step_hint}_{idx}")
                    in_t[f"i{idx}"] = ir.typ
                    in_s[f"i{idx}"] = self._materialize(ir, f"{step_hint}_{idx}_m")
                arr_js = ", ".join(f"inputs.i{idx}" for idx in range(len(items)))
                js = f"return {{result: [{arr_js}]}};"
                return self._emit_js_step(f"list_{step_hint}", step_hint, in_t, in_s, types.ListT(elem_t), js, after_deps)
            case abt.AfterExpr(deps, body):
                return self._lower_expr(body, step_hint, after_deps + deps, need_done)
            case abt.GuardExpr(pred, body):
                w_in: dict[str, tuple[str, types.Type]] = {}
                pjs = self._lower_when_vars(pred, step_hint, "w", {}, w_in)
                bref = self._emit_subwf_step("cond", body, step_hint, after_deps, when_js=pjs, when_in=w_in)
                return _BindingRef(types.opt_t(bref.typ), source=bref.source)
            case abt.TolerateExpr(codes, abt.CallExpr(target, args)) if not isinstance(target, abt.Workflow):
                tpath = self.bundle.emit_task(target, tolerate_codes=codes, step_label=self._cur_step_label)
                step_in = self._lower_call_args(args, {p.name: p for p in target.inputs}, {}, step_hint)
                self._wire_secrets(step_in, target)
                out_names = [o.name for o in target.outputs]
                sid = self._add_step(step_hint, tpath, step_in, [*out_names, "_exit_code"], after_deps)
                rec_t = types.RecordT({o.name: o.typ for o in target.outputs})
                chk_t: dict[str, types.Type] = {"_exit_code": types.INT}
                chk_s: dict[str, Any] = {"_exit_code": f"{sid}/_exit_code"}
                req_chks: list[str] = []
                for o in target.outputs:
                    o_opt = types.is_opt(o.typ)
                    chk_t[o.name] = o.typ if o_opt else types.opt_t(o.typ)
                    chk_s[o.name] = f"{sid}/{o.name}"
                    if not o_opt:
                        req_chks.append(
                            f"if (inputs[{json.dumps(o.name)}] === null) throw new Error('CaptureFailed: {o.name}');")
                fjs = ", ".join(f"{json.dumps(o.name)}: inputs[{json.dumps(o.name)}]" for o in target.outputs)
                check_js = (
                    f"if (inputs._exit_code !== 0) return {{result: null}}; {' '.join(req_chks)} return {{result: {{{fjs}}}}};"
                )
                return self._emit_js_step(f"tolchk_{step_hint}", f"{step_hint}_tol", chk_t, chk_s, types.opt_t(rec_t), check_js)
            case abt.CallExpr(target, args):
                return self._lower_call(target, args, step_hint, after_deps, need_done)
            case abt.CaseExpr(scrutinee, arms):
                sref = self._lower_expr(scrutinee, f"{step_hint}_scrut", after_deps)
                assert isinstance(sref.typ, types.SumT)
                ssrc = self._materialize(sref, f"{step_hint}_smat")
                scrut_key = self.bundle.fresh("scrut")
                arm_sources: list[str] = []
                arm_t: types.Type | None = None
                for arm in arms:
                    cond = _render_pred_js(
                        abt.PIsTag(abt.PVar(scrut_key), arm.label),
                        {scrut_key: sref.typ},
                        {scrut_key: f"inputs[{json.dumps(scrut_key)}]"},
                    )
                    aref = self._emit_subwf_step(
                        "cond",
                        arm.body,
                        f"{step_hint}_{arm.label}",
                        (),
                        when_js=cond,
                        when_in={scrut_key: (ssrc, sref.typ)},
                        extra_bind=(arm.binder, ssrc, sref.typ, sref.typ.arms[arm.label]),
                    )
                    assert aref.source is not None
                    arm_sources.append(aref.source)
                    arm_t = aref.typ
                assert arm_t is not None
                return self._emit_pick(step_hint, arm_sources, arm_t)
            case abt.ChooseExpr(branches, default):
                branch_sources: list[str] = []
                prev_conds: list[str] = []
                all_w_in: dict[str, tuple[str, types.Type]] = {}
                fv_names: dict[str, str] = {}
                res_t: types.Type | None = None
                for idx, br in enumerate(branches):
                    pjs = self._lower_when_vars(br.pred, step_hint, "c", fv_names, all_w_in)
                    neg_prev = " && ".join(f"!({c})" for c in prev_conds)
                    cond = f"({neg_prev}) && ({pjs})" if neg_prev else pjs
                    bref = self._emit_subwf_step(
                        "cond", br.body, f"{step_hint}_b{idx}", after_deps, when_js=cond, when_in=dict(all_w_in)
                    )
                    assert bref.source is not None
                    branch_sources.append(bref.source)
                    res_t = bref.typ
                    prev_conds.append(pjs)
                def_cond = " && ".join(f"!({c})" for c in prev_conds) if prev_conds else "true"
                dref = self._emit_subwf_step(
                    "cond", default, f"{step_hint}_def", after_deps, when_js=def_cond, when_in=dict(all_w_in)
                )
                assert dref.source is not None
                branch_sources.append(dref.source)
                res_t = res_t or dref.typ
                return self._emit_pick(f"choose_{step_hint}", branch_sources, res_t)
            case abt.MapExpr():
                return self._lower_map(expr, step_hint, after_deps)
            case abt.FlattenExpr(inner):
                if isinstance(inner, abt.MapExpr) and not after_deps:
                    if (flat_direct := self._try_direct_scatter(inner, step_hint, (), flatten=True)) is not None:
                        return flat_direct
                iref = self._lower_expr(inner, f"{step_hint}_fl")
                assert isinstance(iref.typ, types.ListT) and isinstance(iref.typ.elem, types.ListT)
                if (
                    isinstance(inner, abt.Var)
                    and isinstance(self.bound.get(inner.name), abt.MapExpr)
                    and self.readers[inner.name] == 1
                    and not after_deps
                ):
                    srcs = [iref.source] if iref.source is not None else list((iref.step_ports or {}).values())
                    sids = {s.split("/")[0] for s in srcs if "/" in s}
                    if len(sids) == 1 and all("/" in s for s in srcs):
                        step = self.steps.get(next(iter(sids)))
                        if step is not None and step.get("scatterMethod") == "nested_crossproduct" and len(step["scatter"]) == 2:
                            step["scatterMethod"] = "flat_crossproduct"
                            return _BindingRef(iref.typ.elem, source=iref.source, step_ports=iref.step_ports)
                src = self._materialize(iref, f"{step_hint}_fl_m")
                js = "var out=[]; for (var i=0;i<inputs.xs.length;i++) out=out.concat(inputs.xs[i]); return {result: out};"
                return self._emit_js_step(f"flat_{step_hint}", step_hint, {"xs": iref.typ}, {"xs": src}, iref.typ.elem, js, after_deps)
            case abt.ZipExpr(lists) | abt.ProductExpr(lists):
                is_zip = isinstance(expr, abt.ZipExpr)
                tag = "z" if is_zip else "p"
                lrefs = [self._lower_expr(le, f"{step_hint}_{tag}{i}") for i, le in enumerate(lists)]
                in_t = {f"l{i}": r.typ for i, r in enumerate(lrefs)}
                in_s = {f"l{i}": self._materialize(r, f"{step_hint}_{tag}{i}_m") for i, r in enumerate(lrefs)}
                elem_fields = {f"_{i}": r.typ.elem for i, r in enumerate(lrefs) if isinstance(r.typ, types.ListT)}
                out_t = types.ListT(types.RecordT(elem_fields))
                if is_zip:
                    len_chk = " ".join(
                        f"if (inputs.l{i}.length !== n) throw new Error('LENGTH_MISMATCH');" for i in range(1, len(lrefs))
                    )
                    rec_js = ", ".join(f"'_{i}': inputs.l{i}[k]" for i in range(len(lrefs)))
                    js = f"var n=inputs.l0.length; {len_chk} var out=[]; for (var k=0;k<n;k++) out.push({{{rec_js}}}); return {{result: out}};"
                    prefix = "zip"
                else:
                    names = ", ".join(f"inputs.l{i}" for i in range(len(lrefs)))
                    js = (
                        f"var arrs=[{names}]; var acc=[{{}}];"
                        " for (var d=0;d<arrs.length;d++){ var next=[];"
                        " for (var a=0;a<acc.length;a++){ for (var b=0;b<arrs[d].length;b++){"
                        " var o=Object.assign({}, acc[a]); o['_'+d]=arrs[d][b]; next.push(o); }} acc=next; }"
                        " return {result: acc};"
                    )
                    prefix = "prod"
                return self._emit_js_step(f"{prefix}_{step_hint}", step_hint, in_t, in_s, out_t, js, after_deps)
            case abt.GroupByExpr(inner, key):
                iref = self._lower_expr(inner, f"{step_hint}_gb")
                assert isinstance(iref.typ, types.ListT) and isinstance(iref.typ.elem, types.RecordT)
                out_t = types.ListT(types.RecordT({"key": iref.typ.elem.fields[key], "items": iref.typ}))
                src = self._materialize(iref, f"{step_hint}_gb_m")
                js = (
                    "var order=[], groups=Object.create(null); for (var i=0;i<inputs.xs.length;i++){"
                    f" var it=inputs.xs[i], k=it[{json.dumps(key)}], sk=String(k);"
                    " if (!(sk in groups)) { order.push(sk); groups[sk]={key: k, items: []}; }"
                    " groups[sk].items.push(it); }"
                    " return {result: order.map(function(sk){ return groups[sk]; })};"
                )
                return self._emit_js_step(f"gb_{step_hint}", step_hint, {"xs": iref.typ}, {"xs": src}, out_t, js, after_deps)
            case abt.JoinExpr(left, right, lk, rk):
                lref = self._lower_expr(left, f"{step_hint}_jl")
                rref = self._lower_expr(right, f"{step_hint}_jr")
                assert isinstance(lref.typ, types.ListT) and isinstance(lref.typ.elem, types.RecordT)
                assert isinstance(rref.typ, types.ListT) and isinstance(rref.typ.elem, types.RecordT)
                out_rec = types.RecordT(
                    {"key": lref.typ.elem.fields[lk], "left": lref.typ.elem, "right": rref.typ.elem})
                out_t = types.ListT(out_rec)
                lsrc = self._materialize(lref, f"{step_hint}_jl_m")
                rsrc = self._materialize(rref, f"{step_hint}_jr_m")
                js = (
                    "var idx=Object.create(null); for (var j=0;j<inputs.rs.length;j++){"
                    f" var r=inputs.rs[j], sk=String(r[{json.dumps(rk)}]);"
                    " if (!(sk in idx)) idx[sk]=[]; idx[sk].push(r); }"
                    " var out=[]; for (var i=0;i<inputs.ls.length;i++){"
                    f" var l=inputs.ls[i], k=l[{json.dumps(lk)}], hits=idx[String(k)]||[];"
                    " for (var h=0;h<hits.length;h++) out.push({key: k, left: l, right: hits[h]}); }"
                    " return {result: out};"
                )
                in_t = {"ls": lref.typ, "rs": rref.typ}
                in_s = {"ls": lsrc, "rs": rsrc}
                return self._emit_js_step(f"join_{step_hint}", step_hint, in_t, in_s, out_t, js, after_deps)
            case abt.TolerateExpr() | abt.LoopExpr():
                raise AssertionError(f"Unsupported expr reached lowering: {expr}")
            case _:
                assert_never(expr)

    def emit(self) -> str:
        checked = statics.check_workflow(self.wf)
        assert checked.ok
        self.env_types = {p.name: p.typ for p in self.wf.inputs}
        self.env_refs = {}
        for p in self.wf.inputs:
            wire_t = self.narrow.get(p.name, p.typ)
            idef: dict[str, Any] = {"type": to_cwl_type(wire_t, f"wf_in_{p.name}")}
            if p.default is not None:
                idef["default"] = encode_cwl(p.default, p.typ, for_doc=True)
            self.cwl_inputs[p.name] = idef
            if p.name in self.narrow:
                self.env_refs[p.name] = self._emit_js_step(
                    f"narrow_{p.name}", f"narrow_{p.name}", {"v": wire_t}, {
                        "v": p.name}, p.typ, "return {result: inputs.v};"
                )
            else:
                self.env_refs[p.name] = _BindingRef(p.typ, source=p.name)
        for port_id in self.secret_ports.values():
            self.cwl_inputs[port_id] = {"type": "string"}

        for b in self.wf.bindings:
            prev_label = self._cur_step_label
            if self.fixed_label is not None:
                self._cur_step_label = self.fixed_label
            else:
                self._cur_step_label = (
                    f"{self.label_prefix}~{b.meta.step_id}" if self.label_prefix else b.meta.step_id
                )
            need_done = self.emit_done or b.var in self.after_targets
            bref = self._lower_expr(b.expr, sanitize_ident(b.meta.step_id), need_done=need_done)
            self._cur_step_label = prev_label
            self.env_types[b.var] = bref.typ
            self.env_refs[b.var] = bref

        cwl_outputs: dict[str, Any] = {}
        for oname, oexpr in self.wf.outputs:
            oref = self._lower_expr(oexpr, f"out_{oname}")
            cwl_outputs[oname] = {
                "type": to_cwl_type(oref.typ, f"wf_out_{oname}"),
                "outputSource": self._materialize(oref, f"out_{oname}_m"),
            }
        if self.emit_done and not cwl_outputs:
            all_deps = tuple(b.var for b in self.wf.bindings)
            dref = self._emit_const(f"done_{self.wf.name}", "_done", types.UNIT, "null", all_deps)
            cwl_outputs["_done"] = {"type": "null", "outputSource": dref.source}

        doc: dict[str, Any] = {
            "cwlVersion": "v1.2",
            "class": "Workflow",
            **({"$namespaces": {"cwltool": _CWLTOOL_NS}} if self.secret_ports else {}),
            **(
                {"hints": [{"class": "cwltool:Secrets", "secrets": list(self.secret_ports.values())}]}
                if self.secret_ports
                else {}
            ),
            "requirements": [{"class": r} for r in sorted(self.reqs)],
            "inputs": self.cwl_inputs,
            "outputs": cwl_outputs,
            "steps": {
                k: (v | {"run": str(v["run"]).removeprefix("_tools/")}) if not self.is_root else v
                for k, v in self.steps.items()
            },
        }
        if self.is_root:
            root_name = f"{sanitize_ident(self.wf.name)}.cwl"
            self.bundle.files[root_name] = dump_cwl(doc)
            return root_name
        return self.bundle.write_tool(f"wf_{self.wf.name}{'_done' if self.emit_done else ''}", dump_cwl(doc))


def _cwl_label_notes(workflow: abt.Workflow) -> tuple[diagnostics.Diagnostic, ...]:
    """Return one E303 NOTE if any task or step in `workflow` declares scheduling `labels`."""
    found: set[str] = set()
    visited: set[int] = set()

    def _walk_expr(expr: abt.Expr) -> None:
        if isinstance(expr, abt.CallExpr):
            target = expr.target
            if isinstance(target, abt.Workflow):
                _walk_wf(target)
            else:
                found.update(target.labels)
        for ch in child_exprs(expr):
            _walk_expr(ch)

    def _walk_wf(wf: abt.Workflow) -> None:
        if id(wf) in visited:
            return
        visited.add(id(wf))
        for b in wf.bindings:
            found.update(b.meta.labels)
            _walk_expr(b.expr)
        for _, oe in wf.outputs:
            _walk_expr(oe)

    _walk_wf(workflow)
    if not found:
        return ()
    names = ", ".join(sorted(found))
    return (
        diagnostics.Diagnostic(
            diagnostics.Severity.NOTE,
            diagnostics.Code.E303,
            f"Ignoring scheduling labels ({names}): CWL v1.2 has no native process label directive.",
            target="cwl",
        ),
    )


class CwlBackdoor:
    """CWL v1.2 back door enforcing injectivity and closed capability checks."""

    target: str = "cwl"

    def check_type(self, typ: types.Type) -> tuple[diagnostics.Diagnostic, ...]:
        """Check representation injectivity of `typ` on CWL v1.2."""
        return check_cwl_type(typ)

    def compile(self, workflow: abt.Workflow) -> TargetReport:
        """Audit injectivity & capabilities, then emit multi-file standard CWL v1.2."""
        diags: list[diagnostics.Diagnostic] = []
        relocated: dict[tuple[str, str], str] = {}
        audit_cwl_workflow(workflow, diags, relocated)
        if diags:
            return Refused(tuple(diags))
        lowered_wf = lower_tolerate_workflows(workflow)
        if lowered_wf is not workflow:
            audit_cwl_workflow(lowered_wf, diags, relocated)
            if diags:
                return Refused(tuple(diags))
        files: dict[str, str] = {}
        root_file = _CwlBundle(files, relocated).emit_workflow(lowered_wf, is_root=True)
        return Lowered(flatten_cwl_artifact(Artifact("cwl", root_file, files)), notes=_cwl_label_notes(workflow))
