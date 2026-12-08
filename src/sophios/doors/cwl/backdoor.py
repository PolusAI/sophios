"""Standard CWL v1.2 back door with representation injectivity, closed capability table, and oracle codec."""
from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import io
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, assert_never
from ruamel.yaml import YAML

from sophios import diagnostics
from sophios.doors.protocols import Artifact, Lowered, Refused, TargetReport, file_uri_to_path, sanitize_ident
from sophios.kernel import abt, statics, types
from .importer import EdamCodec

__all__ = ["CWL_MAX_SAFE_INT", "CwlBackdoor", "CwlIntOverflowError", "decode_cwl", "encode_cwl"]

CWL_MAX_SAFE_INT: int = (1 << 53) - 1


def _diag(code: diagnostics.Code, msg: str, fix: str, origin: object | None = None) -> diagnostics.Diagnostic:
    span = origin if isinstance(origin, diagnostics.SourceSpan) else None
    return diagnostics.Diagnostic(diagnostics.Severity.ERROR, code, msg, fix=fix, span=span, target="cwl")


class CwlIntOverflowError(ValueError):
    """Raised when a wire integer exceeds CWL's 53-bit IEEE-754 exact domain (Stage 5 E504)."""

    def __init__(self, value: int) -> None:
        super().__init__("INT_OVERFLOW")
        self.value = value
        self.diagnostic = _diag(
            diagnostics.Code.E504,
            f"Integer {value} exceeds CWL 53-bit IEEE-754 exact domain (±{CWL_MAX_SAFE_INT})",
            "Use an integer within ±(2^53 - 1) or run on a 64-bit target.",
        )


def _check_safe_int(value: int) -> None:
    if not (-CWL_MAX_SAFE_INT <= value <= CWL_MAX_SAFE_INT):
        raise CwlIntOverflowError(value)


def _dump_cwl(doc: Mapping[str, Any]) -> str:
    yml = YAML(typ="rt")
    yml.default_flow_style = False
    buf = io.StringIO()
    yml.dump(dict(doc), buf)
    return buf.getvalue()


