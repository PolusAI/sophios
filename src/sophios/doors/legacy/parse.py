"""Quarantined 0.0.1 YAML parser (`steps:` / `wic:` root), step normalizer, and raw CWL format reader."""
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
import re
from typing import Any, Self
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq, TaggedScalar
from ruamel.yaml.constructor import DuplicateKeyError
from ruamel.yaml.error import YAMLError

from sophios import diagnostics
from sophios.kernel import abt, types

__all__ = [
    "AnchorRef",
    "InlineLiteral",
    "InputRef",
    "LegacyDoc",
    "LegacyInputDecl",
    "LegacyOutputDecl",
    "LegacyStep",
    "LegacyStepOverride",
    "LegacyValue",
    "StepPortRef",
    "WicMeta",
    "diag_err",
    "normalize_format",
    "parse_legacy_wic",
    "peek_wic_dialect",
    "read_cwl_port_formats",
]


def diag_err(
    code: diagnostics.Code,
    message: str,
    fix: str,
    span: diagnostics.SourceSpan | None = None,
    upstream: str | None = None,
) -> diagnostics.Diagnostic:
    """Construct a structured ERROR Diagnostic."""
    return diagnostics.Diagnostic(diagnostics.Severity.ERROR, code, message, fix=fix, span=span, upstream=upstream)


def _tag_of(val: Any) -> str | None:
    raw = getattr(getattr(val, "tag", None), "value", None)
    return str(raw) if raw else None


def _span_of(node: Any, path: str = "<string>", key: Any = None, is_key: bool = False) -> diagnostics.SourceSpan:
    lc = getattr(node, "lc", None)
    if lc is not None:
        if key is not None:
            pair = None
            if isinstance(node, CommentedSeq):
                if isinstance(key, int) and 0 <= key < len(node):
                    pair = lc.item(key)
            elif isinstance(node, CommentedMap) and key in node:
                pair = lc.key(key) if is_key else lc.value(key)
            if pair is not None:
                return diagnostics.SourceSpan(path, int(pair[0]) + 1, int(pair[1]) + 1)
        if getattr(lc, "line", None) is not None and getattr(lc, "col", None) is not None:
            return diagnostics.SourceSpan(path, int(lc.line) + 1, int(lc.col) + 1)
    return diagnostics.SourceSpan(path, 1, 1)


@dataclass(frozen=True, slots=True)
class InlineLiteral:
    """Explicit `!ii` or bare scalar inline input value."""

    value: Any
    span: diagnostics.SourceSpan


@dataclass(frozen=True, slots=True)
class AnchorRef:
    """Explicit `!* anchor` edge reference."""

    name: str
    span: diagnostics.SourceSpan


@dataclass(frozen=True, slots=True)
class InputRef:
    """Workflow input reference (`name` or `~name`)."""

    name: str
    span: diagnostics.SourceSpan


@dataclass(frozen=True, slots=True)
class StepPortRef:
    """Explicit `<step>/<port>` reference in `in:` or `outputs:`."""

    step: str
    port: str
    span: diagnostics.SourceSpan


type LegacyValue = InlineLiteral | AnchorRef | InputRef | StepPortRef | tuple[LegacyValue, ...]
type ImplMap = Mapping[str, LegacyDoc]


@dataclass(frozen=True, slots=True)
class LegacyInputDecl:
    """Declared workflow input in a 0.0.1 `inputs:` block."""

    name: str
    typ: types.Type
    formats: tuple[str, ...]
    default: Any
    span: diagnostics.SourceSpan


@dataclass(frozen=True, slots=True)
class LegacyOutputDecl:
    """Declared workflow output in a 0.0.1 `outputs:` block."""

    name: str
    typ: types.Type | None
    formats: tuple[str, ...]
    source: str | None
    span: diagnostics.SourceSpan


@dataclass(frozen=True, slots=True)
class LegacyStepOverride:
    """Override entry under `wic: steps:` (`(index, name):` or plain `step_id:`)."""

    index: int | None
    name: str
    in_overrides: dict[str, LegacyValue]
    out_overrides: dict[str, str]
    namespace: str | None
    implementation: str | None
    inference_rules: dict[str, str]
    nested_steps: tuple[Self, ...]
    span: diagnostics.SourceSpan
    title: str | None = None
    inline_run: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class WicMeta:
    """Parsed `wic:` metadata block on a 0.0.1 document or step."""

    namespace: str | None = None
    implementation: str | None = None
    default_implementation: str | None = None
    implementations: ImplMap = field(default_factory=dict)
    step_overrides: tuple[LegacyStepOverride, ...] = ()
    title: str | None = None


