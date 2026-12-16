"""CWL v1.2 representation injectivity, type rendering, YAML serialization, and 53-bit exact value codecs."""
from collections.abc import Mapping
import dataclasses
import io
import json
from pathlib import Path
import re
from typing import Any, assert_never
from ruamel.yaml import YAML

from sophios import diagnostics
from sophios.doors.protocols import (
    file_uri_to_path,
    sanitize_ident,
    scan_dir_entries,
    sha256_file,
    target_diag,
)
from sophios.kernel import abt, types

__all__ = [
    "CWL_MAX_SAFE_INT",
    "CwlIntOverflowError",
    "EdamCodec",
    "check_cwl_type",
    "cwl_diag",
    "decode_cwl",
    "dump_cwl",
    "encode_cwl",
    "load_cwl_yaml",
    "parse_cwl_main_doc",
    "read_cwl_file",
    "to_cwl_type",
    "wire_kind",
    "wire_test_js",
]

CWL_MAX_SAFE_INT: int = (1 << 53) - 1


class EdamCodec:
    """Bidirectional mapping between EDAM IRIs and Sophios slash format paths (confined to doors/cwl)."""

    _EDAM_TO_FMT: dict[str, str] = {
        "https://edamontology.org/format_1930": "bio/fastq",
        "https://edamontology.org/format_1929": "bio/fasta",
        "https://edamontology.org/format_2572": "bio/bam",
        "https://edamontology.org/format_2573": "bio/sam",
        "https://edamontology.org/format_3462": "bio/cram",
        "https://edamontology.org/format_3016": "bio/vcf",
        "https://edamontology.org/format_1476": "chem/pdb",
        "https://edamontology.org/format_3814": "chem/sdf",
        "https://edamontology.org/format_3816": "chem/mol2",
        "https://edamontology.org/format_3591": "image/tiff",
        "https://edamontology.org/format_3727": "image/tiff/ome",
        "https://edamontology.org/format_3603": "image/png",
        "https://edamontology.org/format_3752": "data/csv",
        "https://edamontology.org/format_3475": "data/tsv",
        "https://edamontology.org/format_3464": "data/json",
        "https://edamontology.org/format_2331": "report/html",
        "https://edamontology.org/format_2330": "text/plain",
    }
    _FMT_TO_EDAM: dict[str, str] = {v: k for k, v in _EDAM_TO_FMT.items()}
    _EDAM_RE = re.compile(r"^(?:https?://edamontology\.org/|edam:)(format_\d+)$")

    @classmethod
    def to_fmt(cls, raw: Any) -> str | None:
        """Convert a single CWL `format` IRI (or 1-element list) into a Sophios slash path, or None."""
        if isinstance(raw, list):
            raw = raw[0] if len(raw) == 1 else None
        if not isinstance(raw, str) or not raw:
            return None
        if raw in cls._EDAM_TO_FMT:
            return cls._EDAM_TO_FMT[raw]
        if (m := cls._EDAM_RE.match(raw)) is not None:
            full = f"https://edamontology.org/{m.group(1)}"
            return cls._EDAM_TO_FMT.get(full, f"edam/{m.group(1)}")
        return None

    @classmethod
    def to_fmts(cls, raw: Any) -> frozenset[str]:
        """Convert a CWL `format` IRI or list of IRIs into a Sophios format set."""
        if raw is None:
            return frozenset()
        items = raw if isinstance(raw, list) else [raw]
        parsed: list[str] = []
        for item in items:
            if (fmt := cls.to_fmt(item)) is None:
                return frozenset()
            parsed.append(fmt)
        return frozenset(parsed)

    @classmethod
    def to_edam(cls, fmt: str | None) -> str | None:
        """Convert a Sophios slash format path to an EDAM IRI when mapped, else None."""
        if not fmt:
            return None
        if fmt in cls._FMT_TO_EDAM:
            return cls._FMT_TO_EDAM[fmt]
        if fmt.startswith("edam/format_"):
            return f"https://edamontology.org/{fmt.removeprefix('edam/')}"
        return None


def cwl_diag(
    code: diagnostics.Code,
    msg: str,
    fix: str,
    origin: object | None = None,
    *,
    upstream: str | None = None,
) -> diagnostics.Diagnostic:
    """Build an ERROR Diagnostic tagged with `target='cwl'`."""
    return target_diag("cwl", code, msg, fix, origin, upstream=upstream)