class _CwlCodec:
    """Representation injectivity (`check_type`), CWL type rendering, and `encode_cwl`/`decode_cwl`."""

    @classmethod
    def wire_kind(cls, typ: types.Type) -> str | None:
        match typ:
            case types.BoolT():
                return "boolean"
            case types.IntT():
                return "long"
            case types.FloatT():
                return "double"
            case types.StringT():
                return "string"
            case types.FileT():
                return "File"
            case types.DirT():
                return "Directory"
            case types.ListT():
                return "array"
            case types.MapT():
                return "string"
            case types.RecordT(items):
                return "null" if not items else "record"
            case types.SumT() as st:
                if types.is_opt(st):
                    return "nullable"
                if types.is_enum(st):
                    return "string"
                return "union"
            case types.AnyT():
                return None
            case _:
                assert_never(typ)

    @classmethod
    def _can_encode_null(cls, typ: types.Type) -> bool:
        match typ:
            case types.RecordT(()) | types.AnyT():
                return True
            case types.SumT(items) as st:
                if types.is_opt(st):
                    return True
                if types.is_enum(st):
                    return False
                return any(cls._can_encode_null(arm_t) for _, arm_t in items)
            case _:
                return False

    @classmethod
    def check_type(cls, typ: types.Type, origin: object | None = None) -> tuple[diagnostics.Diagnostic, ...]:
        """Verify CWL v1.2 representation injectivity for `typ`."""
        match typ:
            case types.BoolT() | types.IntT() | types.FloatT() | types.StringT() | types.FileT() | types.AnyT():
                return ()
            case types.DirT(_, of):
                return cls.check_type(of, origin) if of is not None else ()
            case types.ListT(elem):
                return cls.check_type(elem, origin)
            case types.MapT(val_t):
                if cls._contains_path(val_t):
                    return (
                        _diag(
                            diagnostics.Code.E303,
                            f"CWL target does not support Map with File/Dir values: {typ}",
                            "Use List(Record(...)) instead of Map(File/Dir).",
                            origin,
                        ),
                    )
                return cls.check_type(val_t, origin)
            case types.RecordT(items):
                diags: list[diagnostics.Diagnostic] = []
                for _, ft in items:
                    diags.extend(cls.check_type(ft, origin))
                return tuple(diags)
            case types.SumT(items) as st:
                if types.is_opt(st):
                    inner = st.arms["Some"]
                    if cls._can_encode_null(inner):
                        return (
                            _diag(
                                diagnostics.Code.E303,
                                f"Non-injective nullable type on CWL: {typ}",
                                "Avoid Opt(...) wrapping a null-inhabited type (Opt, Unit, Any, or Sum with Unit) on CWL.",
                                origin,
                            ),
                        )
                    return cls.check_type(inner, origin)
                if types.is_enum(st):
                    return ()
                diags = []
                seen_kinds: dict[str, str] = {}
                for lbl, arm_t in items:
                    diags.extend(cls.check_type(arm_t, origin))
                    wk = cls.wire_kind(arm_t)
                    wk_key = "number" if wk in ("long", "double") else wk
                    if wk_key is None or wk_key in ("nullable", "union"):
                        diags.append(
                            _diag(
                                diagnostics.Code.E303,
                                f"Non-injective Sum arm {lbl!r} ({arm_t}) on CWL",
                                "Use disjoint native CWL arm types.",
                                origin,
                            )
                        )
                    elif wk_key in seen_kinds:
                        diags.append(
                            _diag(
                                diagnostics.Code.E303,
                                f"Non-injective Sum on CWL: arms {
                                    seen_kinds[wk_key]!r} and {
                                    lbl!r} share wire type {
                                    wk_key!r}",
                                "Use wire-disjoint arm types (e.g. File | Dir, Int | String).",
                                origin,
                            )
                        )
                    else:
                        seen_kinds[wk_key] = lbl
                return tuple(diags)
            case _:
                assert_never(typ)

    @classmethod
    def _contains_path(cls, typ: types.Type) -> bool:
        match typ:
            case types.FileT() | types.DirT():
                return True
            case types.ListT(elem):
                return cls._contains_path(elem)
            case types.MapT(val_t):
                return cls._contains_path(val_t)
            case types.RecordT(items) | types.SumT(items):
                return any(cls._contains_path(t) for _, t in items)
            case types.BoolT() | types.IntT() | types.FloatT() | types.StringT() | types.AnyT():
                return False
            case _:
                assert_never(typ)

    @classmethod
    def to_cwl_type(cls, typ: types.Type, name_hint: str = "t") -> Any:
        match typ:
            case types.BoolT():
                return "boolean"
            case types.IntT():
                return "long"
            case types.FloatT():
                return "double"
            case types.StringT():
                return "string"
            case types.FileT():
                return "File"
            case types.DirT():
                return "Directory"
            case types.AnyT():
                return "Any"
            case types.ListT(elem):
                return {"type": "array", "items": cls.to_cwl_type(elem, f"{name_hint}_item")}
            case types.MapT():
                return "string"
            case types.RecordT(items):
                if not items:
                    return "null"
                return {
                    "type": "record",
                    "name": sanitize_ident(name_hint),
                    "fields": [{"name": fn, "type": cls.to_cwl_type(ft, f"{name_hint}_{fn}")} for fn, ft in items],
                }
            case types.SumT(items) as st:
                if types.is_opt(st):
                    inner_cwl = cls.to_cwl_type(st.arms["Some"], f"{name_hint}_some")
                    if isinstance(inner_cwl, list):
                        return ["null", *inner_cwl]
                    return ["null", inner_cwl]
                if types.is_enum(st):
                    return {"type": "enum", "name": sanitize_ident(name_hint), "symbols": [lbl for lbl, _ in items]}
                return [cls.to_cwl_type(arm_t, f"{name_hint}_{lbl}") for lbl, arm_t in items]
            case _:
                assert_never(typ)

    @staticmethod
    def _cwl_location(loc: str) -> str:
        if "://" in loc:
            return loc
        p = Path(loc)
        return p.as_uri() if p.is_absolute() else loc

    @classmethod
    def encode(cls, val: abt.Val, typ: types.Type, *, for_doc: bool = False) -> Any:
        match (val, typ):
            case (abt.BoolVal(b), types.BoolT()):
                return b
            case (abt.IntVal(n), types.IntT()):
                _check_safe_int(n)
                return n
            case (abt.FloatVal(f), types.FloatT()):
                return f
            case (abt.StringVal(s), types.StringT()):
                return s
            case (abt.FileVal(loc, _, _, fmt, _, comps), types.FileT()):
                key = "location" if for_doc else "path"
                obj: dict[str, Any] = {"class": "File", key: cls._cwl_location(loc) if for_doc else loc}
                if (edam := EdamCodec.to_edam(fmt)) is not None:
                    obj["format"] = edam
                if comps:
                    obj["secondaryFiles"] = [
                        {"class": "File", key: cls._cwl_location(cf.loc) if for_doc else cf.loc} for _, cf in comps
                    ]
                return obj
            case (abt.DirVal(loc, _, fmt), types.DirT()):
                key = "location" if for_doc else "path"
                dobj: dict[str, Any] = {"class": "Directory", key: cls._cwl_location(loc) if for_doc else loc}
                if (edam := EdamCodec.to_edam(fmt)) is not None:
                    dobj["format"] = edam
                return dobj
            case (abt.ListVal(items), types.ListT(elem)):
                return [cls.encode(it, elem, for_doc=for_doc) for it in items]
            case (abt.MapVal(items), types.MapT(val_t)):
                return json.dumps({k: cls.encode(v, val_t, for_doc=for_doc) for k, v in items}, sort_keys=True)
            case (abt.RecordVal(items), types.RecordT(t_items)):
                if not t_items:
                    return None
                tmap = dict(t_items)
                return {k: cls.encode(v, tmap[k], for_doc=for_doc) for k, v in items}
            case (abt.InjVal(lbl, payload), types.SumT() as st):
                if types.is_opt(st):
                    return None if lbl == "Null" else cls.encode(payload, st.arms["Some"], for_doc=for_doc)
                if types.is_enum(st):
                    return lbl
                return cls.encode(payload, st.arms[lbl], for_doc=for_doc)
            case (abt.DynVal(inner), types.AnyT()):
                return cls.encode(inner, cls._infer_val_type(inner), for_doc=for_doc)
            case _:
                raise ValueError(f"Cannot encode {val!r} as {typ!r}")

    @classmethod
    def _infer_val_type(cls, val: abt.Val) -> types.Type:
        match val:
            case abt.BoolVal():
                return types.BOOL
            case abt.IntVal():
                return types.INT
            case abt.FloatVal():
                return types.FLOAT
            case abt.StringVal():
                return types.STRING
            case abt.FileVal():
                return types.FileT()
            case abt.DirVal():
                return types.DirT()
            case abt.ListVal(items):
                return types.ListT(cls._infer_val_type(items[0]) if items else types.ANY)
            case abt.MapVal(items):
                return types.MapT(cls._infer_val_type(items[0][1]) if items else types.ANY)
            case abt.RecordVal(items):
                return types.RecordT({k: cls._infer_val_type(v) for k, v in items})
            case abt.InjVal(lbl, payload):
                return types.SumT({lbl: cls._infer_val_type(payload)})
            case abt.DynVal():
                return types.ANY
            case _:
                assert_never(val)

    @classmethod
    def _file_val_from_cwl(cls, raw: Mapping[str, Any]) -> abt.FileVal:
        loc = str(raw.get("path") or file_uri_to_path(str(raw.get("location", ""))))
        p = Path(loc)
        bname = str(raw.get("basename") or p.name)
        sha = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else ""
        comps: list[tuple[str, abt.FileVal]] = []
        for sf in raw.get("secondaryFiles") or ():
            if isinstance(sf, Mapping):
                sfv = cls._file_val_from_cwl(sf)
                suffix = sfv.basename.removeprefix(bname) if sfv.basename.startswith(bname) else sfv.basename
                comps.append((suffix, sfv))
        return abt.FileVal(loc, bname, sha, EdamCodec.to_fmt(raw.get("format")), None, tuple(comps))

    @classmethod
    def _dir_val_from_cwl(cls, raw: Mapping[str, Any]) -> abt.DirVal:
        loc = str(raw.get("path") or file_uri_to_path(str(raw.get("location", ""))))
        root = Path(loc)
        entries: list[tuple[str, str | None]] = []
        if root.is_dir():
            for child in sorted(root.rglob("*")):
                rel = child.relative_to(root).as_posix()
                if child.is_dir():
                    entries.append((rel, None))
                elif child.is_file():
                    entries.append((rel, hashlib.sha256(child.read_bytes()).hexdigest()))
        return abt.DirVal(loc, tuple(entries), EdamCodec.to_fmt(raw.get("format")))

    @classmethod
    def decode(cls, raw: Any, typ: types.Type) -> abt.Val:
        match typ:
            case types.BoolT():
                return abt.BoolVal(bool(raw))
            case types.IntT():
                iv = int(raw)
                _check_safe_int(iv)
                return abt.IntVal(iv)
            case types.FloatT():
                return abt.FloatVal(float(raw))
            case types.StringT():
                return abt.StringVal(str(raw))
            case types.FileT():
                assert isinstance(raw, Mapping)
                return cls._file_val_from_cwl(raw)
            case types.DirT():
                assert isinstance(raw, Mapping)
                return cls._dir_val_from_cwl(raw)
            case types.ListT(elem):
                return abt.ListVal(tuple(cls.decode(it, elem) for it in (raw or ())))
            case types.MapT(val_t):
                parsed = json.loads(raw) if isinstance(raw, str) else dict(raw)
                return abt.MapVal({str(k): cls.decode(v, val_t) for k, v in parsed.items()})
            case types.RecordT(items):
                if not items:
                    return abt.UNIT_VAL
                assert isinstance(raw, Mapping)
                return abt.RecordVal({fn: cls.decode(raw.get(fn), ft) for fn, ft in items})
            case types.SumT(items) as st:
                if types.is_opt(st):
                    if raw is None:
                        return abt.InjVal("Null", abt.UNIT_VAL)
                    return abt.InjVal("Some", cls.decode(raw, st.arms["Some"]))
                if types.is_enum(st):
                    return abt.InjVal(str(raw), abt.UNIT_VAL)
                for lbl, arm_t in items:
                    if cls._matches_wire(raw, arm_t):
                        return abt.InjVal(lbl, cls.decode(raw, arm_t))
                raise ValueError(f"Wire value {raw!r} matches no arm of {typ}")
            case types.AnyT():
                return abt.DynVal(cls._decode_any(raw))
            case _:
                assert_never(typ)

    @classmethod
    def _matches_wire(cls, raw: Any, typ: types.Type) -> bool:
        wk = cls.wire_kind(typ)
        if wk == "boolean":
            return isinstance(raw, bool)
        if wk == "long":
            return isinstance(raw, int) and not isinstance(raw, bool)
        if wk == "double":
            return isinstance(raw, (int, float)) and not isinstance(raw, bool)
        if wk == "string":
            return isinstance(raw, str)
        if wk == "File":
            return isinstance(raw, Mapping) and raw.get("class") == "File"
        if wk == "Directory":
            return isinstance(raw, Mapping) and raw.get("class") == "Directory"
        if wk == "array":
            return isinstance(raw, list)
        if wk == "record":
            return isinstance(raw, Mapping) and raw.get("class") not in ("File", "Directory")
        if wk == "null":
            return raw is None
        return False

    @classmethod
    def _decode_any(cls, raw: Any) -> abt.Val:
        if isinstance(raw, bool):
            return abt.BoolVal(raw)
        if isinstance(raw, int):
            _check_safe_int(raw)
            return abt.IntVal(raw)
        if isinstance(raw, float):
            return abt.FloatVal(raw)
        if isinstance(raw, str):
            return abt.StringVal(raw)
        if isinstance(raw, list):
            return abt.ListVal(tuple(cls._decode_any(x) for x in raw))
        if isinstance(raw, Mapping):
            if raw.get("class") == "File":
                return cls._file_val_from_cwl(raw)
            if raw.get("class") == "Directory":
                return cls._dir_val_from_cwl(raw)
            return abt.RecordVal({str(k): cls._decode_any(v) for k, v in raw.items()})
        return abt.UNIT_VAL


