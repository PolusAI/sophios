"""Nextflow 64-bit value codecs, representation injectivity, and Groovy v2 runtime loader."""
from collections.abc import Mapping
import hashlib
from importlib import resources
import json
import math
from pathlib import Path, PurePosixPath
from typing import Any, assert_never

from sophios import diagnostics
from sophios.kernel import abt, types

__all__ = [
    "GROOVY_RUNTIME_HELPERS",
    "NF_MAX_SAFE_INT",
    "NfIntOverflowError",
    "check_nf_service_type",
    "check_nf_type",
    "decode_nextflow",
    "dumps_nextflow_params",
    "dyn_payload_type",
    "encode_nextflow",
    "nf_diag",
    "type_spec",
]

NF_MAX_SAFE_INT: int = (1 << 63) - 1
GROOVY_RUNTIME_HELPERS: str = (
    resources.files(__package__).joinpath("runtime.groovy").read_text(encoding="utf-8").rstrip()
)


def nf_diag(
    code: diagnostics.Code, msg: str, fix: str, origin: object | None = None
) -> diagnostics.Diagnostic:
    """Build a Stage 3 / Stage 5 Diagnostic tagged with `target='nextflow'`."""
    span = origin if isinstance(origin, diagnostics.SourceSpan) else None
    return diagnostics.Diagnostic(diagnostics.Severity.ERROR, code, msg, fix=fix, span=span, target="nextflow")


class NfIntOverflowError(ValueError):
    """Raised when a wire integer exceeds Nextflow's signed 64-bit Long domain (Stage 5 E504)."""

    def __init__(self, value: int) -> None:
        super().__init__("INT_OVERFLOW")
        self.value = value
        self.diagnostic = nf_diag(
            diagnostics.Code.E504,
            f"Integer {value} exceeds Nextflow 64-bit signed Long domain (±{NF_MAX_SAFE_INT})",
            "Use an integer within ±(2^63 - 1).",
        )


def check_safe_nf_int(value: int) -> None:
    """Raise `NfIntOverflowError` if `value` is outside `±NF_MAX_SAFE_INT`."""
    if isinstance(value, bool) or not (-NF_MAX_SAFE_INT <= value <= NF_MAX_SAFE_INT):
        raise NfIntOverflowError(value)


def check_nf_type(typ: types.Type, origin: object | None = None) -> tuple[diagnostics.Diagnostic, ...]:
    """Verify Nextflow representation injectivity for `typ` (all Kernel types are injective via tagged sums)."""
    _ = (typ, origin)
    return ()


def check_nf_service_type(typ: types.Type, origin: object | None = None) -> tuple[diagnostics.Diagnostic, ...]:
    """Verify representation injectivity for `compile_service` flat parameter encoding."""
    match typ:
        case types.BoolT() | types.IntT() | types.FloatT() | types.StringT() | types.AnyT():
            return ()
        case types.FileT(_, _, comps):
            if comps:
                return (
                    nf_diag(
                        diagnostics.Code.E303,
                        f"Nextflow service mode does not support File companions: {typ}",
                        "Use standard `compile()` or stage companion files inside a Directory.",
                        origin,
                    ),
                )
            return ()
        case types.DirT(_, of):
            return check_nf_service_type(of, origin) if of is not None else ()
        case types.ListT(elem) | types.MapT(elem):
            return check_nf_service_type(elem, origin)
        case types.RecordT(items):
            out: list[diagnostics.Diagnostic] = []
            for _, ft in items:
                out.extend(check_nf_service_type(ft, origin))
            return tuple(out)
        case types.SumT(items) as st:
            if types.is_opt(st):
                inner = st.arms["Some"]
                if isinstance(inner, types.SumT) and not types.is_enum(inner):
                    return (
                        nf_diag(
                            diagnostics.Code.E303,
                            f"Non-injective nested Sum inside Opt in Nextflow service mode: {typ}",
                            "Use standard `compile()` for `Opt(Opt(...))` / `Opt(Sum(...))` or wrap the inner Sum in a Record.",
                            origin,
                        ),
                    )
                return check_nf_service_type(inner, origin)
            out = []
            for _, at in items:
                out.extend(check_nf_service_type(at, origin))
            return tuple(out)
        case _:
            assert_never(typ)