class CwlIntOverflowError(ValueError):
    """Raised when a wire integer exceeds CWL's 53-bit IEEE-754 exact domain (Stage 5 E504)."""

    def __init__(self, value: int) -> None:
        super().__init__("INT_OVERFLOW")
        self.value = value
        self.diagnostic = cwl_diag(
            diagnostics.Code.E504,
            f"Integer {value} exceeds CWL 53-bit IEEE-754 exact domain (±{CWL_MAX_SAFE_INT})",
            "Use an integer within ±(2^53 - 1) or run on a 64-bit target.",
        )


def check_safe_cwl_int(value: int) -> None:
    """Raise `CwlIntOverflowError` if `value` is outside `±CWL_MAX_SAFE_INT`."""
    if isinstance(value, bool) or not (-CWL_MAX_SAFE_INT <= value <= CWL_MAX_SAFE_INT):
        raise CwlIntOverflowError(value)


def load_cwl_yaml(text: str) -> Any:
    """Read CWL YAML with the same YAML 1.2 scalar rules used by dump_cwl."""
    return YAML(typ="safe", pure=True).load(text)


def parse_cwl_main_doc(raw_text: str) -> Mapping[str, Any] | None:
    """Parse raw CWL YAML and return the root document (or `#main`/`Workflow` entry of `$graph`), or None."""
    try:
        parsed = load_cwl_yaml(raw_text)
    except Exception:  # noqa: BLE001 — callers already validated syntax
        return None
    if not isinstance(parsed, Mapping):
        return None
    if isinstance(graph := parsed.get("$graph"), list):
        for entry in graph:
            if isinstance(entry, Mapping) and (entry.get("id") == "#main" or entry.get("class") == "Workflow"):
                return entry
    return parsed


def dump_cwl(doc: Mapping[str, Any]) -> str:
    """Serialize a CWL document mapping to standard block-style YAML."""
    yml = YAML(typ="rt")
    yml.default_flow_style = False
    buf = io.StringIO()
    yml.dump(dict(doc), buf)
    return buf.getvalue()


def wire_kind(typ: types.Type) -> str | None:
    """Return the coarse CWL/JSON wire tag kind for `typ`, or `None` for `Any`."""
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


def wire_test_js(expr: str, typ: types.Type, _depth: int = 0) -> str:
    """Render a deep ES5-safe CWL JavaScript runtime check testing whether `expr` inhabits `typ`."""
    v = f"_v{_depth}"
    match typ:
        case types.BoolT():
            return f"(typeof ({expr}) === 'boolean')"
        case types.IntT():
            return f"(function({v}){{return typeof {v}==='number'&&isFinite({v})&&Math.floor({v})==={v};}})({expr})"
        case types.FloatT():
            return f"(function({v}){{return typeof {v}==='number'&&isFinite({v});}})({expr})"
        case types.StringT():
            return f"(typeof ({expr}) === 'string')"
        case types.FileT():
            return f"(function({v}){{return {v}!==null&&typeof {v}==='object'&&{v}['class']==='File';}})({expr})"
        case types.DirT():
            return f"(function({v}){{return {v}!==null&&typeof {v}==='object'&&{v}['class']==='Directory';}})({expr})"
        case types.ListT(elem):
            it = f"_e{_depth}"
            sub = wire_test_js(it, elem, _depth + 1)
            return f"(Array.isArray({expr})&&({expr}).every(function({it}){{return {sub};}}))"
        case types.MapT(val_t):
            k = f"_k{_depth}"
            o = f"_o{_depth}"
            sub = wire_test_js(f"{o}[{k}]", val_t, _depth + 1)
            return (
                f"(function({v}){{if(typeof {v}!=='string')return false;"
                f"try{{var {o}=JSON.parse({v});"
                f"if(!{o}||typeof {o}!=='object'||Array.isArray({o}))return false;"
                f"return Object.keys({o}).every(function({k}){{return {sub};}});}}catch(_e){{return false;}}}})({expr})"
            )
        case types.RecordT(items):
            if not items:
                return f"(({expr}) === null)"
            checks = [
                f"Object.prototype.hasOwnProperty.call({v},{json.dumps(fn)})"
                f"&&{wire_test_js(f'{v}[{json.dumps(fn)}]', ft, _depth + 1)}"
                for fn, ft in items
            ]
            hdr = (
                f"{v}!==null&&typeof {v}==='object'&&!Array.isArray({v})"
                f"&&{v}['class']!=='File'&&{v}['class']!=='Directory'&&Object.keys({v}).length==={len(items)}"
            )
            return f"(function({v}){{return {hdr}&&{'&&'.join(checks)};}})({expr})"
        case types.SumT(items) as st:
            if types.is_opt(st):
                return f"(function({v}){{return {v}===null||{wire_test_js(v, st.arms['Some'], _depth + 1)};}})({expr})"
            if types.is_enum(st):
                lits = json.dumps([lbl for lbl, _ in items])
                return f"(typeof ({expr})==='string'&&{lits}.indexOf({expr})!==-1)"
            arms_js = "||".join(wire_test_js(v, at, _depth + 1) for _, at in items) or "false"
            return f"(function({v}){{return {arms_js};}})({expr})"
        case types.AnyT():
            return "true"
        case _:
            assert_never(typ)