def encode_cwl(val: abt.Val, typ: types.Type) -> Any:
    """Encode a Kernel `Val` into a CWL v1.2 job input value."""
    return _CwlCodec.encode(val, typ)


def decode_cwl(raw: Any, typ: types.Type) -> abt.Val:
    """Decode a `cwltool` JSON output value into an observable Kernel `Val`."""
    return _CwlCodec.decode(raw, typ)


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
                    return cls._wire_test(ts, tt.arms[lbl])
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
            case abt.PArith(op, l, r):
                ls = cls.render(l, env, js_vars)
                rs = cls.render(r, env, js_vars)
                if op == "/":
                    return (
                        f"(function(a,b){{if(b===0)throw new Error('DIV_BY_ZERO');"
                        f"var v=a/b;if(!isFinite(v))throw new Error('NON_FINITE_FLOAT');return v;}})({ls},{rs})"
                    )
                if op == "%":
                    return (
                        f"(function(a,b){{if(b===0)throw new Error('MOD_BY_ZERO');"
                        f"var q=a/b;if(!isFinite(q))throw new Error('NON_FINITE_FLOAT');"
                        f"var v=a-Math.floor(q)*b;if(!isFinite(v))throw new Error('NON_FINITE_FLOAT');return v;}})({ls},{rs})"
                    )
                return f"(function(v){{if(!isFinite(v))throw new Error('NON_FINITE_FLOAT');return v;}})(({ls}) {op} ({rs}))"
            case abt.PMath(fn, args):
                ra = [cls.render(a, env, js_vars) for a in args]
                if fn == "round":
                    x = ra[0]
                    return (
                        f"(function(x){{var f=Math.floor(x),d=x-f;"
                        f"if(d<0.5)return f;if(d>0.5)return f+1;return f%2===0?f:f+1;}})({x})"
                    )
                if fn == "sqrt":
                    return f"(function(x){{if(x<0)throw new Error('MATH_DOMAIN');return Math.sqrt(x);}})({ra[0]})"
                if fn == "pow":
                    return f"(function(x,y){{var v=Math.pow(x,y);if(!isFinite(v))throw new Error('MATH_DOMAIN');return v;}})({ra[0]},{ra[1]})"
                return f"Math.{fn}({', '.join(ra)})"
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

    @classmethod
    def _wire_test(cls, expr: str, typ: types.Type) -> str:
        wk = _CwlCodec.wire_kind(typ)
        if wk == "boolean":
            return f"(typeof ({expr}) === 'boolean')"
        if wk in ("long", "double"):
            return f"(typeof ({expr}) === 'number')"
        if wk == "string":
            return f"(typeof ({expr}) === 'string')"
        if wk == "File":
            return f"(({expr}) !== null && typeof ({expr}) === 'object' && ({expr})['class'] === 'File')"
        if wk == "Directory":
            return f"(({expr}) !== null && typeof ({expr}) === 'object' && ({expr})['class'] === 'Directory')"
        if wk == "array":
            return f"Array.isArray({expr})"
        if wk == "record":
            return (
                f"(({expr}) !== null && typeof ({expr}) === 'object' && !Array.isArray({expr})"
                f" && ({expr})['class'] !== 'File' && ({expr})['class'] !== 'Directory')"
            )
        return f"(({expr}) === null)"

    @classmethod
    def free_vars(cls, pred: abt.Pred) -> set[str]:
        match pred:
            case abt.PLit():
                return set()
            case abt.PVar(name):
                return {name}
            case abt.PField(t, _) | abt.PIsTag(t, _) | abt.PNot(t):
                return cls.free_vars(t)
            case abt.PIndex(a, b) | abt.PAnd(a, b) | abt.POr(a, b) | abt.PCmp(_, a, b) | abt.PArith(_, a, b):
                return cls.free_vars(a) | cls.free_vars(b)
            case abt.PMath(_, args):
                out: set[str] = set()
                for a in args:
                    out |= cls.free_vars(a)
                return out
            case _:
                assert_never(pred)


@dataclass(slots=True)
class _BindingRef:
    """How a Kernel `let` binder is wired on the CWL workflow graph."""

    typ: types.Type
    source: str | None = None
    step_ports: dict[str, str] | None = None