def dumps_nextflow_params(params: Mapping[str, Any]) -> str:
    """Serialize Nextflow `-params-file` JSON escaping `$` as `\\u0024` so Nextflow skips variable substitution."""
    raw = json.dumps(dict(params), indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return raw.replace("$", "\\u0024") + "\n"


def dyn_payload_type(val: abt.Val) -> types.Type:
    """Synthesize a self-describing wire `Type` for any `Val` (including empty collections and sums)."""
    match val:
        case abt.BoolVal():
            return types.BOOL
        case abt.IntVal():
            return types.INT
        case abt.FloatVal():
            return types.FLOAT
        case abt.StringVal():
            return types.STRING
        case abt.FileVal(_, _, _, fmt, enc, comps):
            return types.FileT(fmt, enc, frozenset(sfx for sfx, _ in comps))
        case abt.DirVal(_, _, fmt):
            return types.DirT(fmt)
        case abt.ListVal(items):
            if not items:
                return types.ListT(types.ANY)
            elem_ts = [dyn_payload_type(it) for it in items]
            return types.ListT(elem_ts[0] if all(t == elem_ts[0] for t in elem_ts[1:]) else types.ANY)
        case abt.MapVal(items):
            if not items:
                return types.MapT(types.ANY)
            val_ts = [dyn_payload_type(v) for _, v in items]
            return types.MapT(val_ts[0] if all(t == val_ts[0] for t in val_ts[1:]) else types.ANY)
        case abt.RecordVal(items):
            return types.RecordT({k: dyn_payload_type(v) for k, v in items})
        case abt.InjVal(lbl, payload):
            return types.SumT({lbl: dyn_payload_type(payload)})
        case abt.DynVal():
            return types.ANY
        case _:
            assert_never(val)


def type_spec(typ: types.Type) -> dict[str, Any]:
    """Serialize `typ` into a compact JSON-compatible descriptor for Groovy runtime checks."""
    match typ:
        case types.BoolT():
            return {"k": "Bool"}
        case types.IntT():
            return {"k": "Int"}
        case types.FloatT():
            return {"k": "Float"}
        case types.StringT():
            return {"k": "String"}
        case types.AnyT():
            return {"k": "Any"}
        case types.FileT(fmt, enc, comps):
            return {"k": "File", "fmt": fmt, "enc": enc, "comps": sorted(comps)}
        case types.DirT(fmt, of):
            return {"k": "Dir", "fmt": fmt, "of": type_spec(of) if of is not None else None}
        case types.ListT(elem):
            return {"k": "List", "elem": type_spec(elem)}
        case types.MapT(val_t):
            return {"k": "Map", "val": type_spec(val_t)}
        case types.RecordT(items):
            return {"k": "Record", "fields": {fn: type_spec(ft) for fn, ft in items}}
        case types.SumT(items):
            return {"k": "Sum", "arms": {lbl: type_spec(at) for lbl, at in items}}
        case _:
            assert_never(typ)


def encode_nextflow(val: abt.Val, typ: types.Type, *, service: bool = False) -> Any:
    """Encode a Kernel `Val` into a JSON-compatible Nextflow parameter value."""
    match (val, typ):
        case (abt.BoolVal(b), types.BoolT()):
            return b
        case (abt.IntVal(n), types.IntT()):
            check_safe_nf_int(n)
            return n
        case (abt.FloatVal(f), types.FloatT()):
            if f == 0.0 and math.copysign(1.0, f) < 0.0:
                return "-0.0"
            return f
        case (abt.StringVal(s), types.StringT()):
            return s
        case (abt.FileVal(loc, basename, _, fmt, enc, comps), types.FileT()):
            if service:
                return {"class": "File", "path": loc}
            fobj: dict[str, Any] = {
                "class": "File",
                "path": loc,
                "basename": basename or PurePosixPath(loc).name,
            }
            if fmt is not None:
                fobj["format"] = fmt
            if enc is not None:
                fobj["encoding"] = enc
            if comps:
                fobj["companions"] = [
                    [sfx, encode_nextflow(cf, types.FileT(cf.fmt, cf.enc))] for sfx, cf in comps
                ]
            return fobj
        case (abt.DirVal(loc, _, fmt), types.DirT()):
            if service:
                return {"class": "Directory", "path": loc}
            dobj: dict[str, Any] = {
                "class": "Directory",
                "path": loc,
                "basename": PurePosixPath(loc.rstrip("/")).name or Path(loc).name,
            }
            if fmt is not None:
                dobj["format"] = fmt
            return dobj
        case (abt.ListVal(items), types.ListT(elem)):
            return [encode_nextflow(it, elem, service=service) for it in items]
        case (abt.MapVal(items), types.MapT(val_t)):
            return {
                "__kind__": "Map",
                "entries": {k: encode_nextflow(v, val_t, service=service) for k, v in items},
            }
        case (abt.RecordVal(items), types.RecordT(t_items)):
            t_map = dict(t_items)
            return {k: encode_nextflow(v, t_map[k], service=service) for k, v in items}
        case (abt.InjVal(lbl, payload), types.SumT() as st):
            if service and types.is_opt(st):
                return None if lbl == "Null" else encode_nextflow(payload, st.arms["Some"], service=True)
            if service and types.is_enum(st):
                return lbl
            return {"__tag__": lbl, "__val__": encode_nextflow(payload, st.arms[lbl], service=service)}
        case (abt.DynVal(payload), types.AnyT()):
            pt = dyn_payload_type(payload)
            return {"__kind__": "Dyn", "spec": type_spec(pt), "__val__": encode_nextflow(payload, pt)}
        case _:
            raise ValueError(f"Value {val!r} does not match expected type {typ!r}")


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""


def _scan_dir_entries(root: Path) -> tuple[tuple[str, str | None], ...]:
    if not root.is_dir():
        return ()
    entries: list[tuple[str, str | None]] = []
    for child in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        rel = child.relative_to(root).as_posix()
        if child.is_dir():
            entries.append((rel, None))
        elif child.is_file():
            entries.append((rel, _sha256_file(child)))
    return tuple(sorted(entries, key=lambda pair: pair[0]))


def _decode_file_obj(raw: Any, typ: types.FileT) -> abt.FileVal:
    if isinstance(raw, str):
        p = Path(raw)
        return abt.FileVal(str(p), p.name, _sha256_file(p), typ.fmt, typ.enc)
    if not isinstance(raw, Mapping):
        raise ValueError(f"Expected File mapping, got {raw!r}")
    loc = str(raw["path"])
    p = Path(loc)
    bname = str(raw.get("basename") or p.name)
    fmt = str(raw["format"]) if isinstance(raw.get("format"), str) else typ.fmt
    enc_raw = raw.get("encoding")
    enc = enc_raw if enc_raw in types.VALID_ENCODINGS else typ.enc
    comps_list: list[tuple[str, abt.FileVal]] = []
    raw_comps = raw.get("companions")
    if isinstance(raw_comps, list):
        for pair in raw_comps:
            if isinstance(pair, list) and len(pair) == 2:
                comps_list.append((str(pair[0]), _decode_file_obj(pair[1], types.FileT())))
    elif typ.companions:
        for sfx in sorted(typ.companions):
            cp = p.parent / f"{p.name}{sfx}"
            if cp.exists():
                comps_list.append((sfx, abt.FileVal(str(cp), cp.name, _sha256_file(cp))))
    return abt.FileVal(loc, bname, _sha256_file(p), fmt, enc, tuple(comps_list))


def _decode_dir_obj(raw: Any, typ: types.DirT) -> abt.DirVal:
    loc = raw if isinstance(raw, str) else str(raw["path"])
    fmt = (
        str(raw["format"])
        if isinstance(raw, Mapping) and isinstance(raw.get("format"), str)
        else typ.fmt
    )
    return abt.DirVal(loc, _scan_dir_entries(Path(loc)), fmt)


def decode_nextflow(raw: Any, typ: types.Type) -> abt.Val:
    """Decode a Nextflow JSON output value into an observable Kernel `Val`."""
    match typ:
        case types.BoolT():
            if not isinstance(raw, bool):
                raise ValueError(f"Expected bool, got {raw!r}")
            return abt.BoolVal(raw)
        case types.IntT():
            if isinstance(raw, bool) or not isinstance(raw, int):
                raise ValueError(f"Expected int, got {raw!r}")
            check_safe_nf_int(raw)
            return abt.IntVal(raw)
        case types.FloatT():
            if isinstance(raw, str):
                return abt.FloatVal(float(raw))
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise ValueError(f"Expected float, got {raw!r}")
            return abt.FloatVal(float(raw))
        case types.StringT():
            if not isinstance(raw, str):
                raise ValueError(f"Expected str, got {raw!r}")
            return abt.StringVal(raw)
        case types.FileT() as ft:
            return _decode_file_obj(raw, ft)
        case types.DirT() as dt:
            return _decode_dir_obj(raw, dt)
        case types.ListT(elem):
            if not isinstance(raw, list):
                raise ValueError(f"Expected list, got {raw!r}")
            return abt.ListVal(tuple(decode_nextflow(it, elem) for it in raw))
        case types.MapT(val_t):
            entries = raw["entries"] if isinstance(raw, Mapping) and raw.get("__kind__") == "Map" else raw
            if not isinstance(entries, Mapping):
                raise ValueError(f"Expected map, got {raw!r}")
            return abt.MapVal({str(k): decode_nextflow(v, val_t) for k, v in entries.items()})
        case types.RecordT(items):
            if not items:
                return abt.UNIT_VAL
            fields_raw = raw["fields"] if isinstance(raw, Mapping) and raw.get("__kind__") == "Record" else raw
            if not isinstance(fields_raw, Mapping):
                raise ValueError(f"Expected record mapping, got {raw!r}")
            return abt.RecordVal({fn: decode_nextflow(fields_raw[fn], ft) for fn, ft in items})
        case types.SumT() as st:
            if isinstance(raw, Mapping) and "__tag__" in raw and str(raw["__tag__"]) in st.arms:
                lbl = str(raw["__tag__"])
                return abt.InjVal(lbl, decode_nextflow(raw.get("__val__"), st.arms[lbl]))
            if types.is_opt(st):
                if raw is None:
                    return abt.InjVal("Null", abt.UNIT_VAL)
                return abt.InjVal("Some", decode_nextflow(raw, st.arms["Some"]))
            if types.is_enum(st) and isinstance(raw, str) and raw in st.arms:
                return abt.InjVal(raw, abt.UNIT_VAL)
            raise ValueError(f"Expected tagged Sum value for {typ}, got {raw!r}")
        case types.AnyT():
            if isinstance(raw, Mapping) and raw.get("__kind__") == "Dyn":
                return abt.DynVal(_decode_from_spec(raw["__val__"], raw["spec"]))
            return abt.DynVal(_decode_untyped_any(raw))
        case _:
            assert_never(typ)


def _decode_from_spec(raw: Any, spec: Mapping[str, Any]) -> abt.Val:
    kind = spec["k"]
    if kind == "Any":
        return decode_nextflow(raw, types.ANY)
    if kind == "Bool":
        return decode_nextflow(raw, types.BOOL)
    if kind == "Int":
        return decode_nextflow(raw, types.INT)
    if kind == "Float":
        return decode_nextflow(raw, types.FLOAT)
    if kind == "String":
        return decode_nextflow(raw, types.STRING)
    if kind == "File":
        return _decode_file_obj(
            raw, types.FileT(spec.get("fmt"), spec.get("enc"), frozenset(spec.get("comps", ())))
        )
    if kind == "Dir":
        return _decode_dir_obj(raw, types.DirT(spec.get("fmt")))
    if kind == "List":
        return abt.ListVal(tuple(_decode_from_spec(x, spec["elem"]) for x in raw))
    if kind == "Map":
        entries = raw["entries"] if isinstance(raw, Mapping) and raw.get("__kind__") == "Map" else raw
        return abt.MapVal({str(k): _decode_from_spec(v, spec["val"]) for k, v in entries.items()})
    if kind == "Record":
        fspec: Mapping[str, Any] = spec["fields"]
        if not fspec:
            return abt.UNIT_VAL
        fraw = raw["fields"] if isinstance(raw, Mapping) and raw.get("__kind__") == "Record" else raw
        return abt.RecordVal({k: _decode_from_spec(fraw[k], vs) for k, vs in fspec.items()})
    if kind == "Sum":
        lbl = str(raw["__tag__"])
        return abt.InjVal(lbl, _decode_from_spec(raw["__val__"], spec["arms"][lbl]))
    return _decode_untyped_any(raw)


def _decode_untyped_any(raw: Any) -> abt.Val:
    if isinstance(raw, bool):
        return abt.BoolVal(raw)
    if isinstance(raw, int):
        check_safe_nf_int(raw)
        return abt.IntVal(raw)
    if isinstance(raw, float):
        return abt.FloatVal(raw)
    if isinstance(raw, str):
        return abt.StringVal(raw)
    if isinstance(raw, list):
        return abt.ListVal(tuple(_decode_untyped_any(x) for x in raw))
    if isinstance(raw, Mapping):
        if raw.get("__kind__") == "Dyn":
            return decode_nextflow(raw, types.ANY)
        if raw.get("class") == "File" or raw.get("__kind__") == "File":
            return _decode_file_obj(raw, types.FileT())
        if raw.get("class") == "Directory" or raw.get("__kind__") == "Directory":
            return _decode_dir_obj(raw, types.DirT())
        if raw.get("__kind__") == "Map":
            return abt.MapVal({str(k): _decode_untyped_any(v) for k, v in raw["entries"].items()})
        if raw.get("__kind__") == "Record":
            return abt.RecordVal({str(k): _decode_untyped_any(v) for k, v in raw["fields"].items()})
        return abt.RecordVal({str(k): _decode_untyped_any(v) for k, v in raw.items()})
    return abt.UNIT_VAL