@dataclass(frozen=True, slots=True)
class LegacyStep:
    """Normalized 0.0.1 step entry (from dict, `- id:`, `- name:`, or bare string)."""

    index: int
    step_id: str
    target: str
    inputs: dict[str, LegacyValue]
    anchors: dict[str, str]
    scatter: tuple[str, ...]
    scatter_method: str
    namespace: str | None
    implementation: str | None
    inference_rules: dict[str, str]
    span: diagnostics.SourceSpan
    title: str | None = None
    inline_run: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class LegacyDoc:
    """Parsed 0.0.1 `.wic` document before resolution, linking, and inference."""

    path: str
    inputs: tuple[LegacyInputDecl, ...]
    outputs: tuple[LegacyOutputDecl, ...]
    steps: tuple[LegacyStep, ...]
    meta: WicMeta
    namespaces: Mapping[str, str]
    span: diagnostics.SourceSpan


class _LegacyYaml:
    """Scoped YAML 1.2 codec, CWL type reader, and format normalizer for 0.0.1 documents."""

    _ALLOWED_TAGS: frozenset[str] = frozenset(("!&", "!*", "!ii"))
    _STEP_OVERRIDE_RE = re.compile(r"^\(\s*(\d+)\s*,\s*([^)]+?)\s*\)$")
    _EDAM_HTTP_RE = re.compile(r"^https?://edamontology\.org/(.+)$")
    _SCALAR_TYPES: dict[str, types.Type] = {
        "boolean": types.BOOL,
        "bool": types.BOOL,
        "int": types.INT,
        "long": types.INT,
        "float": types.FLOAT,
        "double": types.FLOAT,
        "string": types.STRING,
        "file": types.FileT(),
        "directory": types.DirT(),
        "dir": types.DirT(),
        "null": types.UNIT,
        "any": types.ANY,
    }
    _KNOWN_EDAM: dict[str, str] = {
        "format_1930": "bio/fastq",
        "format_1929": "bio/fasta",
        "format_2572": "bio/bam",
        "format_2573": "bio/sam",
        "format_3462": "bio/cram",
        "format_3016": "bio/vcf",
        "format_1476": "chem/pdb",
        "format_3814": "chem/sdf",
        "format_3816": "chem/mol2",
        "format_3591": "image/tiff",
        "format_3603": "image/png",
        "format_3752": "data/csv",
        "format_3475": "data/tsv",
        "format_3464": "data/json",
        "format_2331": "report/html",
        "format_2330": "text/plain",
    }

    @staticmethod
    def _make_yaml() -> YAML:
        y = YAML(typ="rt")
        y.allow_duplicate_keys = False
        return y

    @classmethod
    def load_raw(cls, text: str, path: str) -> tuple[Any, tuple[diagnostics.Diagnostic, ...]]:
        yaml = cls._make_yaml()
        try:
            return yaml.load(text), ()
        except DuplicateKeyError as exc:
            span = diagnostics.SourceSpan(path, 1, 1)
            return None, (diag_err(diagnostics.Code.E101, "Duplicate YAML mapping key", "Remove duplicate keys.", span, str(exc)),)
        except YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            span = (
                diagnostics.SourceSpan(path, int(mark.line) + 1, int(mark.column) + 1)
                if mark is not None
                else diagnostics.SourceSpan(path, 1, 1)
            )
            return None, (diag_err(diagnostics.Code.E101, "Invalid YAML syntax", "Fix the YAML syntax error.", span, str(exc)),)

    @classmethod
    def normalize_format(cls, raw: str, namespaces: Mapping[str, str] | None = None) -> str:
        text = raw.strip()
        if (m := cls._EDAM_HTTP_RE.match(text)) is not None:
            return f"edam:{m.group(1)}"
        if namespaces and ":" in text and not text.startswith(("http://", "https://")):
            prefix, rest = text.split(":", 1)
            base = namespaces.get(prefix)
            if base is not None:
                expanded = f"{base}{rest}"
                if (m2 := cls._EDAM_HTTP_RE.match(expanded)) is not None:
                    return f"edam:{m2.group(1)}"
                return expanded
        return text

    @classmethod
    def extract_formats(cls, raw: Any, namespaces: Mapping[str, str] | None = None) -> tuple[str, ...]:
        if isinstance(raw, str):
            return (cls.normalize_format(raw, namespaces),) if raw.strip() else ()
        if isinstance(raw, (list, tuple, CommentedSeq)):
            found = [cls.normalize_format(item, namespaces) for item in raw if isinstance(item, str) and item.strip()]
            return tuple(dict.fromkeys(found))
        return ()

    @classmethod
    def parse_cwl_type(
        cls,
        raw: Any,
        formats: tuple[str, ...],
        span: diagnostics.SourceSpan,
        diags: list[diagnostics.Diagnostic],
    ) -> types.Type:
        match raw:
            case None:
                return types.ANY
            case str():
                spec = raw.strip()
                if spec.endswith("?"):
                    return types.opt_t(cls.parse_cwl_type(spec[:-1], formats, span, diags))
                if spec.endswith("[]"):
                    return types.ListT(cls.parse_cwl_type(spec[:-2], formats, span, diags))
                low = spec.lower()
                if low == "file":
                    fmt = cls._to_kernel_file_fmt(formats[0]) if len(formats) == 1 else None
                    return types.FileT(frozenset({fmt}) if fmt else frozenset())
                if low in cls._SCALAR_TYPES:
                    return cls._SCALAR_TYPES[low]
                diags.append(diag_err(diagnostics.Code.E102,
                             f"Unsupported legacy type {spec!r}", "Use a standard CWL/0.0.1 type.", span))
                return types.ANY
            case list() | CommentedSeq():
                items = list(raw)
                has_null = any(x == "null" for x in items)
                non_null = [x for x in items if x != "null"]
                if len(non_null) == 1:
                    inner = cls.parse_cwl_type(non_null[0], formats, span, diags)
                    return types.opt_t(inner) if has_null else inner
                arms = {f"Arm{i}": cls.parse_cwl_type(it, formats, span, diags) for i, it in enumerate(non_null)}
                sum_t: types.Type = types.SumT(arms) if arms else types.UNIT
                return types.opt_t(sum_t) if has_null else sum_t
            case dict() | CommentedMap():
                match raw.get("type"):
                    case "array":
                        return types.ListT(cls.parse_cwl_type(raw.get("items"), formats, span, diags))
                    case "enum":
                        symbols = raw.get("symbols") or ()
                        return types.SumT({str(s): types.UNIT for s in symbols}) if symbols else types.STRING
                    case "record":
                        fields: dict[str, types.Type] = {}
                        match raw.get("fields"):
                            case dict() | CommentedMap() as raw_fields:
                                for fname, fspec in raw_fields.items():
                                    ft = fspec.get("type") if isinstance(fspec, (dict, CommentedMap)) else fspec
                                    fields[str(fname)] = cls.parse_cwl_type(ft, (), span, diags)
                            case list() | CommentedSeq() as raw_fields:
                                for fitem in raw_fields:
                                    if isinstance(fitem, (dict, CommentedMap)) and "name" in fitem:
                                        fields[str(fitem["name"])] = cls.parse_cwl_type(
                                            fitem.get("type"), (), span, diags)
                        return types.RecordT(fields)
                    case kind if kind is not None:
                        return cls.parse_cwl_type(kind, formats, span, diags)
        return types.ANY

    @classmethod
    def _to_kernel_file_fmt(cls, norm_fmt: str) -> str | None:
        if norm_fmt.startswith("edam:format_"):
            suffix = norm_fmt.removeprefix("edam:")
            if suffix.removeprefix("format_").isdigit():
                return cls._KNOWN_EDAM.get(suffix, f"edam/{suffix}")
        return None

    @classmethod
    def plain_python(cls, node: Any) -> Any:
        match node:
            case TaggedScalar():
                if node.style in ('"', "'"):
                    return str(node.value)
                try:
                    return cls.plain_python(cls._make_yaml().load(str(node.value)))
                except YAMLError:
                    return str(node.value)
            case CommentedMap():
                return {str(k): cls.plain_python(v) for k, v in node.items()}
            case CommentedSeq():
                return [cls.plain_python(v) for v in node]
            case _:
                return node

    @classmethod
    def check_forbidden_tags(
        cls, node: Any, path: str, diags: list[diagnostics.Diagnostic], span: diagnostics.SourceSpan
    ) -> None:
        tag = _tag_of(node)
        if tag == "!cwl":
            diags.append(
                diag_err(
                    diagnostics.Code.E102,
                    "Legacy `!cwl` escape tag is removed",
                    "Migrate this workflow to 0.2.0 (`workflow:`) or author a standard `.cwl` file.",
                    span,
                )
            )
        elif tag is not None and tag not in cls._ALLOWED_TAGS:
            diags.append(diag_err(diagnostics.Code.E102,
                         f"Unsupported YAML tag {tag!r} in 0.0.1 workflow", "Use only `!&`, `!*`, or `!ii`.", span))
        if isinstance(node, CommentedMap):
            for k, v in node.items():
                cls.check_forbidden_tags(v, path, diags, _span_of(node, path, k))
        elif isinstance(node, CommentedSeq):
            for idx, item in enumerate(node):
                cls.check_forbidden_tags(item, path, diags, _span_of(node, path, idx))


