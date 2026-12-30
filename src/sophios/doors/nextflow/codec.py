"""Nextflow 64-bit value codecs, representation injectivity, and Groovy v2 runtime loader."""
from collections.abc import Mapping
from importlib import resources
import json
import math
from pathlib import Path, PurePosixPath
import re
from typing import Any, assert_never

from sophios import diagnostics
from sophios.doors.protocols import sanitize_ident, scan_dir_entries, sha256_file, target_diag
from sophios.kernel import abt, types

__all__ = [
    "GROOVY_RUNTIME_HELPERS",
    "NF_ENTRYPOINT_READ",
    "NF_MAX_SAFE_INT",
    "NF_PARSER_MSG",
    "NF_RUNSCRIPT_READ",
    "NF_STUB_MSG",
    "NfIntOverflowError",
    "OPAQUE_PROC_RE",
    "OPAQUE_WF_RE",
    "alloc_ident",
    "bundle_runtime_helpers",
    "check_nf_service_type",
    "decode_nextflow",
    "dumps_nextflow_params",
    "encode_nextflow",
    "groovy_single_quote",
    "is_valid_nf_label",
    "is_valid_nf_output_name",
    "nf_diag",
    "render_process_directives",
    "task_capability_notes",
    "type_spec",
]

NF_MAX_SAFE_INT: int = (1 << 63) - 1
NF_PARSER_MSG = "Sophios-generated Nextflow needs the v2 script parser: unset NXF_SYNTAX_PARSER or set it to v2"
NF_STUB_MSG = "Sophios-generated Nextflow does not support dry runs (-stub-run)"
NF_ENTRYPOINT_READ = (
    "__sophios_entrypoint=(); while IFS= read -r -d '' _ep_w; do "
    '__sophios_entrypoint+=("$_ep_w"); done < .sophios_entrypoint'
)
NF_RUNSCRIPT_READ = (
    "export SINGULARITY_NO_EVAL=1; __sophios_entrypoint=(); "
    "if [ -x /.singularity.d/runscript ]; then __sophios_entrypoint=(/.singularity.d/runscript); fi"
)
_NF_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NF_LABEL_PART = r"[A-Za-z](?:[A-Za-z0-9_]*[A-Za-z0-9])?"
_NF_LABEL_RE = re.compile(rf"^{_NF_LABEL_PART}(?:={_NF_LABEL_PART})?$")
OPAQUE_PROC_RE = re.compile(r"(?m)^\s*process\s+([A-Za-z_][A-Za-z0-9_]*)\b")
OPAQUE_WF_RE = re.compile(r"(?m)^\s*workflow(?:\s+([A-Za-z_][A-Za-z0-9_]*))?\s*\{")
_NF_RESERVED = frozenset({
    "abstract", "as", "assert", "boolean", "break", "byte", "case", "catch", "char", "class", "const",
    "continue", "def", "default", "do", "double", "else", "emit", "enum", "extends", "false", "final",
    "finally", "float", "for", "goto", "if", "implements", "import", "in", "input", "instanceof", "int",
    "interface", "long", "main", "native", "new", "null", "output", "package", "path", "private",
    "process", "protected", "public", "publish", "return", "script", "short", "static", "strictfp",
    "stub", "super", "switch", "synchronized", "take", "this", "throw", "throws", "trait", "transient",
    "true", "try", "tuple", "val", "void", "volatile", "when", "while", "workflow",
})
GROOVY_RUNTIME_HELPERS: str = (
    resources.files(__package__).joinpath("runtime.groovy").read_text(encoding="utf-8").rstrip()
)
_NF_DEF_RE = re.compile(r"(?m)^def (_nf_[A-Za-z0-9_]+)\(")
_NF_CALL_RE = re.compile(r"\b(_nf_[A-Za-z0-9_]+)\b")


def _parse_runtime_helpers(src: str) -> tuple[tuple[str, str, frozenset[str]], ...]:
    matches = list(_NF_DEF_RE.finditer(src))
    entries: list[tuple[str, str, frozenset[str]]] = []
    for idx, match in enumerate(matches):
        name = match.group(1)
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(src)
        chunk = src[match.start():end].rstrip()
        entries.append((name, chunk, frozenset(_NF_CALL_RE.findall(chunk)) - {name}))
    return tuple(entries)