def _can_encode_null(typ: types.Type) -> bool:
    match typ:
        case types.RecordT(()) | types.AnyT():
            return True
        case types.SumT(items) as st:
            if types.is_opt(st):
                return True
            if types.is_enum(st):
                return False
            return any(_can_encode_null(arm_t) for _, arm_t in items)
        case _:
            return False


def _contains_path(typ: types.Type) -> bool:
    match typ:
        case types.FileT() | types.DirT():
            return True
        case types.ListT(elem) | types.MapT(elem):
            return _contains_path(elem)
        case types.RecordT(items) | types.SumT(items):
            return any(_contains_path(t) for _, t in items)
        case types.BoolT() | types.IntT() | types.FloatT() | types.StringT() | types.AnyT():
            return False
        case _:
            assert_never(typ)


def check_cwl_type(typ: types.Type, origin: object | None = None) -> tuple[diagnostics.Diagnostic, ...]:
    """Verify CWL v1.2 representation injectivity for `typ`."""
    match typ:
        case types.BoolT() | types.IntT() | types.FloatT() | types.StringT() | types.FileT() | types.AnyT():
            return ()
        case types.DirT(_, of):
            return check_cwl_type(of, origin) if of is not None else ()
        case types.ListT(elem):
            return check_cwl_type(elem, origin)
        case types.MapT(val_t):
            if _contains_path(val_t):
                return (
                    cwl_diag(
                        diagnostics.Code.E303,
                        f"CWL target does not support Map with File/Dir values: {typ}",
                        "Use List(Record(...)) instead of Map(File/Dir).",
                        origin,
                    ),
                )
            return check_cwl_type(val_t, origin)
        case types.RecordT(items):
            return tuple(d for _, ft in items for d in check_cwl_type(ft, origin))
        case types.SumT(items) as st:
            if types.is_opt(st):
                inner = st.arms["Some"]
                if _can_encode_null(inner):
                    return (
                        cwl_diag(
                            diagnostics.Code.E303,
                            f"Non-injective nullable type on CWL: {typ}",
                            "Avoid Opt(...) wrapping a null-inhabited type (Opt, Unit, Any, or Sum with Unit) on CWL.",
                            origin,
                        ),
                    )
                return check_cwl_type(inner, origin)
            if types.is_enum(st):
                return ()
            diags: list[diagnostics.Diagnostic] = []
            seen_kinds: dict[str, str] = {}
            for lbl, arm_t in items:
                diags.extend(check_cwl_type(arm_t, origin))
                wk = wire_kind(arm_t)
                wk_key = "number" if wk in ("long", "double") else wk
                if wk_key is None or wk_key in ("nullable", "union"):
                    diags.append(
                        cwl_diag(
                            diagnostics.Code.E303,
                            f"Non-injective Sum arm {lbl!r} ({arm_t}) on CWL",
                            "Use disjoint native CWL arm types.",
                            origin,
                        )
                    )
                elif wk_key in seen_kinds:
                    diags.append(
                        cwl_diag(
                            diagnostics.Code.E303,
                            f"Non-injective Sum on CWL: arms {seen_kinds[wk_key]!r} and {lbl!r} share wire type {wk_key!r}",
                            "Use wire-disjoint arm types (e.g. File | Dir, Int | String).",
                            origin,
                        )
                    )
                else:
                    seen_kinds[wk_key] = lbl
            return tuple(diags)
        case _:
            assert_never(typ)