class _CwlLowering:
    """Stateful single-workflow CWL v1.2 compiler emitting multi-file standard CWL."""

    def __init__(self, files: dict[str, str], packed: Mapping[str, str] | None = None) -> None:
        self._files = files
        self._packed = dict(packed) if packed else {}
        self._counter = 0

    def _fresh(self, prefix: str) -> str:
        self._counter += 1
        return f"_{prefix}_{self._counter}"

    def _tool_file(self, base: str, doc: Mapping[str, Any]) -> str:
        rel = f"_tools/{sanitize_ident(base)}.cwl"
        if rel in self._files:
            content = _dump_cwl(doc)
            if self._files[rel] == content:
                return rel
            rel = f"_tools/{sanitize_ident(base)}_{self._fresh('t')}.cwl"
            self._files[rel] = content
            return rel
        self._files[rel] = _dump_cwl(doc)
        return rel

    def _raw_tool_file(self, base: str, raw_text: str) -> str:
        rel = f"_tools/{sanitize_ident(base)}.cwl"
        if rel in self._files and self._files[rel] != raw_text:
            rel = f"_tools/{sanitize_ident(base)}_{self._fresh('o')}.cwl"
        self._files[rel] = raw_text
        return rel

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
                src_js = cls._port_js(src, port_types, active_vars)
                inner_arrs = [cls._word_to_js_array(w, port_types, active_vars) for w in words]
                joined = f"[].concat({', '.join(inner_arrs)})" if inner_arrs else "[]"
                return f"({src_js} === true ? ({joined}) : [])"
            case abt.OptWord(src, binder, words):
                src_js = cls._port_js(src, port_types, active_vars)
                st = cls._src_type(src, port_types)
                inner_t = st.arms["Some"] if (isinstance(st, types.SumT) and types.is_opt(st)) else types.ANY
                js_var = f"_w_{binder}"
                sub_types = dict(port_types) | {binder: inner_t}
                sub_vars = active_vars | {binder: js_var}
                inner_arrs = [cls._word_to_js_array(w, sub_types, sub_vars) for w in words]
                joined = f"[].concat({', '.join(inner_arrs)})" if inner_arrs else "[]"
                return f"({src_js} !== null ? (function({js_var}){{ return {joined}; }})({src_js}) : [])"
            case abt.RepeatWord(src, binder, words):
                src_js = cls._port_js(src, port_types, active_vars)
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
        if needs.gpus is not None and needs.gpus > 0:
            namespaces["cwltool"] = "http://commonwl.org/cwltool#"
            hints.append({
                "class": "cwltool:CUDARequirement",
                "cudaVersionMin": "11.0",
                "cudaComputeCapability": "3.0",
                "cudaDeviceCountMin": needs.gpus,
            })
        if needs.env:
            reqs.append({
                "class": "EnvVarRequirement",
                "envDef": [
                    {"envName": k, "envValue": f"$({cls._tmpl_js(v, port_types)})"}
                    for k, v in needs.env
                ],
            })
        return reqs, hints, namespaces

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
        cwl_t = _CwlCodec.to_cwl_type(out_type, f"out_{out.name}")
        stdout_name: str | None = None
        stderr_name: str | None = None
        entry: dict[str, Any] = {"type": cwl_t}
        if isinstance(out.typ, types.FileT) and out.typ.companions:
            entry["secondaryFiles"] = sorted(out.typ.companions)
        if isinstance(out.typ, types.FileT) and (edam := EdamCodec.to_edam(out.typ.fmt)) is not None:
            entry["format"] = edam
        match out.capture:
            case abt.StdoutCapture():
                stdout_name = stdout_glob
                if nullable_for_tolerate:
                    entry["outputBinding"] = {"glob": stdout_glob, "outputEval": "$(self.length ? self[0] : null)"}
                else:
                    entry["outputBinding"] = {"glob": stdout_glob}
            case abt.StderrCapture():
                stderr_name = stderr_glob
                if nullable_for_tolerate:
                    entry["outputBinding"] = {"glob": stderr_glob, "outputEval": "$(self.length ? self[0] : null)"}
                else:
                    entry["outputBinding"] = {"glob": stderr_glob}
            case abt.PathCapture(tmpl):
                gexpr = f"$({cls._tmpl_js(tmpl, port_types)})"
                if nullable_for_tolerate:
                    entry["outputBinding"] = {"glob": gexpr, "outputEval": "$(self.length === 1 ? self[0] : null)"}
                else:
                    entry["outputBinding"] = {
                        "glob": gexpr,
                        "outputEval": "${ if (self.length !== 1) throw new Error('CaptureFailed: ' + self.length); return self[0]; }",
                    }
            case abt.GlobCapture(tmpl):
                gexpr = f"$({cls._tmpl_js(tmpl, port_types)})"
                if isinstance(out.typ, types.ListT):
                    sort_js = (
                        "${ return self.slice().sort(function(a, b) {"
                        " var ka = a.basename, kb = b.basename;"
                        " return ka < kb ? -1 : (ka > kb ? 1 : 0); }); }"
                    )
                    entry["outputBinding"] = {"glob": gexpr, "outputEval": sort_js}
                elif isinstance(out.typ, types.SumT) and types.is_opt(out.typ):
                    opt_js = (
                        "${ if (self.length === 0) return null;"
                        " if (self.length === 1) return self[0];"
                        " throw new Error('CaptureFailed: ambiguous Opt glob'); }"
                    )
                    entry["outputBinding"] = {"glob": gexpr, "outputEval": opt_js}
                elif nullable_for_tolerate:
                    entry["outputBinding"] = {"glob": gexpr, "outputEval": "$(self.length === 1 ? self[0] : null)"}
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

    def emit_task(
        self, task: abt.Task, tolerate_codes: frozenset[int] | None = None, *, emit_done: bool = False
    ) -> str:
        match task:
            case abt.OpaqueTask(name, _, payload):
                assert isinstance(payload, Mapping) and "text" in payload
                raw_path = payload.get("path")
                if isinstance(raw_path, str) and raw_path in self._packed:
                    return self._raw_tool_file(name, self._packed[raw_path])
                return self._raw_tool_file(name, str(payload["text"]))
            case abt.ExecTask():
                return self._emit_exec_task(task, tolerate_codes, emit_done=emit_done)
            case abt.ScriptTask():
                return self._emit_script_task(task, tolerate_codes, emit_done=emit_done)
            case abt.CodeTask():
                raise AssertionError("CodeTask must be refused before emit_task")
            case _:
                assert_never(task)

    def _emit_exec_task(
        self, task: abt.ExecTask, tolerate_codes: frozenset[int] | None, *, emit_done: bool = False
    ) -> str:
        port_types = {p.name: p.typ for p in task.inputs}
        reqs: list[dict[str, Any]] = [{"class": "InlineJavascriptRequirement"}]
        nreqs, hints, ns = self._needs_reqs(task.needs, port_types)
        reqs.extend(nreqs)

        container = task.cmd.container
        if container is not None:
            reqs.append({"class": "DockerRequirement", "dockerPull": container})

        listing: list[dict[str, Any]] = []
        for st in task.stage:
            match st:
                case abt.StageInput(port, as_name, writable):
                    entry: dict[str, Any] = {
                        "entry": f"$(inputs[{json.dumps(port)}])",
                        "entryname": f"$({self._tmpl_js(as_name, port_types)})",
                    }
                    if writable:
                        entry["writable"] = True
                    listing.append(entry)
                case abt.StageText(name_t, content_t):
                    listing.append({
                        "entryname": f"$({self._tmpl_js(name_t, port_types)})",
                        "entry": f"$({self._tmpl_js(content_t, port_types)})",
                    })
                case _:
                    assert_never(st)
        if listing:
            reqs.append({"class": "InitialWorkDirRequirement", "listing": listing})

        cwl_inputs: dict[str, Any] = {}
        for p in task.inputs:
            idef: dict[str, Any] = {"type": _CwlCodec.to_cwl_type(p.typ, f"in_{p.name}")}
            if isinstance(p.typ, types.FileT) and p.typ.companions:
                idef["secondaryFiles"] = sorted(p.typ.companions)
            cwl_inputs[p.name] = idef

        match task.cmd:
            case abt.Command(prog, args):
                all_words = (prog, *args)
                base_cmd: list[str] = []
                start_idx = 0
                if isinstance(prog, abt.LitWord):
                    base_cmd = [prog.text]
                    start_idx = 1
                arg_words = all_words[start_idx:]
            case abt.Entrypoint(_, args):
                base_cmd = []
                arg_words = args
            case _:
                assert_never(task.cmd)

        cwl_args: list[Any] = []
        for w in arg_words:
            if isinstance(w, abt.LitWord):
                if "$(" in w.text or "${" in w.text:
                    cwl_args.append({"valueFrom": f"$({json.dumps(w.text)})"})
                else:
                    cwl_args.append(w.text)
            else:
                js_arr = self._word_to_js_array(w, port_types)
                cwl_args.append({"valueFrom": f"$({js_arr})"})

        tol = tolerate_codes is not None
        cwl_outputs: dict[str, Any] = {}
        stdout_s: str | None = f"$({self._tmpl_js(task.stdout, port_types)})" if task.stdout else None
        stderr_s: str | None = f"$({self._tmpl_js(task.stderr, port_types)})" if task.stderr else None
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
        doc["requirements"] = reqs
        if hints:
            doc["hints"] = hints
        doc["baseCommand"] = base_cmd
        if cwl_args:
            doc["arguments"] = cwl_args
        doc["inputs"] = cwl_inputs
        doc["outputs"] = cwl_outputs
        if task.stdin is not None:
            doc["stdin"] = f"$({self._port_js(task.stdin, port_types)})"
        if stdout_s is not None:
            doc["stdout"] = stdout_s
        if stderr_s is not None:
            doc["stderr"] = stderr_s
        if tolerate_codes:
            doc["successCodes"] = [0, *sorted(tolerate_codes)]
        suffix = f"_tol_{'_'.join(str(c) for c in sorted(tolerate_codes))}" if tolerate_codes else ""
        if emit_done and not task.outputs:
            suffix = f"{suffix}_done"
        return self._tool_file(f"{task.name}{suffix}", doc)

    def _emit_script_task(
        self, task: abt.ScriptTask, tolerate_codes: frozenset[int] | None, *, emit_done: bool = False
    ) -> str:
        port_types = {p.name: p.typ for p in task.inputs}
        reqs: list[dict[str, Any]] = [{"class": "InlineJavascriptRequirement"}]
        nreqs, hints, ns = self._needs_reqs(task.needs, port_types)
        reqs.extend(nreqs)
        if task.container is not None:
            reqs.append({"class": "DockerRequirement", "dockerPull": task.container})

        script_entry = f"$({json.dumps(task.body)})" if ("$(" in task.body or "${" in task.body) else task.body
        listing: list[dict[str, Any]] = [
            {"entryname": "_sophios_script.sh", "entry": script_entry}
        ]
        for st in task.stage:
            match st:
                case abt.StageInput(port, as_name, writable):
                    entry: dict[str, Any] = {
                        "entry": f"$(inputs[{json.dumps(port)}])",
                        "entryname": f"$({self._tmpl_js(as_name, port_types)})",
                    }
                    if writable:
                        entry["writable"] = True
                    listing.append(entry)
                case abt.StageText(name_t, content_t):
                    listing.append({
                        "entryname": f"$({self._tmpl_js(name_t, port_types)})",
                        "entry": f"$({self._tmpl_js(content_t, port_types)})",
                    })
                case _:
                    assert_never(st)
        reqs.append({"class": "InitialWorkDirRequirement", "listing": listing})

        cwl_inputs = {p.name: {"type": _CwlCodec.to_cwl_type(p.typ, f"in_{p.name}")} for p in task.inputs}
        tol = tolerate_codes is not None
        cwl_outputs: dict[str, Any] = {}
        stdout_s: str | None = None
        stderr_s: str | None = None
        for out in task.outputs:
            oentry, so, se = self._capture_output(
                out, port_types, tol, stdout_glob=stdout_s or "stdout", stderr_glob=stderr_s or "stderr"
            )
            cwl_outputs[out.name] = oentry
            if so is not None:
                stdout_s = so
            if se is not None:
                stderr_s = se
        if tol:
            cwl_outputs["_exit_code"] = {"type": "long", "outputBinding": {"outputEval": "$(runtime.exitCode)"}}
        if emit_done and not cwl_outputs:
            cwl_outputs["_done"] = {"type": "null", "outputBinding": {"outputEval": "$(null)"}}

        doc: dict[str, Any] = {"cwlVersion": "v1.2", "class": "CommandLineTool"}
        if ns:
            doc["$namespaces"] = ns
        doc["requirements"] = reqs
        if hints:
            doc["hints"] = hints
        doc["baseCommand"] = list(task.interp)
        doc["arguments"] = ["_sophios_script.sh"]
        doc["inputs"] = cwl_inputs
        doc["outputs"] = cwl_outputs
        if stdout_s is not None:
            doc["stdout"] = stdout_s
        if stderr_s is not None:
            doc["stderr"] = stderr_s
        if tolerate_codes:
            doc["successCodes"] = [0, *sorted(tolerate_codes)]
        suffix = f"_tol_{'_'.join(str(c) for c in sorted(tolerate_codes))}" if tolerate_codes else ""
        if emit_done and not task.outputs:
            suffix = f"{suffix}_done"
        return self._tool_file(f"{task.name}{suffix}", doc)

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
                lt = of if of is not None else _CwlCodec._infer_val_type(val)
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
                enc = _CwlCodec.encode(cval, ctyp, for_doc=True)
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
            parsed = YAML(typ="safe").load(raw_text)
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

        def extract(section: Any) -> dict[str, Any]:
            out: dict[str, Any] = {}
            if isinstance(section, Mapping):
                for k, v in section.items():
                    out[str(k)] = v["type"] if isinstance(v, Mapping) and "type" in v else v
            elif isinstance(section, list):
                for item in section:
                    if isinstance(item, Mapping) and "id" in item and "type" in item:
                        out[str(item["id"])] = item["type"]
            return out

        return extract(doc.get("inputs")), extract(doc.get("outputs"))

    def _expr_tool(
        self, name: str, in_types: Mapping[str, types.Type], out_type: types.Type, js_body: str
    ) -> str:
        doc: dict[str, Any] = {
            "cwlVersion": "v1.2",
            "class": "ExpressionTool",
            "requirements": [{"class": "InlineJavascriptRequirement"}],
            "inputs": {k: {"type": _CwlCodec.to_cwl_type(t, f"in_{k}")} for k, t in in_types.items()},
            "outputs": {"result": {"type": _CwlCodec.to_cwl_type(out_type, f"out_{name}")}},
            "expression": f"${{ {js_body} }}",
        }
        return self._tool_file(name, doc)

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
            idef: dict[str, Any] = {"type": _CwlCodec.to_cwl_type(wire_t, f"wf_in_{p.name}")}
            if p.default is not None:
                idef["default"] = _CwlCodec.encode(p.default, p.typ, for_doc=True)
            cwl_inputs[p.name] = idef
            if p.name in narrow:
                nt = self._expr_tool(f"narrow_{p.name}", {"v": wire_t}, p.typ, "return {result: inputs.v};")
                nsid = self._add_step(steps, f"narrow_{p.name}", nt, {"v": p.name}, ["result"], (), {})
                env_refs[p.name] = _BindingRef(p.typ, source=f"{nsid}/result")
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
            used_vars = self._expr_free_vars(body)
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
            sid = self._add_step(steps, step_hint, sub_path, step_in, [
                                 "result"], after_deps, cur_refs, when_js, when_in)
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
                    chk = _PredJs._wire_test("inputs.v", to_type)
                    tpath = self._expr_tool(
                        f"unbox_{step_hint}",
                        {"v": types.ANY},
                        to_type,
                        f"if (!({chk})) throw new Error('TYPE_MISMATCH'); return {{result: inputs.v}};",
                    )
                    sid = self._add_step(steps, step_hint, tpath, {"v": src}, ["result"], after_deps, cur_refs)
                    return _BindingRef(to_type, source=f"{sid}/result")
                case abt.Lit(val, of):
                    lt = of if of is not None else _CwlCodec._infer_val_type(val)
                    if self._has_file_or_dir_val(val):
                        lit_in = self._fresh("_lit")
                        while lit_in in cwl_inputs:
                            lit_in = self._fresh("_lit")
                        cwl_inputs[lit_in] = {
                            "type": _CwlCodec.to_cwl_type(lt, f"wf_in_{lit_in}"),
                            "default": _CwlCodec.encode(val, lt, for_doc=True),
                        }
                        ref = _BindingRef(lt, source=lit_in)
                        if after_deps:
                            return self._wrap_pass(step_hint, ref, cur_refs, after_deps, steps)
                        return ref
                    enc = _CwlCodec.encode(val, lt)
                    tpath = self._expr_tool(
                        f"lit_{step_hint}", {}, lt, f"return {{result: {json.dumps(enc)}}};"
                    )
                    sid = self._add_step(steps, step_hint, tpath, {}, ["result"], after_deps, cur_refs)
                    return _BindingRef(lt, source=f"{sid}/result")
                case abt.FieldExpr(target, fld):
                    tref = lower_expr(target, f"{step_hint}_t", cur_env, cur_refs)
                    assert isinstance(tref.typ, types.RecordT)
                    ft = tref.typ.fields[fld]
                    if tref.step_ports is not None and fld in tref.step_ports and not after_deps:
                        return _BindingRef(ft, source=tref.step_ports[fld])
                    src = self._materialize(tref, f"{step_hint}_mat", steps)
                    tpath = self._expr_tool(
                        f"field_{step_hint}", {"r": tref.typ}, ft, f"return {{result: inputs.r[{json.dumps(fld)}]}}; "
                    )
                    sid = self._add_step(steps, step_hint, tpath, {"r": src}, ["result"], after_deps, cur_refs)
                    return _BindingRef(ft, source=f"{sid}/result")
                case abt.InjExpr(lbl, payload, as_type):
                    if types.is_opt(as_type) and lbl == "Null":
                        tpath = self._expr_tool(f"null_{step_hint}", {}, as_type, "return {result: null};")
                        sid = self._add_step(steps, step_hint, tpath, {}, ["result"], after_deps, cur_refs)
                        return _BindingRef(as_type, source=f"{sid}/result")
                    if types.is_enum(as_type):
                        tpath = self._expr_tool(
                            f"enum_{step_hint}", {}, as_type, f"return {{result: {json.dumps(lbl)}}};"
                        )
                        sid = self._add_step(steps, step_hint, tpath, {}, ["result"], after_deps, cur_refs)
                        return _BindingRef(as_type, source=f"{sid}/result")
                    pref = lower_expr(payload, step_hint, cur_env, cur_refs, after_deps)
                    return _BindingRef(as_type, source=pref.source, step_ports=pref.step_ports)
                case abt.RecordExpr(f_exprs):
                    if not f_exprs:
                        tpath = self._expr_tool(f"unit_{step_hint}", {}, types.UNIT, "return {result: null};")
                        sid = self._add_step(steps, step_hint, tpath, {}, ["result"], after_deps, cur_refs)
                        return _BindingRef(types.UNIT, source=f"{sid}/result")
                    in_t: dict[str, types.Type] = {}
                    in_s: dict[str, Any] = {}
                    for fn, fe in f_exprs:
                        fr = lower_expr(fe, f"{step_hint}_{fn}", cur_env, cur_refs)
                        in_t[fn] = fr.typ
                        in_s[fn] = self._materialize(fr, f"{step_hint}_{fn}_m", steps)
                    rec_t = types.RecordT(in_t)
                    fields_js = ", ".join(f"{json.dumps(fn)}: inputs[{json.dumps(fn)}]" for fn in in_t)
                    tpath = self._expr_tool(f"rec_{step_hint}", in_t, rec_t, f"return {{result: {{{fields_js}}}}};")
                    sid = self._add_step(steps, step_hint, tpath, in_s, ["result"], after_deps, cur_refs)
                    return _BindingRef(rec_t, source=f"{sid}/result")
                case abt.ListExpr(items, elem_t):
                    in_t = {}
                    in_s = {}
                    for idx, it in enumerate(items):
                        ir = lower_expr(it, f"{step_hint}_{idx}", cur_env, cur_refs)
                        in_t[f"i{idx}"] = ir.typ
                        in_s[f"i{idx}"] = self._materialize(ir, f"{step_hint}_{idx}_m", steps)
                    arr_js = ", ".join(f"inputs.i{idx}" for idx in range(len(items)))
                    lt = types.ListT(elem_t)
                    tpath = self._expr_tool(f"list_{step_hint}", in_t, lt, f"return {{result: [{arr_js}]}};")
                    sid = self._add_step(steps, step_hint, tpath, in_s, ["result"], after_deps, cur_refs)
                    return _BindingRef(lt, source=f"{sid}/result")
                case abt.AfterExpr(deps, body):
                    return lower_expr(body, step_hint, cur_env, cur_refs, after_deps + deps, need_done)
                case abt.GuardExpr(pred, body):
                    fvs = sorted(_PredJs.free_vars(pred))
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
                    chk_path = self._expr_tool(f"tolchk_{step_hint}", chk_in_t, opt_t, check_js)
                    chk_sid = self._add_step(steps, f"{step_hint}_tol", chk_path, chk_in_s, ["result"], (), cur_refs)
                    return _BindingRef(opt_t, source=f"{chk_sid}/result")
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
                                _CwlCodec.to_cwl_type(aref.typ, f"ci_{aname}"),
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
                                _CwlCodec.to_cwl_type(aref.typ, f"ci_{aname}"),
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
                                _CwlCodec.to_cwl_type(out_types[on], f"co_{on}"),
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
                        fvs = sorted(_PredJs.free_vars(br.pred))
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
                    src = self._materialize(iref, f"{step_hint}_fl_m", steps)
                    out_t = iref.typ.elem
                    tpath = self._expr_tool(
                        f"flat_{step_hint}",
                        {"xs": iref.typ},
                        out_t,
                        "var out=[]; for (var i=0;i<inputs.xs.length;i++) out=out.concat(inputs.xs[i]); return {result: out};",
                    )
                    sid = self._add_step(steps, step_hint, tpath, {"xs": src}, ["result"], after_deps, cur_refs)
                    return _BindingRef(out_t, source=f"{sid}/result")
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
                    tpath = self._expr_tool(f"zip_{step_hint}", in_t, out_t, js)
                    sid = self._add_step(steps, step_hint, tpath, in_s, ["result"], after_deps, cur_refs)
                    return _BindingRef(out_t, source=f"{sid}/result")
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
                    tpath = self._expr_tool(f"prod_{step_hint}", in_t, out_t, js)
                    sid = self._add_step(steps, step_hint, tpath, in_s, ["result"], after_deps, cur_refs)
                    return _BindingRef(out_t, source=f"{sid}/result")
                case abt.GroupByExpr(inner, key):
                    iref = lower_expr(inner, f"{step_hint}_gb", cur_env, cur_refs)
                    assert isinstance(iref.typ, types.ListT) and isinstance(iref.typ.elem, types.RecordT)
                    key_t = iref.typ.elem.fields[key]
                    out_t = types.ListT(types.RecordT({"key": key_t, "items": iref.typ}))
                    src = self._materialize(iref, f"{step_hint}_gb_m", steps)
                    js = (
                        "var order=[], groups=Object.create(null); for (var i=0;i<inputs.xs.length;i++){"
                        f" var it=inputs.xs[i], k=it[{json.dumps(key)}], sk=String(k);"
                        " if (!(sk in groups)) { order.push(sk); groups[sk]={key: k, items: []}; }"
                        " groups[sk].items.push(it); }"
                        " return {result: order.map(function(sk){ return groups[sk]; })};"
                    )
                    tpath = self._expr_tool(f"gb_{step_hint}", {"xs": iref.typ}, out_t, js)
                    sid = self._add_step(steps, step_hint, tpath, {"xs": src}, ["result"], after_deps, cur_refs)
                    return _BindingRef(out_t, source=f"{sid}/result")
                case abt.JoinExpr(left, right, lk, rk):
                    lref = lower_expr(left, f"{step_hint}_jl", cur_env, cur_refs)
                    rref = lower_expr(right, f"{step_hint}_jr", cur_env, cur_refs)
                    assert isinstance(lref.typ, types.ListT) and isinstance(lref.typ.elem, types.RecordT)
                    assert isinstance(rref.typ, types.ListT) and isinstance(rref.typ.elem, types.RecordT)
                    key_t = lref.typ.elem.fields[lk]
                    out_t = types.ListT(types.RecordT({"key": key_t, "left": lref.typ.elem, "right": rref.typ.elem}))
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
                    tpath = self._expr_tool(f"join_{step_hint}", {"ls": lref.typ, "rs": rref.typ}, out_t, js)
                    sid = self._add_step(steps, step_hint, tpath, {"ls": lsrc, "rs": rsrc}, [
                                         "result"], after_deps, cur_refs)
                    return _BindingRef(out_t, source=f"{sid}/result")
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
                "type": _CwlCodec.to_cwl_type(oref.typ, f"wf_out_{oname}"),
                "outputSource": osrc,
            }
        if emit_done and not cwl_outputs:
            dt = self._expr_tool(f"done_{wf.name}", {}, types.UNIT, "return {result: null};")
            dsid = self._add_step(steps, "_done", dt, {}, ["result"], tuple(b.var for b in wf.bindings), env_refs)
            cwl_outputs["_done"] = {"type": "null", "outputSource": f"{dsid}/result"}

        doc: dict[str, Any] = {
            "cwlVersion": "v1.2",
            "class": "Workflow",
            "requirements": [{"class": r} for r in sorted(reqs)],
            "inputs": cwl_inputs,
            "outputs": cwl_outputs,
            "steps": (
                {
                    k: (v | {"run": str(v["run"]).removeprefix("_tools/")}) if not is_root else v
                    for k, v in steps.items()
                }
            ),
        }
        if is_root:
            root_name = f"{sanitize_ident(wf.name)}.cwl"
            self._files[root_name] = _dump_cwl(doc)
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
        oref = lower_expr(over, f"{step_hint}_over", cur_env, cur_refs)
        assert isinstance(oref.typ, types.ListT)
        elem_t = oref.typ.elem
        osrc = self._materialize(oref, f"{step_hint}_over_m", steps)

        fvs = sorted((self._expr_free_vars(body) - {binder}) & set(cur_env))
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

    def _wrap_pass(
        self,
        step_hint: str,
        ref: _BindingRef,
        cur_refs: Mapping[str, _BindingRef],
        after_deps: tuple[str, ...],
        steps: dict[str, dict[str, Any]],
    ) -> _BindingRef:
        src = self._materialize(ref, f"{step_hint}_pass_m", steps)
        tpath = self._expr_tool(f"pass_{step_hint}", {"v": ref.typ}, ref.typ, "return {result: inputs.v};")
        sid = self._add_step(steps, step_hint, tpath, {"v": src}, ["result"], after_deps, cur_refs)
        return _BindingRef(ref.typ, source=f"{sid}/result")

    def _emit_pick(
        self, steps: dict[str, dict[str, Any]], hint: str, sources: list[str], res_t: types.Type
    ) -> str:
        psid = self._fresh(f"{hint}_pick")
        if res_t == types.UNIT:
            pick_t = self._expr_tool(f"pick_{hint}", {"v": types.ListT(types.ANY)},
                                     types.UNIT, "return {result: null};")
            steps[psid] = {
                "run": pick_t,
                "in": {"v": {"source": sources, "pickValue": "all_non_null"}},
                "out": ["result"],
            }
            return psid
        if isinstance(res_t, types.SumT) and types.is_opt(res_t):
            inner_t = res_t.arms["Some"]
            pick_t = self._expr_tool(
                f"pick_{hint}",
                {"v": types.ListT(inner_t)},
                res_t,
                "return {result: inputs.v.length > 0 ? inputs.v[0] : null};",
            )
            steps[psid] = {
                "run": pick_t,
                "in": {"v": {"source": sources, "pickValue": "all_non_null"}},
                "out": ["result"],
            }
            return psid
        pick_t = self._expr_tool(f"pick_{hint}", {"v": res_t}, res_t, "return {result: inputs.v};")
        steps[psid] = {
            "run": pick_t,
            "in": {"v": {"source": sources, "pickValue": "first_non_null"}},
            "out": ["result"],
        }
        return psid

    def _materialize(self, ref: _BindingRef, hint: str, steps: dict[str, dict[str, Any]]) -> str:
        if ref.source is not None:
            return ref.source
        assert ref.step_ports is not None and isinstance(ref.typ, types.RecordT)
        if not ref.typ.items:
            tpath = self._expr_tool(f"unit_{hint}", {}, types.UNIT, "return {result: null};")
            sid = self._add_step(steps, hint, tpath, {}, ["result"], (), {})
            return f"{sid}/result"
        in_t = dict(ref.typ.items)
        in_s = dict(ref.step_ports)
        fjs = ", ".join(f"{json.dumps(k)}: inputs[{json.dumps(k)}]" for k in in_t)
        tpath = self._expr_tool(f"pack_{hint}", in_t, ref.typ, f"return {{result: {{{fjs}}}}};")
        sid = self._add_step(steps, hint, tpath, in_s, ["result"], (), {})
        return f"{sid}/result"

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

    @classmethod
    def _expr_free_vars(cls, expr: abt.Expr) -> set[str]:
        match expr:
            case abt.Var(name):
                return {name}
            case abt.Lit():
                return set()
            case abt.RecordExpr(f_exprs):
                return {v for _, e in f_exprs for v in cls._expr_free_vars(e)}
            case abt.FieldExpr(e, _) | abt.WidenExpr(e, _) | abt.BoxExpr(e) | abt.UnboxExpr(e, _) | abt.TolerateExpr(_, e) | abt.FlattenExpr(e) | abt.GroupByExpr(e, _):
                return cls._expr_free_vars(e)
            case abt.ListExpr(items, _) | abt.ZipExpr(items) | abt.ProductExpr(items):
                return {v for e in items for v in cls._expr_free_vars(e)}
            case abt.InjExpr(_, e, _):
                return cls._expr_free_vars(e)
            case abt.CallExpr(_, args):
                return {v for _, e in args for v in cls._expr_free_vars(e)}
            case abt.CaseExpr(scrut, arms):
                out = cls._expr_free_vars(scrut)
                for a in arms:
                    out |= cls._expr_free_vars(a.body) - {a.binder}
                return out
            case abt.GuardExpr(pred, body):
                return _PredJs.free_vars(pred) | cls._expr_free_vars(body)
            case abt.ChooseExpr(branches, default):
                out = cls._expr_free_vars(default)
                for br in branches:
                    out |= _PredJs.free_vars(br.pred) | cls._expr_free_vars(br.body)
                return out
            case abt.AfterExpr(deps, body):
                return set(deps) | cls._expr_free_vars(body)
            case abt.MapExpr(binder, body, over):
                return cls._expr_free_vars(over) | (cls._expr_free_vars(body) - {binder})
            case abt.JoinExpr(l, r, _, _):
                return cls._expr_free_vars(l) | cls._expr_free_vars(r)
            case abt.LoopExpr(init, _, binder, until, body):
                return cls._expr_free_vars(init) | ((_PredJs.free_vars(until) | cls._expr_free_vars(body)) - {binder})
            case _:
                assert_never(expr)