_RUNTIME_HELPERS = _parse_runtime_helpers(GROOVY_RUNTIME_HELPERS)
_RUNTIME_BY_NAME = {name: (chunk, refs) for name, chunk, refs in _RUNTIME_HELPERS}


def bundle_runtime_helpers(script_body: str, *, inline_limit: int | None = None) -> tuple[str, str, str]:
    """Tree-shake `runtime.groovy` for `script_body`, returning `(inline_src, include_line, module_src)`."""
    direct_set = {name for name in _NF_CALL_RE.findall(script_body) if name in _RUNTIME_BY_NAME}
    if not direct_set:
        return "", "", ""
    needed: set[str] = set()
    queue = list(direct_set)
    while queue:
        name = queue.pop()
        if name not in needed:
            needed.add(name)
            queue.extend(dep for dep in _RUNTIME_BY_NAME[name][1] if dep in _RUNTIME_BY_NAME and dep not in needed)
    src = "\n\n".join(chunk for name, chunk, _ in _RUNTIME_HELPERS if name in needed)
    if inline_limit is None or len(src.splitlines()) <= inline_limit:
        return src, "", ""
    direct = [name for name, _, _ in _RUNTIME_HELPERS if name in direct_set]
    return "", f"include {{ {'; '.join(direct)} }} from './_sophios_runtime'", src + "\n"


def alloc_ident(raw: str, used: set[str], *, prefix: str | None = None, upper: bool = False) -> str:
    """Allocate a collision-free identifier inside `used` (Nextflow-safe when `prefix` is given)."""
    base = sanitize_ident(raw)
    if upper:
        base = base.upper()
    if prefix is not None and (
        not base or not (base[0].isalpha() or base[0] == "_") or not is_valid_nf_output_name(base)
    ):
        base = f"{prefix}_{base}"
    cand = base
    seq = 2
    while cand in used:
        cand = f"{base}_{seq}"
        seq += 1
    used.add(cand)
    return cand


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


def is_valid_nf_output_name(name: str) -> bool:
    """Return True iff `name` is a legal non-reserved Nextflow identifier."""
    return _NF_IDENT_RE.fullmatch(name) is not None and name not in _NF_RESERVED


def is_valid_nf_label(label: str) -> bool:
    """Return True iff `label` satisfies Nextflow's process `label` syntax (`ident` or `key=value`)."""
    return _NF_LABEL_RE.fullmatch(label) is not None