def to_cwl_type(typ: types.Type, name_hint: str = "t") -> Any:
    """Render a Kernel `Type` as a standard CWL v1.2 schema descriptor."""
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
            return {"type": "array", "items": to_cwl_type(elem, f"{name_hint}_item")}
        case types.MapT():
            return "string"
        case types.RecordT(items):
            if not items:
                return "null"
            return {
                "type": "record",
                "name": sanitize_ident(name_hint),
                "fields": [{"name": fn, "type": to_cwl_type(ft, f"{name_hint}_{fn}")} for fn, ft in items],
            }
        case types.SumT(items) as st:
            if types.is_opt(st):
                inner_cwl = to_cwl_type(st.arms["Some"], f"{name_hint}_some")
                if isinstance(inner_cwl, list):
                    return ["null", *inner_cwl]
                return ["null", inner_cwl]
            if types.is_enum(st):
                return {"type": "enum", "name": sanitize_ident(name_hint), "symbols": [lbl for lbl, _ in items]}
            return [to_cwl_type(arm_t, f"{name_hint}_{lbl}") for lbl, arm_t in items]
        case _:
            assert_never(typ)


def _cwl_location(loc: str) -> str:
    if "://" in loc:
        return loc
    p = Path(loc)
    return p.as_uri() if p.is_absolute() else loc


def encode_cwl(val: abt.Val, typ: types.Type, *, for_doc: bool = False) -> Any:
    """Encode a Kernel `Val` into a CWL v1.2 job input or inline `default:` value."""
    match (val, typ):
        case (abt.BoolVal(b), types.BoolT()):
            return b
        case (abt.IntVal(n), types.IntT()):
            check_safe_cwl_int(n)
            return n
        case (abt.FloatVal(f), types.FloatT()):
            return f
        case (abt.StringVal(s), types.StringT()):
            return s
        case (abt.FileVal(loc, _, _, fmt, _, comps), types.FileT()):
            key = "location" if for_doc else "path"
            obj: dict[str, Any] = {"class": "File", key: _cwl_location(loc) if for_doc else loc}
            if (edam := EdamCodec.to_edam(fmt)) is not None:
                obj["format"] = edam
            if comps:
                obj["secondaryFiles"] = [
                    {"class": "File", key: _cwl_location(cf.loc) if for_doc else cf.loc} for _, cf in comps
                ]
            return obj
        case (abt.DirVal(loc, _, fmt), types.DirT()):
            key = "location" if for_doc else "path"
            dobj: dict[str, Any] = {"class": "Directory", key: _cwl_location(loc) if for_doc else loc}
            if (edam := EdamCodec.to_edam(fmt)) is not None:
                dobj["format"] = edam
            return dobj
        case (abt.ListVal(items), types.ListT(elem)):
            return [encode_cwl(it, elem, for_doc=for_doc) for it in items]
        case (abt.MapVal(items), types.MapT(val_t)):
            return json.dumps({k: encode_cwl(v, val_t, for_doc=for_doc) for k, v in items}, sort_keys=True)
        case (abt.RecordVal(items), types.RecordT(t_items)):
            if not t_items:
                return None
            tmap = dict(t_items)
            return {k: encode_cwl(v, tmap[k], for_doc=for_doc) for k, v in items}
        case (abt.InjVal(lbl, payload), types.SumT() as st):
            # Arms that all carry nothing are told apart by their label alone, `Null` and `Some` included.
            if types.is_enum(st):
                return lbl
            if types.is_opt(st):
                return None if lbl == "Null" else encode_cwl(payload, st.arms["Some"], for_doc=for_doc)
            return encode_cwl(payload, st.arms[lbl], for_doc=for_doc)
        case (abt.DynVal(inner), types.AnyT()):
            return encode_cwl(inner, abt.runtime_val_type(inner), for_doc=for_doc)
        case (_, types.AnyT()):
            # A member of a Dyn value that shares no type with its neighbours is written by its own type.
            return encode_cwl(val, abt.runtime_val_type(val), for_doc=for_doc)
        case _:
            raise ValueError(f"Cannot encode {val!r} as {typ!r}")