def extract_cwl_doc_port_formats(
    doc: Mapping[str, Any],
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """Extract raw CWL multi-format tuples from a parsed CWL document mapping."""
    in_fmts: dict[str, tuple[str, ...]] = {}
    out_fmts: dict[str, tuple[str, ...]] = {}
    raw_ns = doc.get("$namespaces")
    ns = {str(k): str(v) for k, v in raw_ns.items()} if isinstance(raw_ns, (dict, CommentedMap)) else {}

    def collect(section: Any, target: dict[str, tuple[str, ...]]) -> None:
        entries: list[tuple[str, Any]] = []
        if isinstance(section, (dict, CommentedMap)):
            entries = [(str(k), v) for k, v in section.items()]
        elif isinstance(section, (list, CommentedSeq)):
            entries = [(str(it["id"]), it) for it in section if isinstance(it, (dict, CommentedMap)) and "id" in it]
        for pname, spec in entries:
            if not isinstance(spec, (dict, CommentedMap)):
                continue
            if fmts := _LegacyYaml.extract_formats(spec.get("format"), ns):
                target[pname] = fmts

    collect(doc.get("inputs"), in_fmts)
    collect(doc.get("outputs"), out_fmts)
    return in_fmts, out_fmts


@lru_cache(maxsize=512)
def _read_cwl_port_formats_cached(
    resolved: Path,
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    try:
        doc, ds = _LegacyYaml.load_raw(resolved.read_text(encoding="utf-8"), str(resolved))
    except OSError:
        return {}, {}
    if ds or not isinstance(doc, (dict, CommentedMap)):
        return {}, {}
    return extract_cwl_doc_port_formats(doc)


def normalize_format(raw: str, namespaces: Mapping[str, str] | None = None) -> str:
    """Normalize an EDAM IRI or CURIE to canonical `edam:<term>` form."""
    return _LegacyYaml.normalize_format(raw, namespaces)


def read_cwl_port_formats(
    cwl_path: Path,
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """Read raw CWL multi-format tuples for legacy EDAM edge inference."""
    return _read_cwl_port_formats_cached(cwl_path.resolve())


def peek_wic_dialect(text: str, path: str = "<string>") -> str:
    """Classify a `.wic` document by root key: `'0.2.0'`, `'0.0.1'`, `'0.1.0'`, or `'unknown'`."""
    doc, ds = _LegacyYaml.load_raw(text, path)
    if ds or not isinstance(doc, (dict, CommentedMap)):
        return "unknown"
    keys = {str(k) for k in doc}
    if "workflow" in keys or "tool" in keys:
        return "0.2.0"
    if "steps" in keys or "wic" in keys:
        return "0.0.1"
    if "command" in keys:
        return "0.1.0"
    return "unknown"


def _unwrap_inline_dict(value: Any) -> Any:
    if isinstance(value, dict) and set(value) == {"wic_inline_input"}:
        return _unwrap_inline_dict(value["wic_inline_input"])
    if isinstance(value, list):
        return [_unwrap_inline_dict(item) for item in value]
    return value


def _parse_value(
    node: Any, path: str, span: diagnostics.SourceSpan, diags: list[diagnostics.Diagnostic]
) -> LegacyValue:
    tag = _tag_of(node)
    if tag == "!ii":
        return InlineLiteral(_unwrap_inline_dict(_LegacyYaml.plain_python(node)), span)
    if tag == "!*":
        if not isinstance(node, TaggedScalar):
            diags.append(diag_err(diagnostics.Code.E102,
                         "`!*` edge reference must tag a scalar anchor name", "Write `!* anchor_name`.", span))
            return AnchorRef("", span)
        return AnchorRef(str(node.value).strip(), span)
    if tag == "!&":
        diags.append(diag_err(diagnostics.Code.E102, "`!&` belongs in `out:`, not `in:`", "Use `!*` in `in:`.", span))
        return AnchorRef(str(getattr(node, "value", "")).strip(), span)
    match node:
        case list() | CommentedSeq():
            return tuple(_parse_value(it, path, _span_of(node, path, i), diags) for i, it in enumerate(node))
        case dict() | CommentedMap():
            return InlineLiteral(_unwrap_inline_dict(_LegacyYaml.plain_python(node)), span)
        case str():
            text = node.strip()
            if text.startswith("~"):
                return InputRef(text[1:], span)
            if "/" in text:
                step_part, port_part = text.split("/", 1)
                return StepPortRef(step_part, port_part, span)
            return InputRef(text, span)
        case _:
            return InlineLiteral(node, span)


def _parse_in_map(
    raw_in: Any, path: str, span: diagnostics.SourceSpan, diags: list[diagnostics.Diagnostic]
) -> dict[str, LegacyValue]:
    if raw_in is None:
        return {}
    if not isinstance(raw_in, (dict, CommentedMap)):
        diags.append(diag_err(diagnostics.Code.E102, "Step `in:` must be a mapping", "Provide `in:` as a mapping.", span))
        return {}
    return {str(k): _parse_value(v, path, _span_of(raw_in, path, k), diags) for k, v in raw_in.items()}


def _parse_out_spec(
    raw_out: Any, path: str, span: diagnostics.SourceSpan, diags: list[diagnostics.Diagnostic]
) -> dict[str, str]:
    anchors: dict[str, str] = {}
    if raw_out is None:
        return anchors

    def record(port_name: str, val: Any, vspan: diagnostics.SourceSpan) -> None:
        if _tag_of(val) == "!&" and isinstance(val, TaggedScalar):
            anchors[port_name] = str(val.value).strip()
        elif isinstance(val, str) and val.strip():
            anchors[port_name] = val.strip()
        elif val is not None:
            diags.append(diag_err(diagnostics.Code.E102,
                         f"Invalid `out:` binding for {port_name!r}", "Use `- port: !& anchor`.", vspan))

    if isinstance(raw_out, (list, CommentedSeq)):
        for idx, item in enumerate(raw_out):
            if isinstance(item, str):
                continue
            if isinstance(item, (dict, CommentedMap)):
                for pk, val in item.items():
                    record(str(pk), val, _span_of(item, path, pk))
            else:
                diags.append(diag_err(diagnostics.Code.E102, "Invalid `out:` list item",
                             "Use `- port` or `- port: !& anchor`.", _span_of(raw_out, path, idx)))
        return anchors
    if isinstance(raw_out, (dict, CommentedMap)):
        for pk, val in raw_out.items():
            record(str(pk), val, _span_of(raw_out, path, pk))
        return anchors
    diags.append(diag_err(diagnostics.Code.E102, "Step `out:` must be a list or mapping",
                 "Write `out:` as a list or mapping.", span))
    return anchors


def _parse_scatter(
    raw_scatter: Any, raw_method: Any, span: diagnostics.SourceSpan, diags: list[diagnostics.Diagnostic]
) -> tuple[tuple[str, ...], str]:
    ports: tuple[str, ...] = ()
    if isinstance(raw_scatter, str):
        ports = (raw_scatter,)
    elif isinstance(raw_scatter, (list, CommentedSeq)):
        ports = tuple(str(x) for x in raw_scatter)
    elif raw_scatter is not None:
        diags.append(diag_err(diagnostics.Code.E102, "Step `scatter:` must be a port name or list",
                     "Write `scatter: [port]`.", span))
    method = str(raw_method) if raw_method is not None else "dotproduct"
    if method not in {"dotproduct", "flat_crossproduct", "nested_crossproduct"}:
        diags.append(diag_err(diagnostics.Code.E102,
                     f"Unsupported scatterMethod {method!r}", "Use dotproduct, flat_crossproduct, or nested_crossproduct.", span))
    return ports, method


def _graphviz_title(raw_wic: Any) -> str | None:
    if not isinstance(raw_wic, (dict, CommentedMap)):
        return None
    gv = raw_wic.get("graphviz")
    if isinstance(gv, (dict, CommentedMap)) and gv.get("label") is not None:
        return str(gv["label"]).replace("\\n", "\n")
    return None


def _parse_step_body(
    index: int,
    step_id: str,
    target: str,
    body: Any,
    path: str,
    span: diagnostics.SourceSpan,
    diags: list[diagnostics.Diagnostic],
) -> LegacyStep:
    if body is None:
        return LegacyStep(index, step_id, target, {}, {}, (), "dotproduct", None, None, {}, span)
    if not isinstance(body, (dict, CommentedMap)):
        diags.append(diag_err(diagnostics.Code.E102,
                     f"Step {step_id!r} body must be a mapping", "Provide step fields in a mapping.", span))
        return LegacyStep(index, step_id, target, {}, {}, (), "dotproduct", None, None, {}, span)
    if "when" in body:
        diags.append(
            diag_err(
                diagnostics.Code.E102,
                f"Legacy raw CWL `when:` on step {step_id!r} is removed",
                "Migrate this workflow to 0.2.0 and use `if:` or `match:`.",
                _span_of(body, path, "when", True),
            )
        )
    if "requirements" in body or "hints" in body:
        bad = "requirements" if "requirements" in body else "hints"
        diags.append(
            diag_err(
                diagnostics.Code.E102,
                f"Raw CWL `{bad}:` on step {step_id!r} is removed",
                "Migrate to 0.2.0 `needs:`/`tool:` or author a `.cwl` file.",
                _span_of(body, path, bad, True),
            )
        )
    in_map = _parse_in_map(body.get("in"), path, _span_of(body, path, "in"), diags)
    anchors = _parse_out_spec(body.get("out"), path, _span_of(body, path, "out"), diags)
    scatter, scatter_method = _parse_scatter(body.get("scatter"), body.get(
        "scatterMethod"), _span_of(body, path, "scatter"), diags)
    step_ns: str | None = None
    step_impl: str | None = None
    step_inf: dict[str, str] = {}
    raw_wic = body.get("wic")
    step_title = _graphviz_title(raw_wic)
    if isinstance(raw_wic, (dict, CommentedMap)):
        if raw_wic.get("namespace") is not None:
            step_ns = str(raw_wic["namespace"])
        if raw_wic.get("implementation") is not None:
            step_impl = str(raw_wic["implementation"])
        if isinstance(raw_inf := raw_wic.get("inference"), (dict, CommentedMap)):
            step_inf = {str(k): str(v) for k, v in raw_inf.items()}
    raw_run = body.get("run")
    inline_run: dict[str, Any] | None = None
    if isinstance(raw_run, (dict, CommentedMap)):
        plain = _LegacyYaml.plain_python(raw_run)
        if isinstance(plain, dict):
            inline_run = {str(k): v for k, v in plain.items()}
    return LegacyStep(
        index, step_id, target, in_map, anchors, scatter, scatter_method,
        step_ns, step_impl, step_inf, span, step_title, inline_run,
    )


def _step_target(default_id: str, body: Any) -> str:
    if isinstance(body, (dict, CommentedMap)):
        raw_run = body.get("run")
        if raw_run and not isinstance(raw_run, (dict, CommentedMap)):
            return str(raw_run)
    return default_id


def _parse_steps(
    raw_steps: Any, path: str, span: diagnostics.SourceSpan, diags: list[diagnostics.Diagnostic]
) -> tuple[LegacyStep, ...]:
    if raw_steps is None:
        return ()
    steps: list[LegacyStep] = []
    if isinstance(raw_steps, (dict, CommentedMap)):
        for idx, (raw_k, body) in enumerate(raw_steps.items(), start=1):
            key = str(raw_k)
            target = _step_target(key, body)
            steps.append(_parse_step_body(idx, key, target, body, path, _span_of(raw_steps, path, raw_k, True), diags))
        return tuple(steps)
    if isinstance(raw_steps, (list, CommentedSeq)):
        for idx, entry in enumerate(raw_steps, start=1):
            espan = _span_of(raw_steps, path, idx - 1)
            if isinstance(entry, str):
                steps.append(LegacyStep(idx, entry, entry, {}, {}, (), "dotproduct", None, None, {}, espan))
            elif isinstance(entry, (dict, CommentedMap)):
                if "id" in entry:
                    sid = str(entry["id"])
                    target = _step_target(sid, entry)
                    steps.append(_parse_step_body(idx, sid, target, entry, path, espan, diags))
                elif len(entry) == 1:
                    raw_k = next(iter(entry.keys()))
                    key = str(raw_k)
                    body = entry[raw_k]
                    target = _step_target(key, body)
                    steps.append(_parse_step_body(idx, key, target, body, path, espan, diags))
                else:
                    diags.append(diag_err(diagnostics.Code.E102, "Ambiguous list step entry without `id:`",
                                 "Use `- id: step_name` or `- step_name: { ... }`.", espan))
            else:
                diags.append(diag_err(diagnostics.Code.E102, "Invalid step entry in `steps:` list",
                             "Write each step as a name or mapping.", espan))
        return tuple(steps)
    diags.append(diag_err(diagnostics.Code.E102, "`steps:` must be a list or mapping",
                 "Define steps as a list or mapping.", span))
    return ()


def _parse_step_overrides(
    raw_steps: Any, path: str, diags: list[diagnostics.Diagnostic]
) -> tuple[LegacyStepOverride, ...]:
    if not isinstance(raw_steps, (dict, CommentedMap)):
        return ()
    overrides: list[LegacyStepOverride] = []
    for raw_k, body in raw_steps.items():
        kspan = _span_of(raw_steps, path, raw_k, True)
        key_str = str(raw_k).strip()
        ov_index: int | None
        ov_name: str
        if "(" in key_str or ")" in key_str or "," in key_str:
            m = _LegacyYaml._STEP_OVERRIDE_RE.match(key_str)
            if m is None or int(m.group(1)) < 1:
                diags.append(
                    diag_err(
                        diagnostics.Code.E102,
                        f"Malformed `wic: steps:` key {raw_k!r}",
                        "Use `(index, step_id)` with 1-based step index or a plain step id.",
                        kspan,
                    )
                )
                continue
            ov_index = int(m.group(1))
            ov_name = m.group(2).strip()
        elif not key_str or any(ch.isspace() for ch in key_str):
            diags.append(
                diag_err(
                    diagnostics.Code.E102,
                    f"Malformed `wic: steps:` key {raw_k!r}",
                    "Use `(index, step_id)` with 1-based step index or a plain step id.",
                    kspan,
                )
            )
            continue
        else:
            ov_index = None
            ov_name = key_str
        if body is None:
            overrides.append(LegacyStepOverride(ov_index, ov_name, {}, {}, None, None, {}, (), kspan))
            continue
        if not isinstance(body, (dict, CommentedMap)):
            diags.append(
                diag_err(
                    diagnostics.Code.E102,
                    f"`wic: steps:` entry {raw_k!r} must be a mapping",
                    "Write a mapping of `in:`, `out:`, or `wic:` overrides.",
                    kspan,
                )
            )
            continue
        in_ov = _parse_in_map(body.get("in"), path, _span_of(body, path, "in"), diags)
        out_ov = _parse_out_spec(body.get("out"), path, _span_of(body, path, "out"), diags)
        ns: str | None = None
        impl: str | None = None
        inf_rules: dict[str, str] = {}
        nested: tuple[LegacyStepOverride, ...] = ()
        sub_wic = body.get("wic")
        ov_title = _graphviz_title(sub_wic)
        if isinstance(sub_wic, (dict, CommentedMap)):
            if sub_wic.get("namespace") is not None:
                ns = str(sub_wic["namespace"])
            if sub_wic.get("implementation") is not None:
                impl = str(sub_wic["implementation"])
            if isinstance(raw_inf := sub_wic.get("inference"), (dict, CommentedMap)):
                inf_rules = {str(k): str(v) for k, v in raw_inf.items()}
            nested = _parse_step_overrides(sub_wic.get("steps"), path, diags)
        overrides.append(
            LegacyStepOverride(
                ov_index,
                ov_name,
                in_ov,
                out_ov,
                ns,
                impl,
                inf_rules,
                nested,
                _span_of(raw_steps, path, raw_k, True),
                ov_title,
            )
        )
    return tuple(overrides)


def _iter_port_decls(
    raw_ports: Any, section: str, path: str, diags: list[diagnostics.Diagnostic]
) -> list[tuple[str, Any, diagnostics.SourceSpan]]:
    if raw_ports is None:
        return []
    if isinstance(raw_ports, (dict, CommentedMap)):
        return [(str(k), spec, _span_of(raw_ports, path, k, True)) for k, spec in raw_ports.items()]
    if isinstance(raw_ports, (list, CommentedSeq)):
        entries: list[tuple[str, Any, diagnostics.SourceSpan]] = []
        for idx, item in enumerate(raw_ports):
            ispan = _span_of(raw_ports, path, idx)
            if isinstance(item, (dict, CommentedMap)) and isinstance(item.get("id"), str) and item["id"].strip():
                entries.append((item["id"].strip(), item, ispan))
            else:
                diags.append(diag_err(
                    diagnostics.Code.E102,
                    f"List entry in `{section}:` must be a mapping with `id:`",
                    f"Add `id: <name>` to each `{section}:` list entry.",
                    ispan,
                ))
        return entries
    diags.append(diag_err(
        diagnostics.Code.E102,
        f"Top-level `{section}:` must be a mapping or list",
        f"Declare `{section}:` as a YAML mapping or CWL list of `{{id: ...}}` entries.",
        _span_of(raw_ports, path),
    ))
    return []


def _parse_inputs(
    raw_inputs: Any, namespaces: Mapping[str, str], path: str, diags: list[diagnostics.Diagnostic]
) -> tuple[LegacyInputDecl, ...]:
    decls: list[LegacyInputDecl] = []
    for pname, spec, span in _iter_port_decls(raw_inputs, "inputs", path, diags):
        if isinstance(spec, (dict, CommentedMap)):
            fmts = _LegacyYaml.extract_formats(spec.get("format"), namespaces)
            typ = _LegacyYaml.parse_cwl_type(spec.get("type"), fmts, span, diags)
            if "default" in spec:
                raw_def = _LegacyYaml.plain_python(spec.get("default"))
                if raw_def is None:
                    if not types.is_opt(typ):
                        typ = types.opt_t(typ)
                    default: Any = abt.InjVal("Null", abt.UNIT_VAL)
                else:
                    default = raw_def
            else:
                default = None
        else:
            fmts = ()
            typ = _LegacyYaml.parse_cwl_type(spec, fmts, span, diags)
            default = None
        decls.append(LegacyInputDecl(pname, typ, fmts, default, span))
    return tuple(decls)


def _parse_outputs(
    raw_outputs: Any, namespaces: Mapping[str, str], path: str, diags: list[diagnostics.Diagnostic]
) -> tuple[LegacyOutputDecl, ...]:
    decls: list[LegacyOutputDecl] = []
    for pname, spec, span in _iter_port_decls(raw_outputs, "outputs", path, diags):
        if isinstance(spec, (dict, CommentedMap)):
            fmts = _LegacyYaml.extract_formats(spec.get("format"), namespaces)
            raw_t = spec.get("type")
            typ = _LegacyYaml.parse_cwl_type(raw_t, fmts, span, diags) if raw_t is not None else None
            src_raw = spec.get("outputSource")
            source = str(src_raw) if src_raw is not None else None
        else:
            fmts = ()
            typ = None
            source = str(spec) if isinstance(spec, str) else None
        decls.append(LegacyOutputDecl(pname, typ, fmts, source, span))
    return tuple(decls)


def _parse_doc_node(
    doc: Any, path: str, parent_ns: Mapping[str, str], diags: list[diagnostics.Diagnostic]
) -> LegacyDoc:
    root_span = _span_of(doc, path)
    if not isinstance(doc, (dict, CommentedMap)):
        diags.append(diag_err(diagnostics.Code.E102, "Legacy 0.0.1 document must be a YAML mapping",
                     "Provide a mapping with `steps:` or `wic:`.", root_span))
        return LegacyDoc(path, (), (), (), WicMeta(), parent_ns, root_span)
    if "requirements" in doc or "hints" in doc:
        bad = "requirements" if "requirements" in doc else "hints"
        diags.append(
            diag_err(
                diagnostics.Code.E102,
                f"Top-level raw CWL `{bad}:` in 0.0.1 `.wic` is removed",
                "Migrate to 0.2.0 (`workflow:` / `needs:`) or author a `.cwl` file.",
                _span_of(doc, path, bad, True),
            )
        )
    ns = dict(parent_ns)
    if isinstance(raw_ns := doc.get("$namespaces"), (dict, CommentedMap)):
        for k, v in raw_ns.items():
            ns[str(k)] = str(v)

    inputs = _parse_inputs(doc.get("inputs"), ns, path, diags)
    outputs = _parse_outputs(doc.get("outputs"), ns, path, diags)
    steps = _parse_steps(doc.get("steps"), path, _span_of(doc, path, "steps"), diags)

    meta_ns: str | None = None
    meta_impl: str | None = None
    default_impl: str | None = None
    impls: dict[str, LegacyDoc] = {}
    step_overrides: tuple[LegacyStepOverride, ...] = ()
    raw_wic = doc.get("wic")
    meta_title = _graphviz_title(raw_wic)
    if isinstance(raw_wic, (dict, CommentedMap)):
        if raw_wic.get("namespace") is not None:
            meta_ns = str(raw_wic["namespace"])
        if raw_wic.get("implementation") is not None:
            meta_impl = str(raw_wic["implementation"])
        if raw_wic.get("default_implementation") is not None:
            default_impl = str(raw_wic["default_implementation"])
        if isinstance(raw_impls := raw_wic.get("implementations"), (dict, CommentedMap)):
            for impl_name, impl_body in raw_impls.items():
                impls[str(impl_name)] = _parse_doc_node(impl_body, path, ns, diags)
        step_overrides = _parse_step_overrides(raw_wic.get("steps"), path, diags)

    meta = WicMeta(meta_ns, meta_impl, default_impl, impls, step_overrides, meta_title)
    return LegacyDoc(path, inputs, outputs, steps, meta, ns, root_span)


def parse_legacy_wic(
    text: str, path: str = "<string>"
) -> tuple[LegacyDoc | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse a 0.0.1 `.wic` document (`steps:` or `wic:` root) into a `LegacyDoc` AST."""
    raw, load_diags = _LegacyYaml.load_raw(text, path)
    if load_diags:
        return None, load_diags
    diags: list[diagnostics.Diagnostic] = []
    _LegacyYaml.check_forbidden_tags(raw, path, diags, _span_of(raw, path))
    doc = _parse_doc_node(raw, path, {}, diags)
    if any(d.severity is diagnostics.Severity.ERROR for d in diags):
        return None, tuple(diags)
    return doc, tuple(diags)