def task_capability_notes(
    task: abt.ExecTask | abt.ScriptTask,
    *,
    extra_labels: frozenset[str] = frozenset(),
) -> list[diagnostics.Diagnostic]:
    """Return E303 NOTE diagnostics for task needs or labels Nextflow cannot natively emit."""
    notes: list[diagnostics.Diagnostic] = []
    needs = task.needs
    if needs.gpu_runtime is not None or needs.gpu_capability is not None:
        count = needs.gpus if needs.gpus is not None else 0
        noun = "GPU" if count == 1 else "GPUs"
        notes.append(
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
    if needs.network is not None:
        notes.append(
            diagnostics.Diagnostic(
                diagnostics.Severity.NOTE,
                diagnostics.Code.E303,
                (
                    f"Ignoring `needs.network={needs.network}` on {task.name!r}: "
                    "Nextflow has no native per-process network isolation directive."
                ),
                target="nextflow",
            )
        )
    invalid_labels = [lbl for lbl in sorted(task.labels | extra_labels) if not is_valid_nf_label(lbl)]
    if invalid_labels:
        bad_list = ", ".join(repr(lbl) for lbl in invalid_labels)
        notes.append(
            diagnostics.Diagnostic(
                diagnostics.Severity.NOTE,
                diagnostics.Code.E303,
                (
                    f"Ignoring invalid Nextflow process label(s) {bad_list} on {task.name!r}: "
                    "Nextflow labels must start with a letter, end with a letter or digit, "
                    "and contain only ASCII letters, digits, and '_' (optionally `key=value`)."
                ),
                target="nextflow",
            )
        )
    return notes


def render_process_directives(
    task: abt.ExecTask | abt.ScriptTask,
    engine: str,
    *,
    extra_labels: frozenset[str] = frozenset(),
) -> list[str]:
    """Emit Nextflow process directives (label, secret, container, resources, accelerator)."""
    container = task.cmd.container if isinstance(task, abt.ExecTask) else task.container
    is_sing = engine == "singularity"
    is_ep = isinstance(task, abt.ExecTask) and isinstance(task.cmd, abt.Entrypoint)
    directives: list[str] = [
        f"    label {groovy_single_quote(lbl)}"
        for lbl in sorted(task.labels | extra_labels)
        if is_valid_nf_label(lbl)
    ]
    for sec in sorted(task.secrets):
        directives.append(f"    secret {groovy_single_quote(sec)}")
    if container is not None:
        directives.append(f"    container {groovy_single_quote(container)}")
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
            directives.append(f"    beforeScript {groovy_single_quote(bscript)}")
        elif has_gpu:
            directives.append("    containerOptions '--gpus all'")
    if task.needs.cores is not None:
        directives.append(f"    cpus {task.needs.cores}")
    if task.needs.memory_bytes is not None:
        mb = max(1, math.ceil(task.needs.memory_bytes / (1024 * 1024)))
        directives.append(f'    memory "{mb} MB"')
    if task.needs.disk_bytes is not None:
        disk_mb = max(1, math.ceil(task.needs.disk_bytes / (1024 * 1024)))
        directives.append(f'    disk "{disk_mb} MB"')
    if task.needs.time_seconds is not None:
        directives.append(f'    time "{task.needs.time_seconds} s"')
    if (task.needs.gpus or 0) > 0:
        directives.append(f"    accelerator {task.needs.gpus}")
    return directives


def nf_diag(
    code: diagnostics.Code, msg: str, fix: str, origin: object | None = None
) -> diagnostics.Diagnostic:
    """Build a Stage 3 / Stage 5 Diagnostic tagged with `target='nextflow'`."""
    return target_diag("nextflow", code, msg, fix, origin)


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


def _written_as_label(st: types.SumT) -> bool:
    """Service mode writes a sum whose arms are all Unit as its label alone; an Opt is written as null or its payload."""
    return types.is_enum(st) and not types.is_opt(st)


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
            return tuple(d for _, ft in items for d in check_nf_service_type(ft, origin))
        case types.SumT(items) as st:
            if types.is_opt(st):
                inner = st.arms["Some"]
                if isinstance(inner, types.SumT) and not _written_as_label(inner):
                    return (
                        nf_diag(
                            diagnostics.Code.E303,
                            f"Non-injective nested Sum inside Opt in Nextflow service mode: {typ}",
                            "Use standard `compile()` for `Opt(Opt(...))` / `Opt(Sum(...))` or wrap in a Record.",
                            origin,
                        ),
                    )
                return check_nf_service_type(inner, origin)
            return tuple(d for _, at in items for d in check_nf_service_type(at, origin))
        case _:
            assert_never(typ)


def dumps_nextflow_params(params: Mapping[str, Any]) -> str:
    """Serialize Nextflow `-params-file` JSON escaping `$` as `\\u0024` so Nextflow skips variable substitution."""
    raw = json.dumps(dict(params), indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return raw.replace("$", "\\u0024") + "\n"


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
        case types.FileT(fmts, enc, comps):
            return {"k": "File", "fmts": sorted(fmts), "enc": enc, "comps": sorted(comps)}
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
                    [sfx, encode_nextflow(cf, types.FileT(frozenset({cf.fmt}) if cf.fmt else frozenset(), cf.enc))]
                    for sfx, cf in comps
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
            if service and _written_as_label(st):
                return lbl
            return {"__tag__": lbl, "__val__": encode_nextflow(payload, st.arms[lbl], service=service)}
        case (abt.DynVal(payload), types.AnyT()):
            pt = abt.runtime_val_type(payload)
            return {"__kind__": "Dyn", "spec": type_spec(pt), "__val__": encode_nextflow(payload, pt)}
        case _:
            raise ValueError(f"Value {val!r} does not match expected type {typ!r}")


def _decode_file_obj(raw: Any, typ: types.FileT) -> abt.FileVal:
    if isinstance(raw, str):
        p = Path(raw)
        return abt.FileVal(str(p), p.name, sha256_file(p), typ.default_fmt, typ.enc)
    if not isinstance(raw, Mapping):
        raise ValueError(f"Expected File mapping, got {raw!r}")
    loc = str(raw["path"])
    p = Path(loc)
    bname = str(raw.get("basename") or p.name)
    fmt = str(raw["format"]) if isinstance(raw.get("format"), str) else typ.default_fmt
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
                comps_list.append((sfx, abt.FileVal(str(cp), cp.name, sha256_file(cp))))
    return abt.FileVal(loc, bname, sha256_file(p), fmt, enc, tuple(comps_list))


def _decode_dir_obj(raw: Any, typ: types.DirT) -> abt.DirVal:
    loc = raw if isinstance(raw, str) else str(raw["path"])
    fmt = (
        str(raw["format"])
        if isinstance(raw, Mapping) and isinstance(raw.get("format"), str)
        else typ.fmt
    )
    return abt.DirVal(loc, scan_dir_entries(Path(loc)), fmt)


def _spec_to_type(spec: Mapping[str, Any]) -> types.Type | None:
    """Reconstruct a Kernel `Type` from a `type_spec()` descriptor."""
    match spec["k"]:
        case "Any":
            return types.ANY
        case "Bool":
            return types.BOOL
        case "Int":
            return types.INT
        case "Float":
            return types.FLOAT
        case "String":
            return types.STRING
        case "File":
            return types.FileT(frozenset(spec.get("fmts") or ()), spec.get("enc"), frozenset(spec.get("comps") or ()))
        case "Dir":
            of_spec = spec.get("of")
            return types.DirT(spec.get("fmt"), _spec_to_type(of_spec) if isinstance(of_spec, Mapping) else None)
        case "List":
            return types.ListT(_spec_to_type(spec["elem"]) or types.ANY)
        case "Map":
            return types.MapT(_spec_to_type(spec["val"]) or types.ANY)
        case "Record":
            return types.RecordT({k: _spec_to_type(vs) or types.ANY for k, vs in spec["fields"].items()})
        case "Sum":
            return types.SumT({lbl: _spec_to_type(a) or types.ANY for lbl, a in spec["arms"].items()})
        case _:
            return None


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
            if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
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
            if not isinstance(raw, Mapping):
                raise ValueError(f"Expected record mapping, got {raw!r}")
            return abt.RecordVal({fn: decode_nextflow(raw[fn], ft) for fn, ft in items})
        case types.SumT() as st:
            if isinstance(raw, Mapping) and "__tag__" in raw and str(raw["__tag__"]) in st.arms:
                lbl = str(raw["__tag__"])
                return abt.InjVal(lbl, decode_nextflow(raw.get("__val__"), st.arms[lbl]))
            if types.is_opt(st):
                if raw is None:
                    return abt.InjVal("Null", abt.UNIT_VAL)
                return abt.InjVal("Some", decode_nextflow(raw, st.arms["Some"]))
            if _written_as_label(st) and isinstance(raw, str) and raw in st.arms:
                return abt.InjVal(raw, abt.UNIT_VAL)
            raise ValueError(f"Expected tagged Sum value for {typ}, got {raw!r}")
        case types.AnyT():
            if isinstance(raw, Mapping) and raw.get("__kind__") == "Dyn":
                inner_t = _spec_to_type(raw["spec"])
                inner_raw = raw["__val__"]
                val = decode_nextflow(inner_raw, inner_t) if inner_t is not None else _decode_untyped_any(inner_raw)
                return abt.DynVal(val)
            return abt.DynVal(_decode_untyped_any(raw))
        case _:
            assert_never(typ)


def _decode_untyped_any(raw: Any) -> abt.Val:
    match raw:
        case bool():
            return abt.BoolVal(raw)
        case int():
            check_safe_nf_int(raw)
            return abt.IntVal(raw)
        case float():
            return abt.FloatVal(raw)
        case str():
            return abt.StringVal(raw)
        case list():
            return abt.ListVal(tuple(_decode_untyped_any(x) for x in raw))
        case Mapping():
            match raw.get("__kind__") or raw.get("class"):
                case "Dyn":
                    return decode_nextflow(raw, types.ANY)
                case "File":
                    return _decode_file_obj(raw, types.FileT())
                case "Directory":
                    return _decode_dir_obj(raw, types.DirT())
                case "Map":
                    return abt.MapVal({str(k): _decode_untyped_any(v) for k, v in raw["entries"].items()})
                case _:
                    return abt.RecordVal({str(k): _decode_untyped_any(v) for k, v in raw.items()})
        case _:
            return abt.UNIT_VAL