class CwlBackdoor:
    """CWL v1.2 back door enforcing injectivity and closed capability checks."""

    target: str = "cwl"

    def check_type(self, typ: types.Type) -> tuple[diagnostics.Diagnostic, ...]:
        """Check representation injectivity of `typ` on CWL v1.2."""
        return _CwlCodec.check_type(typ)

    @staticmethod
    def _opaque_needs_pack(payload: Mapping[str, Any]) -> bool:
        if payload.get("is_workflow"):
            return True
        raw_text = payload.get("text")
        if not isinstance(raw_text, str):
            return False
        if "$include" not in raw_text and "$import" not in raw_text:
            return False
        try:
            parsed = YAML(typ="safe").load(raw_text)
        except Exception:  # noqa: BLE001 — already validated at import
            return True
        stack: list[Any] = [parsed]
        while stack:
            node = stack.pop()
            if isinstance(node, Mapping):
                if "$include" in node or "$import" in node:
                    return True
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)
        return False

    def _audit_task(
        self,
        task: abt.Task,
        origin: object | None,
        diags: list[diagnostics.Diagnostic],
        packed: dict[str, str],
    ) -> None:
        match task:
            case abt.OpaqueTask(name, dialect, payload, inputs, outputs):
                if dialect != "cwl":
                    diags.append(
                        _diag(
                            diagnostics.Code.E301,
                            f"Opaque({dialect!r}) task {name!r} cannot run on CWL target",
                            f"Run with `--target {dialect}` or rewrite {name!r} as a neutral 0.2.0 `.wic` tool.",
                            origin,
                        )
                    )
                elif not (isinstance(payload, Mapping) and "text" in payload):
                    diags.append(
                        _diag(
                            diagnostics.Code.E303,
                            f"Opaque('cwl') task {name!r} missing verbatim CWL payload",
                            "Import CWL tool via CwlImporter.",
                            origin,
                        )
                    )
                elif self._opaque_needs_pack(payload):
                    raw_path = payload.get("path")
                    if sys.platform == "win32" or not isinstance(raw_path, str) or not shutil.which("cwltool"):
                        diags.append(
                            _diag(
                                diagnostics.Code.E303,
                                f"Opaque('cwl') {name!r} uses relative $include/$import/run references and requires cwltool --pack",
                                "Install `cwltool` on PATH (POSIX) or pre-pack the CWL file.",
                                origin,
                            )
                        )
                    elif raw_path not in packed:
                        try:
                            packed[raw_path] = subprocess.run(
                                ["cwltool", "--pack", raw_path],
                                check=True,
                                capture_output=True,
                                text=True,
                            ).stdout
                        except subprocess.CalledProcessError as exc:
                            diags.append(
                                diagnostics.Diagnostic(
                                    diagnostics.Severity.ERROR,
                                    diagnostics.Code.E303,
                                    f"Failed to pack Opaque('cwl') {name!r} with `cwltool --pack`",
                                    fix="Check relative $include/$import/run paths in the CWL file.",
                                    span=origin if isinstance(origin, diagnostics.SourceSpan) else None,
                                    upstream=(exc.stderr or exc.stdout or str(exc)).strip(),
                                    target="cwl",
                                )
                            )
                for p in inputs:
                    diags.extend(_CwlCodec.check_type(p.typ, origin))
                    if p.default is not None:
                        self._audit_val(p.default, origin, diags)
                for o in outputs:
                    diags.extend(_CwlCodec.check_type(o.typ, origin))
            case abt.CodeTask(name):
                diags.append(
                    _diag(
                        diagnostics.Code.E302,
                        f"Reserved 0.9.0 CodeTask {name!r} unsupported in 0.8.0",
                        "Use Exec or Script task in 0.8.0.",
                        origin,
                    )
                )
            case abt.ExecTask(tname, inputs, outputs) | abt.ScriptTask(tname, inputs, outputs):
                for p in inputs:
                    diags.extend(_CwlCodec.check_type(p.typ, origin))
                    if p.default is not None:
                        self._audit_val(p.default, origin, diags)
                for o in outputs:
                    diags.extend(_CwlCodec.check_type(o.typ, origin))
                    if o.capture is None:
                        diags.append(
                            _diag(
                                diagnostics.Code.E303,
                                f"Task {tname!r} output {o.name!r} has no capture specification",
                                "Declare a capture (stdout, stderr, path, glob, or text_of) on every Exec/Script output.",
                                origin,
                            )
                        )
            case _:
                assert_never(task)

    def _audit_val(self, val: abt.Val, origin: object | None, diags: list[diagnostics.Diagnostic]) -> None:
        match val:
            case abt.IntVal(n):
                if not (-CWL_MAX_SAFE_INT <= n <= CWL_MAX_SAFE_INT):
                    diags.append(
                        _diag(
                            diagnostics.Code.E303,
                            f"Integer literal {n} exceeds CWL 53-bit IEEE-754 exact domain (±{CWL_MAX_SAFE_INT})",
                            "Use an integer within ±(2^53 - 1) or compile to a 64-bit target.",
                            origin,
                        )
                    )
            case abt.ListVal(items):
                for it in items:
                    self._audit_val(it, origin, diags)
            case abt.MapVal(items) | abt.RecordVal(items):
                for _, v in items:
                    self._audit_val(v, origin, diags)
            case abt.InjVal(_, payload) | abt.DynVal(payload):
                self._audit_val(payload, origin, diags)
            case _:
                return

    def _audit_pred(self, pred: abt.Pred, origin: object | None, diags: list[diagnostics.Diagnostic]) -> None:
        match pred:
            case abt.PLit(val):
                self._audit_val(val, origin, diags)
            case abt.PVar():
                return
            case abt.PField(t, _) | abt.PIsTag(t, _) | abt.PNot(t):
                self._audit_pred(t, origin, diags)
            case abt.PIndex(a, b) | abt.PAnd(a, b) | abt.POr(a, b) | abt.PCmp(_, a, b) | abt.PArith(_, a, b):
                self._audit_pred(a, origin, diags)
                self._audit_pred(b, origin, diags)
            case abt.PMath(_, args):
                for a in args:
                    self._audit_pred(a, origin, diags)
            case _:
                assert_never(pred)

    @staticmethod
    def _is_zero_out_opaque(expr: abt.Expr) -> bool:
        while isinstance(expr, (abt.AfterExpr, abt.WidenExpr, abt.BoxExpr)):
            expr = expr.body if isinstance(expr, abt.AfterExpr) else expr.expr
        return isinstance(expr, abt.CallExpr) and isinstance(expr.target, abt.OpaqueTask) and not expr.target.outputs

    def _audit_expr(
        self,
        expr: abt.Expr,
        env: Mapping[str, types.Type],
        origin: object | None,
        diags: list[diagnostics.Diagnostic],
        packed: dict[str, str],
        zero_out_opaque: frozenset[str],
    ) -> None:
        et, _ = statics.check_expr(env, expr, origin)
        if et is not None:
            diags.extend(_CwlCodec.check_type(et, origin))
        match expr:
            case abt.Var():
                return
            case abt.Lit(val, of):
                self._audit_val(val, origin, diags)
                if of is not None:
                    diags.extend(_CwlCodec.check_type(of, origin))
            case abt.RecordExpr(f_exprs):
                for _, e in f_exprs:
                    self._audit_expr(e, env, origin, diags, packed, zero_out_opaque)
            case abt.FieldExpr(e, _) | abt.BoxExpr(e) | abt.FlattenExpr(e) | abt.GroupByExpr(e, _):
                self._audit_expr(e, env, origin, diags, packed, zero_out_opaque)
            case abt.WidenExpr(e, to_t) | abt.UnboxExpr(e, to_t):
                diags.extend(_CwlCodec.check_type(to_t, origin))
                self._audit_expr(e, env, origin, diags, packed, zero_out_opaque)
            case abt.ListExpr(items, elem_t):
                diags.extend(_CwlCodec.check_type(elem_t, origin))
                for it in items:
                    self._audit_expr(it, env, origin, diags, packed, zero_out_opaque)
            case abt.InjExpr(_, e, as_t):
                diags.extend(_CwlCodec.check_type(as_t, origin))
                self._audit_expr(e, env, origin, diags, packed, zero_out_opaque)
            case abt.CallExpr(target, args):
                if isinstance(target, abt.Workflow):
                    self._audit_workflow(target, diags, packed)
                else:
                    self._audit_task(target, origin, diags, packed)
                for _, ae in args:
                    self._audit_expr(ae, env, origin, diags, packed, zero_out_opaque)
            case abt.CaseExpr(scrut, arms):
                self._audit_expr(scrut, env, origin, diags, packed, zero_out_opaque)
                st, _ = statics.check_expr(env, scrut, origin)
                arm_types = st.arms if isinstance(st, types.SumT) else {}
                for arm in arms:
                    sub_env = dict(env) | ({arm.binder: arm_types[arm.label]} if arm.label in arm_types else {})
                    self._audit_expr(arm.body, sub_env, origin, diags, packed, zero_out_opaque)
            case abt.GuardExpr(pred, body):
                self._audit_pred(pred, origin, diags)
                self._audit_expr(body, env, origin, diags, packed, zero_out_opaque)
            case abt.AfterExpr(deps, body):
                for dep in deps:
                    if dep in zero_out_opaque:
                        diags.append(
                            _diag(
                                diagnostics.Code.E303,
                                f"CWL cannot order a step `after:` 0-output opaque CWL step {dep!r}",
                                "Declare an output port on the opaque CWL tool or compile to Nextflow.",
                                origin,
                            )
                        )
                self._audit_expr(body, env, origin, diags, packed, zero_out_opaque)
            case abt.ChooseExpr(branches, default):
                for br in branches:
                    self._audit_pred(br.pred, origin, diags)
                    self._audit_expr(br.body, env, origin, diags, packed, zero_out_opaque)
                self._audit_expr(default, env, origin, diags, packed, zero_out_opaque)
            case abt.TolerateExpr(_, body):
                if not (isinstance(body, abt.CallExpr) and isinstance(body.target, (abt.ExecTask, abt.ScriptTask))):
                    diags.append(
                        _diag(
                            diagnostics.Code.E303,
                            "CWL back door supports `tolerate` on portable ExecTask/ScriptTask calls only",
                            "Apply `on_failure: tolerate` directly to a portable leaf tool step.",
                            origin,
                        )
                    )
                else:
                    self._audit_expr(body, env, origin, diags, packed, zero_out_opaque)
            case abt.MapExpr(binder, body, over):
                self._audit_expr(over, env, origin, diags, packed, zero_out_opaque)
                ot, _ = statics.check_expr(env, over, origin)
                sub_env = dict(env) | ({binder: ot.elem} if isinstance(ot, types.ListT) else {})
                self._audit_expr(body, sub_env, origin, diags, packed, zero_out_opaque)
            case abt.ZipExpr(lists) | abt.ProductExpr(lists):
                for le in lists:
                    self._audit_expr(le, env, origin, diags, packed, zero_out_opaque)
            case abt.JoinExpr(l, r, _, _):
                self._audit_expr(l, env, origin, diags, packed, zero_out_opaque)
                self._audit_expr(r, env, origin, diags, packed, zero_out_opaque)
            case abt.LoopExpr():
                diags.append(
                    _diag(
                        diagnostics.Code.E302,
                        "Reserved 0.9.0 `loop` construct unsupported in 0.8.0",
                        "Unroll bounded iterations or use `map` in 0.8.0.",
                        origin,
                    )
                )
            case _:
                assert_never(expr)

    def _audit_workflow(
        self, wf: abt.Workflow, diags: list[diagnostics.Diagnostic], packed: dict[str, str]
    ) -> None:
        cur_env: dict[str, types.Type] = {}
        zero_out_opaque: set[str] = set()
        for p in wf.inputs:
            cur_env[p.name] = p.typ
            diags.extend(_CwlCodec.check_type(p.typ))
            if p.default is not None:
                self._audit_val(p.default, None, diags)
        for b in wf.bindings:
            self._audit_expr(b.expr, cur_env, b.meta.origin, diags, packed, frozenset(zero_out_opaque))
            bt, _ = statics.check_expr(cur_env, b.expr, b.meta.origin)
            if bt is not None:
                cur_env[b.var] = bt
            if self._is_zero_out_opaque(b.expr):
                zero_out_opaque.add(b.var)
        for _, oe in wf.outputs:
            self._audit_expr(oe, cur_env, None, diags, packed, frozenset(zero_out_opaque))

    def compile(self, workflow: abt.Workflow) -> TargetReport:
        """Audit injectivity & capabilities, then emit multi-file standard CWL v1.2."""
        diags: list[diagnostics.Diagnostic] = []
        packed: dict[str, str] = {}
        self._audit_workflow(workflow, diags, packed)
        if diags:
            return Refused(tuple(diags))
        files: dict[str, str] = {}
        root_file = _CwlLowering(files, packed).emit_workflow(workflow, is_root=True)
        return Lowered(Artifact("cwl", root_file, files))