def read_cwl_file(raw: Mapping[str, Any]) -> abt.FileVal:
    """A CWL File object as written: its location, basename, format and `secondaryFiles` as companions, unhashed."""
    loc = str(raw.get("path") or file_uri_to_path(str(raw.get("location", ""))))
    bname = str(raw.get("basename") or Path(loc).name)
    comps: list[tuple[str, abt.FileVal]] = []
    for sf in raw.get("secondaryFiles") or ():
        if isinstance(sf, Mapping):
            sfv = read_cwl_file(sf)
            suffix = sfv.basename.removeprefix(bname) if sfv.basename.startswith(bname) else sfv.basename
            comps.append((suffix, sfv))
    return abt.FileVal(loc, bname, "", EdamCodec.to_fmt(raw.get("format")), None, tuple(comps))


def _hashed(fv: abt.FileVal) -> abt.FileVal:
    companions = tuple((suffix, _hashed(cf)) for suffix, cf in fv.companions)
    return dataclasses.replace(fv, sha256=sha256_file(Path(fv.loc)), companions=companions)


def _file_val_from_cwl(raw: Mapping[str, Any]) -> abt.FileVal:
    return _hashed(read_cwl_file(raw))


def _dir_val_from_cwl(raw: Mapping[str, Any]) -> abt.DirVal:
    loc = str(raw.get("path") or file_uri_to_path(str(raw.get("location", ""))))
    return abt.DirVal(loc, scan_dir_entries(Path(loc)), EdamCodec.to_fmt(raw.get("format")))


def _matches_wire(raw: Any, typ: types.Type) -> bool:
    wk = wire_kind(typ)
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


def _decode_any(raw: Any) -> abt.Val:
    match raw:
        case bool():
            return abt.BoolVal(raw)
        case int():
            check_safe_cwl_int(raw)
            return abt.IntVal(raw)
        case float():
            return abt.FloatVal(raw)
        case str():
            return abt.StringVal(raw)
        case list():
            return abt.ListVal(tuple(_decode_any(x) for x in raw))
        case Mapping():
            match raw.get("class"):
                case "File":
                    return _file_val_from_cwl(raw)
                case "Directory":
                    return _dir_val_from_cwl(raw)
                case _:
                    return abt.RecordVal({str(k): _decode_any(v) for k, v in raw.items()})
        case _:
            return abt.UNIT_VAL


def decode_cwl(raw: Any, typ: types.Type) -> abt.Val:
    """Decode a `cwltool` JSON output value into an observable Kernel `Val`."""
    match typ:
        case types.BoolT():
            return abt.BoolVal(bool(raw))
        case types.IntT():
            iv = int(raw)
            check_safe_cwl_int(iv)
            return abt.IntVal(iv)
        case types.FloatT():
            return abt.FloatVal(float(raw))
        case types.StringT():
            return abt.StringVal(str(raw))
        case types.FileT():
            if not isinstance(raw, Mapping):
                raise ValueError(f"Expected CWL File mapping, got {raw!r}")
            return _file_val_from_cwl(raw)
        case types.DirT():
            if not isinstance(raw, Mapping):
                raise ValueError(f"Expected CWL Directory mapping, got {raw!r}")
            return _dir_val_from_cwl(raw)
        case types.ListT(elem):
            return abt.ListVal(tuple(decode_cwl(it, elem) for it in (raw or ())))
        case types.MapT(val_t):
            parsed = json.loads(raw) if isinstance(raw, str) else dict(raw)
            return abt.MapVal({str(k): decode_cwl(v, val_t) for k, v in parsed.items()})
        case types.RecordT(items):
            if not items:
                return abt.UNIT_VAL
            if not isinstance(raw, Mapping):
                raise ValueError(f"Expected CWL Record mapping, got {raw!r}")
            return abt.RecordVal({fn: decode_cwl(raw.get(fn), ft) for fn, ft in items})
        case types.SumT(items) as st:
            if types.is_opt(st):
                if raw is None:
                    return abt.InjVal("Null", abt.UNIT_VAL)
                return abt.InjVal("Some", decode_cwl(raw, st.arms["Some"]))
            if types.is_enum(st):
                return abt.InjVal(str(raw), abt.UNIT_VAL)
            for lbl, arm_t in items:
                if _matches_wire(raw, arm_t):
                    return abt.InjVal(lbl, decode_cwl(raw, arm_t))
            raise ValueError(f"Wire value {raw!r} matches no arm of {typ}")
        case types.AnyT():
            return abt.DynVal(_decode_any(raw))
        case _:
            assert_never(typ)
