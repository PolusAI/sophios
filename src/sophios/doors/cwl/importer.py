"""CWL importer backed by `cwl-utils`: declarative §3.5 CLTs -> ExecTask; JS/Workflow/Expr -> Opaque('cwl')."""
from collections.abc import Mapping, Sequence
import math
from pathlib import Path
import re
from typing import Any
from cwl_utils.parser import cwl_v1_2, load_document_by_string
from ruamel.yaml import YAML
from schema_salad.fetcher import DefaultFetcher

from sophios import diagnostics
from sophios.doors.protocols import file_uri_to_path, sanitize_ident
from sophios.kernel import abt, statics, types

__all__ = ["CwlImporter", "EdamCodec"]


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
        """Convert a CWL `format` IRI (or list of IRIs) into a Sophios slash path, or None."""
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
    def to_edam(cls, fmt: str | None) -> str | None:
        """Convert a Sophios slash format path to an EDAM IRI when mapped, else None."""
        if not fmt:
            return None
        if fmt in cls._FMT_TO_EDAM:
            return cls._FMT_TO_EDAM[fmt]
        if fmt.startswith("edam/format_"):
            return f"https://edamontology.org/{fmt.removeprefix('edam/')}"
        return None


class CwlImporter:
    """Import CWL v1.0/v1.1/v1.2 documents via `cwl-utils` into Kernel `ExecTask` or `OpaqueTask('cwl')`."""

    dialect: str = "cwl"
    _PARAM_REF_RE = re.compile(
        r"\$\((inputs|runtime)\.([A-Za-z_][A-Za-z0-9_-]*)(?:\.(path|basename|nameroot|nameext))?\)"
    )
    _ANY_EXPR_RE = re.compile(r"\$\{|\$\(")
    _ESCAPED_EXPR_RE = re.compile(r"\\+\$[\(\{]")
    _IGNORED_META_ATTRS: frozenset[str] = frozenset(
        ("loadingOptions", "extension_fields", "id", "label", "doc", "name"))
    _ALLOWED_TOOL_ATTRS: frozenset[str] = frozenset((
        "cwlVersion", "class_", "baseCommand", "arguments", "inputs", "outputs",
        "requirements", "hints", "stdin", "stdout", "stderr",
    ))
    _ALLOWED_INPUT_ATTRS: frozenset[str] = frozenset(("type_", "format", "secondaryFiles", "default", "inputBinding"))
    _ALLOWED_BINDING_ATTRS: frozenset[str] = frozenset(("position", "prefix", "separate", "valueFrom", "shellQuote"))
    _ALLOWED_OUTPUT_ATTRS: frozenset[str] = frozenset(("type_", "format", "secondaryFiles", "outputBinding"))
    _ALLOWED_OB_ATTRS: frozenset[str] = frozenset(("glob",))
    _SCALAR_MAP: dict[str, types.Type] = {
        "boolean": types.BOOL,
        "int": types.INT,
        "long": types.INT,
        "float": types.FLOAT,
        "double": types.FLOAT,
        "string": types.STRING,
        "null": types.UNIT,
        "Any": types.ANY,
    }
    _UNION_LABELS: dict[type, str] = {
        types.BoolT: "Bool",
        types.IntT: "Int",
        types.FloatT: "Float",
        types.StringT: "String",
        types.FileT: "File",
        types.DirT: "Dir",
        types.ListT: "List",
        types.MapT: "Map",
    }

    def load(
        self, path: Path, ref: str, span: diagnostics.SourceSpan | None = None
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        """Load `path` with `cwl-utils` and lower to `ExecTask` (declarative) or `OpaqueTask('cwl')`."""
        del ref
        if not path.exists():
            return None, (
                diagnostics.Diagnostic(
                    diagnostics.Severity.ERROR,
                    diagnostics.Code.E104,
                    f"Missing CWL file {str(path)!r}",
                    fix="Check the `.cwl` file path.",
                    span=span,
                ),
            )
        try:
            resolved = path.resolve()
            raw_text = resolved.read_text(encoding="utf-8")
        except OSError as exc:
            return None, (
                diagnostics.Diagnostic(
                    diagnostics.Severity.ERROR,
                    diagnostics.Code.E104,
                    f"Cannot read CWL file {path.name!r}",
                    fix="Check file permissions and path.",
                    span=span,
                    upstream=str(exc),
                ),
            )
        return self.load_string(
            raw_text,
            sanitize_ident(path.stem),
            base_dir=resolved.parent,
            source_path=resolved,
            span=span,
        )

    def load_string(
        self,
        raw_text: str,
        name: str,
        *,
        base_dir: Path | None = None,
        source_path: Path | None = None,
        span: diagnostics.SourceSpan | None = None,
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        """Parse CWL YAML/JSON text via `cwl-utils` and lower to `ExecTask` or `OpaqueTask('cwl')`."""
        anchor_dir = (base_dir or (source_path.parent if source_path is not None else Path.cwd())).resolve()
        fake_path = source_path.resolve() if source_path is not None else (anchor_dir / f"{name}.cwl")
        real_uri = fake_path.as_uri()

        class _InMemoryFetcher(DefaultFetcher):
            def fetch_text(self, url: str, content_types: list[str] | None = None) -> str:
                if url.split("#", 1)[0] == real_uri:
                    return raw_text
                return super().fetch_text(url, content_types)

            def check_exists(self, url: str) -> bool:
                if url.split("#", 1)[0] == real_uri or url.startswith(("http://", "https://")):
                    return True
                return super().check_exists(url)

        try:
            loading_opts = cwl_v1_2.LoadingOptions(
                fetcher=_InMemoryFetcher({}, None),
                fileuri=real_uri,
                baseuri=anchor_dir.as_uri(),
            )
            doc = load_document_by_string(raw_text, real_uri, loading_opts)
        except Exception as exc:  # noqa: BLE001 — upstream cwl-utils errors wrapped under E103
            label = source_path.name if source_path is not None else f"{name}.cwl"
            return None, (
                diagnostics.Diagnostic(
                    diagnostics.Severity.ERROR,
                    diagnostics.Code.E103,
                    f"Invalid CWL document {label!r}",
                    fix="Fix CWL syntax or schema errors.",
                    span=span,
                    upstream=str(exc),
                ),
            )
        clean_name = sanitize_ident(name)
        payload: dict[str, Any] = {"text": raw_text}
        if source_path is not None:
            payload["path"] = str(source_path.resolve())
        if isinstance(doc, list):
            main_doc = self._pick_graph_main(doc)
            if main_doc is None:
                return abt.OpaqueTask(clean_name, "cwl", payload, (), ()), ()
            doc = main_doc
        cls_name = type(doc).__name__
        payload["is_workflow"] = cls_name == "Workflow"
        null_defaults = self._raw_null_default_ports(raw_text)
        inputs, in_opaque = self._extract_inputs(getattr(doc, "inputs", None) or (), null_defaults, anchor_dir)
        outputs, out_opaque = self._extract_outputs(getattr(doc, "outputs", None) or ())
        container, needs, req_opaque = self._extract_requirements(doc)
        if cls_name != "CommandLineTool" or in_opaque or out_opaque or req_opaque:
            return self._opaque(clean_name, payload, inputs, outputs, container, needs), ()
        task = self._try_exec_task(clean_name, doc, inputs, outputs, container, needs)
        if task is None or statics.check_task(task):
            return self._opaque(clean_name, payload, inputs, outputs, container, needs), ()
        return task, ()

    @classmethod
    def _pick_graph_main(cls, items: Sequence[Any]) -> Any | None:
        for item in items:
            raw_id = str(getattr(item, "id", "") or "")
            if raw_id.endswith("#main") or raw_id == "main":
                return item
        for item in items:
            if type(item).__name__ == "Workflow":
                return item
        return items[0] if len(items) == 1 else None

    @classmethod
    def _short_id(cls, raw: Any) -> str:
        text = str(raw or "")
        if "#" in text:
            text = text.rsplit("#", 1)[-1]
        if "/" in text:
            text = text.rsplit("/", 1)[-1]
        return text

    @classmethod
    def _union_label(cls, typ: types.Type) -> str:
        if (lbl := cls._UNION_LABELS.get(type(typ))) is not None:
            return lbl
        if isinstance(typ, types.RecordT):
            return "Unit" if not typ.items else "Record"
        if isinstance(typ, types.SumT):
            return "Opt" if types.is_opt(typ) else ("Enum" if types.is_enum(typ) else "Sum")
        return "Any"

    @classmethod
    def _parse_secondary_files(cls, raw: Any) -> tuple[frozenset[str], bool]:
        if raw is None:
            return frozenset(), False
        items = raw if isinstance(raw, list) else [raw]
        suffixes: set[str] = set()
        for it in items:
            pat = it if isinstance(it, str) else getattr(it, "pattern", None)
            req = getattr(it, "required", None)
            if not isinstance(pat, str) or req is False or "^" in pat or "?" in pat or cls._ANY_EXPR_RE.search(pat):
                return frozenset(), True
            if not pat.startswith("."):
                return frozenset(), True
            suffixes.add(pat)
        return frozenset(suffixes), False

    @classmethod
    def _only_allowed_attrs(cls, obj: Any, allowed: frozenset[str]) -> bool:
        """Return False if any populated CWL schema attribute on `obj` is outside `allowed`."""
        permitted = allowed | cls._IGNORED_META_ATTRS
        for key, val in vars(obj).items():
            if key in permitted or key.startswith("_"):
                continue
            if val is None or val is False or val == [] or val == {}:
                continue
            return False
        return True

    @classmethod
    def _cwl_type(
        cls,
        raw: Any,
        fmt: Any = None,
        sec: Any = None,
    ) -> tuple[types.Type, bool]:
        comps, sec_opaque = cls._parse_secondary_files(sec)
        if isinstance(raw, str):
            if raw == "File":
                return types.FileT(fmt=EdamCodec.to_fmt(fmt), companions=comps), sec_opaque
            if raw == "Directory":
                return types.DirT(fmt=EdamCodec.to_fmt(fmt)), sec_opaque
            if raw == "stdin":
                return types.FileT(fmt=EdamCodec.to_fmt(fmt), companions=comps), True
            if raw in cls._SCALAR_MAP:
                return cls._SCALAR_MAP[raw], sec_opaque or (raw == "Any")
            return types.ANY, True
        if isinstance(raw, list):
            nullable = any(x == "null" for x in raw)
            non_null: list[types.Type] = []
            opaque = sec_opaque
            for item in raw:
                if item == "null":
                    continue
                kt, sub_op = cls._cwl_type(item, fmt, sec)
                opaque = opaque or sub_op
                if kt not in non_null:
                    non_null.append(kt)
            if not non_null:
                return types.UNIT, opaque
            if len(non_null) == 1:
                inner = non_null[0]
                return (types.opt_t(inner) if nullable else inner), opaque
            arms: dict[str, types.Type] = {}
            for idx, member in enumerate(non_null):
                lbl = cls._union_label(member)
                if lbl in arms:
                    lbl = f"Arm{idx}"
                arms[lbl] = member
            union_t = types.SumT(arms)
            return (types.opt_t(union_t) if nullable else union_t), opaque
        tname = type(raw).__name__
        if "ArraySchema" in tname:
            elem, sub_op = cls._cwl_type(getattr(raw, "items", "Any"), fmt, sec)
            has_ib = getattr(raw, "inputBinding", None) is not None
            return types.ListT(elem), sec_opaque or sub_op or has_ib
        if "EnumSchema" in tname:
            syms = [cls._short_id(s) for s in (getattr(raw, "symbols", None) or ())]
            has_ib = getattr(raw, "inputBinding", None) is not None
            if syms:
                return types.enum_t(*dict.fromkeys(syms)), sec_opaque or has_ib
            return types.STRING, True
        if "RecordSchema" in tname:
            fmap: dict[str, types.Type] = {}
            opaque = sec_opaque or getattr(raw, "inputBinding", None) is not None
            for fld in getattr(raw, "fields", None) or ():
                fname = cls._short_id(getattr(fld, "name", ""))
                ft, fop = cls._cwl_type(
                    getattr(fld, "type_", "Any"),
                    getattr(fld, "format", None),
                    getattr(fld, "secondaryFiles", None),
                )
                fld_ib = getattr(fld, "inputBinding", None) is not None
                opaque = opaque or fop or fld_ib
                if fname:
                    fmap[fname] = ft
            return types.RecordT(fmap), opaque
        return types.ANY, True

    @staticmethod
    def _normalize_default_loc(loc: str, base_dir: Path | None) -> str:
        if loc.startswith("file://"):
            return file_uri_to_path(loc)
        if "://" not in loc and not Path(loc).is_absolute() and base_dir is not None:
            cand = base_dir / loc
            if cand.exists():
                return str(cand.resolve())
        return loc

    @classmethod
    def _coerce_default(cls, raw: Any, typ: types.Type, base_dir: Path | None = None) -> abt.Val | None:
        if raw is None:
            return abt.InjVal("Null", abt.UNIT_VAL) if (isinstance(typ, types.SumT) and types.is_opt(typ)) else None
        if isinstance(typ, types.SumT) and types.is_opt(typ):
            inner = cls._coerce_default(raw, typ.arms["Some"], base_dir)
            return abt.InjVal("Some", inner) if inner is not None else None
        if isinstance(typ, types.SumT) and types.is_enum(typ) and isinstance(raw, str):
            return abt.InjVal(raw, abt.UNIT_VAL) if raw in typ.arms else None
        if isinstance(typ, types.BoolT) and isinstance(raw, bool):
            return abt.BoolVal(raw)
        if isinstance(typ, types.IntT) and isinstance(raw, int) and not isinstance(raw, bool):
            return abt.IntVal(raw)
        if isinstance(typ, types.FloatT) and isinstance(raw, (int, float)) and not isinstance(raw, bool):
            fv = float(raw)
            return abt.FloatVal(fv) if math.isfinite(fv) else None
        if isinstance(typ, types.StringT) and isinstance(raw, str):
            return abt.StringVal(raw)
        if isinstance(typ, types.ListT) and isinstance(raw, list):
            vals = [v for it in raw if (v := cls._coerce_default(it, typ.elem, base_dir)) is not None]
            return abt.ListVal(tuple(vals)) if len(vals) == len(raw) else None
        if isinstance(typ, types.FileT):
            if isinstance(raw, str):
                loc: Any = raw
                bn: Any = None
            elif isinstance(raw, Mapping):
                if raw.get("contents") is not None or raw.get("secondaryFiles"):
                    return None
                loc = raw.get("location") or raw.get("path")
                bn = raw.get("basename")
            else:
                if getattr(raw, "contents", None) is not None or getattr(raw, "secondaryFiles", None):
                    return None
                loc = getattr(raw, "location", None) or getattr(raw, "path", None)
                bn = getattr(raw, "basename", None)
            if isinstance(loc, str) and loc:
                norm_loc = cls._normalize_default_loc(loc, base_dir)
                return abt.FileVal(
                    loc=norm_loc,
                    basename=bn if isinstance(bn, str) and bn else Path(norm_loc).name,
                    fmt=typ.fmt,
                    enc=typ.enc,
                )
        if isinstance(typ, types.DirT):
            if isinstance(raw, str):
                loc = raw
            elif isinstance(raw, Mapping):
                if raw.get("listing"):
                    return None
                loc = raw.get("location") or raw.get("path")
            else:
                if getattr(raw, "listing", None):
                    return None
                loc = getattr(raw, "location", None) or getattr(raw, "path", None)
            if isinstance(loc, str) and loc:
                return abt.DirVal(loc=cls._normalize_default_loc(loc, base_dir), fmt=typ.fmt)
        if isinstance(typ, types.RecordT) and isinstance(raw, Mapping):
            fvals: dict[str, abt.Val] = {}
            for fn, ft in typ.items:
                if fn not in raw:
                    return None
                fv_rec = cls._coerce_default(raw[fn], ft, base_dir)
                if fv_rec is None:
                    return None
                fvals[fn] = fv_rec
            return abt.RecordVal(fvals)
        return None

    @classmethod
    def _raw_null_default_ports(cls, raw_text: str) -> frozenset[str]:
        """Return input port names whose raw CWL YAML explicitly declares `default: null`."""
        try:
            parsed = YAML(typ="safe").load(raw_text)
        except Exception:  # noqa: BLE001 — syntax already checked by cwl-utils
            return frozenset()
        if not isinstance(parsed, Mapping):
            return frozenset()
        doc: Mapping[str, Any] = parsed
        if "$graph" in parsed and isinstance(parsed["$graph"], list):
            for entry in parsed["$graph"]:
                if isinstance(entry, Mapping) and (entry.get("id") == "#main" or entry.get("class") == "Workflow"):
                    doc = entry
                    break
        sec = doc.get("inputs")
        found: set[str] = set()
        if isinstance(sec, Mapping):
            for k, v in sec.items():
                if isinstance(v, Mapping) and "default" in v and v["default"] is None:
                    found.add(cls._short_id(k))
        elif isinstance(sec, list):
            for item in sec:
                if isinstance(item, Mapping) and "id" in item and "default" in item and item["default"] is None:
                    found.add(cls._short_id(item["id"]))
        return frozenset(found)

    @classmethod
    def _extract_inputs(
        cls,
        raw_inputs: Sequence[Any],
        null_defaults: frozenset[str] = frozenset(),
        base_dir: Path | None = None,
    ) -> tuple[tuple[abt.PortDecl, ...], bool]:
        ports: list[abt.PortDecl] = []
        opaque = False
        for inp in raw_inputs:
            pname = cls._short_id(getattr(inp, "id", ""))
            kt, sub_op = cls._cwl_type(
                getattr(inp, "type_", "Any"),
                getattr(inp, "format", None),
                getattr(inp, "secondaryFiles", None),
            )
            opaque = opaque or sub_op
            if not cls._only_allowed_attrs(inp, cls._ALLOWED_INPUT_ATTRS):
                opaque = True
            if pname in null_defaults:
                if not (isinstance(kt, types.SumT) and types.is_opt(kt)):
                    kt = types.opt_t(kt)
                default_val: abt.Val | None = abt.InjVal("Null", abt.UNIT_VAL)
            else:
                raw_def = getattr(inp, "default", None)
                if raw_def is not None:
                    default_val = cls._coerce_default(raw_def, kt, base_dir)
                    if default_val is None:
                        opaque = True
                else:
                    default_val = None
            ports.append(abt.PortDecl(pname, kt, default_val))
        return tuple(ports), opaque

    @classmethod
    def _extract_outputs(cls, raw_outputs: Sequence[Any]) -> tuple[tuple[tuple[str, types.Type, Any], ...], bool]:
        outs: list[tuple[str, types.Type, Any]] = []
        opaque = False
        for out in raw_outputs:
            oname = cls._short_id(getattr(out, "id", ""))
            raw_t = getattr(out, "type_", "Any")
            if raw_t in ("stdout", "stderr"):
                outs.append((oname, types.FileT(), out))
                continue
            kt, sub_op = cls._cwl_type(
                raw_t,
                getattr(out, "format", None),
                getattr(out, "secondaryFiles", None),
            )
            opaque = opaque or sub_op
            outs.append((oname, kt, out))
        return tuple(outs), opaque

    @classmethod
    def _parse_template(cls, text: str, known_inputs: frozenset[str]) -> abt.Template | None:
        if cls._ESCAPED_EXPR_RE.search(text):
            return None
        parts: list[str | abt.PortRef] = []
        pos = 0
        for m in cls._PARAM_REF_RE.finditer(text):
            if m.start() > pos:
                chunk = text[pos:m.start()]
                if cls._ANY_EXPR_RE.search(chunk):
                    return None
                parts.append(chunk)
            root, name, prop = m.group(1), m.group(2), m.group(3)
            if root == "runtime":
                if name not in ("cores", "ram") or prop is not None:
                    return None
                parts.append(abt.PortRef("runtime", "cores" if name == "cores" else "memory"))
            else:
                if name not in known_inputs:
                    return None
                parts.append(abt.PortRef(name, None if prop == "path" else prop))
            pos = m.end()
        tail = text[pos:]
        if cls._ANY_EXPR_RE.search(tail):
            return None
        if tail:
            parts.append(tail)
        return tuple(parts) if parts else ("",)

    @staticmethod
    def _is_cuda(req: Any) -> bool:
        if isinstance(req, Mapping):
            return str(req.get("class", "")).endswith("CUDARequirement")
        if type(req).__name__.endswith("CUDARequirement"):
            return True
        class_ = getattr(req, "class_", None)
        return isinstance(class_, str) and class_.endswith("CUDARequirement")

    @staticmethod
    def _cuda_value(req: Any, key: str) -> Any:
        if isinstance(req, Mapping):
            return req.get(key)
        value = getattr(req, key, None)
        if value is not None:
            return value
        ext = getattr(req, "extension_fields", None)
        if isinstance(ext, Mapping):
            return ext.get(key)
        return None

    @staticmethod
    def _whole_count(value: Any) -> int | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            return None
        return math.ceil(float(value))

    @staticmethod
    def _scheduler_text(value: Any) -> tuple[str | None, bool]:
        """Return `(text, foreign)`. A blank is absent. Anything else is foreign."""
        if value is None:
            return None, False
        if isinstance(value, str):
            if not value.strip():
                return None, False
            return value, False
        return None, True

    @classmethod
    def _extract_requirements(cls, doc: Any) -> tuple[str | None, abt.Needs, bool]:
        raw_hints = list(getattr(doc, "hints", None) or ())
        raw_reqs = list(getattr(doc, "requirements", None) or ())
        # Hints first so a requirement overrides a hint. ResourceRequirement and
        # CUDARequirement follow cwltool `get_requirement`: last in requirements, else last in hints.
        reqs = raw_hints + raw_reqs
        active_res = next(
            (r for r in reversed(raw_reqs) if type(r).__name__ == "ResourceRequirement"),
            next((r for r in reversed(raw_hints) if type(r).__name__ == "ResourceRequirement"), None),
        )
        active_cuda = next(
            (r for r in reversed(raw_reqs) if cls._is_cuda(r)),
            next((r for r in reversed(raw_hints) if cls._is_cuda(r)), None),
        )
        container: str | None = None
        cores: int | None = None
        memory: int | None = None
        disk: int | None = None
        gpus: int | None = None
        time_s: int | None = None
        network: bool | None = None
        env_pairs: list[tuple[str, abt.Template]] = []
        opaque = False
        known = frozenset(cls._short_id(getattr(i, "id", "")) for i in (getattr(doc, "inputs", None) or ()))
        for req in reqs:
            rname = type(req).__name__
            if rname == "DockerRequirement":
                pull = getattr(req, "dockerPull", None)
                if isinstance(pull, str) and pull:
                    container = pull
            elif rname == "ResourceRequirement":
                for min_attr, max_attr in (("coresMin", "coresMax"), ("ramMin", "ramMax"), ("outdirMin", "outdirMax")):
                    for attr in (min_attr, max_attr):
                        v = getattr(req, attr, None)
                        if v is not None and not (isinstance(v, (int, float)) and not isinstance(v, bool)):
                            opaque = True
            elif rname == "ToolTimeLimit":
                tl = getattr(req, "timelimit", None)
                if isinstance(tl, (int, float)) and not isinstance(tl, bool) and tl > 0:
                    time_s = math.ceil(float(tl))
                elif tl is not None:
                    opaque = True
            elif rname == "NetworkAccess":
                na = getattr(req, "networkAccess", None)
                if isinstance(na, bool):
                    network = na
                elif na is not None:
                    opaque = True
            elif rname == "EnvVarRequirement":
                for ev in getattr(req, "envDef", None) or ():
                    ename = getattr(ev, "envName", None)
                    eval_s = getattr(ev, "envValue", None)
                    if isinstance(ename, str) and isinstance(eval_s, str):
                        tmpl = cls._parse_template(eval_s, known)
                        if tmpl is None:
                            opaque = True
                        else:
                            env_pairs.append((ename, tmpl))
                    else:
                        opaque = True
            elif rname == "ShellCommandRequirement":
                opaque = True
            elif rname == "InlineJavascriptRequirement":
                if getattr(req, "expressionLib", None):
                    opaque = True
            elif rname in ("InitialWorkDirRequirement", "SoftwareRequirement"):
                pass
            elif cls._is_cuda(req):
                pass
            else:
                opaque = True
        # v1.0 had no NetworkAccess and allowed network; cwltool's upgrade to v1.1 turns it on the same way.
        if network is None and getattr(doc, "cwlVersion", None) == "v1.0":
            network = True

        if active_res is not None:
            for min_attr, max_attr, scale, target_kind in (
                ("coresMin", "coresMax", 1, "cores"),
                ("ramMin", "ramMax", 1024 * 1024, "mem"),
                ("outdirMin", "outdirMax", 1024 * 1024, "disk"),
            ):
                v_min = getattr(active_res, min_attr, None)
                v_max = getattr(active_res, max_attr, None)
                chosen: Any = None
                if isinstance(v_min, (int, float)) and not isinstance(v_min, bool):
                    chosen = v_min
                elif v_min is None and isinstance(v_max, (int, float)) and not isinstance(v_max, bool):
                    chosen = v_max
                if chosen is not None:
                    iv = math.ceil(float(chosen) * scale)
                    if target_kind == "cores":
                        cores = max(1, iv)
                    elif target_kind == "mem":
                        memory = max(1, iv)
                    else:
                        disk = max(1, iv)

        gpu_runtime: str | None = None
        gpu_capability: str | None = None
        if active_cuda is not None:
            g_min = cls._cuda_value(active_cuda, "cudaDeviceCountMin")
            if g_min is None:
                g_min = cls._cuda_value(active_cuda, "cudaDeviceCount")
            g_max = cls._cuda_value(active_cuda, "cudaDeviceCountMax")
            if g_min is not None:
                counted = cls._whole_count(g_min)
                if counted is None:
                    opaque = True
                else:
                    gpus = counted
            elif g_max is not None:
                counted = cls._whole_count(g_max)
                if counted is None:
                    opaque = True
                else:
                    gpus = counted
            else:
                gpus = 1
            gpu_runtime, bad_runtime = cls._scheduler_text(cls._cuda_value(active_cuda, "cudaVersionMin"))
            gpu_capability, bad_cap = cls._scheduler_text(cls._cuda_value(active_cuda, "cudaComputeCapability"))
            if bad_runtime or bad_cap:
                opaque = True

        needs = abt.Needs(
            cores=cores,
            memory_bytes=memory,
            disk_bytes=disk,
            gpus=gpus,
            time_seconds=time_s,
            network=network,
            env=tuple(env_pairs),
            gpu_runtime=gpu_runtime,
            gpu_capability=gpu_capability,
        )
        return container, needs, opaque

    @classmethod
    def _opaque(
        cls,
        name: str,
        payload: Mapping[str, Any],
        inputs: tuple[abt.PortDecl, ...],
        outputs: tuple[tuple[str, types.Type, Any], ...],
        container: str | None,
        needs: abt.Needs,
    ) -> abt.OpaqueTask:
        return abt.OpaqueTask(
            name=name,
            dialect="cwl",
            payload=dict(payload),
            inputs=inputs,
            outputs=tuple(abt.OutputDecl(oname, otyp) for oname, otyp, _ in outputs),
            container=container,
            needs=needs,
        )

    @classmethod
    def _extract_stages(cls, doc: Any, known: frozenset[str]) -> tuple[tuple[abt.Stage, ...], bool]:
        reqs = list(getattr(doc, "hints", None) or ()) + list(getattr(doc, "requirements", None) or ())
        stages: list[abt.Stage] = []
        for req in reqs:
            if type(req).__name__ != "InitialWorkDirRequirement":
                continue
            listing = getattr(req, "listing", None)
            if not isinstance(listing, list):
                return (), True
            for item in listing:
                if isinstance(item, str):
                    tmpl = cls._parse_template(item, known)
                    if tmpl is None or len(tmpl) != 1 or not isinstance(tmpl[0], abt.PortRef) or tmpl[0].field:
                        return (), True
                    stages.append(abt.StageInput(tmpl[0].port, (abt.PortRef(tmpl[0].port, "basename"),), False))
                    continue
                entry = getattr(item, "entry", None)
                entryname = getattr(item, "entryname", None)
                writable = bool(getattr(item, "writable", False))
                if not isinstance(entry, str):
                    return (), True
                et = cls._parse_template(entry, known)
                if et is None:
                    return (), True
                if len(et) == 1 and isinstance(et[0], abt.PortRef) and et[0].field is None:
                    as_t = (
                        cls._parse_template(entryname, known)
                        if isinstance(entryname, str)
                        else (abt.PortRef(et[0].port, "basename"),)
                    )
                    if as_t is None:
                        return (), True
                    stages.append(abt.StageInput(et[0].port, as_t, writable))
                else:
                    if not isinstance(entryname, str):
                        return (), True
                    nt = cls._parse_template(entryname, known)
                    if nt is None:
                        return (), True
                    stages.append(abt.StageText(nt, et))
        return tuple(stages), False

    @classmethod
    def _tmpl_to_word(cls, tmpl: abt.Template) -> abt.Word:
        if len(tmpl) == 1:
            p = tmpl[0]
            return abt.LitWord(p) if isinstance(p, str) else abt.HoleWord(p)
        return abt.JoinWord(tuple(abt.LitWord(p) if isinstance(p, str) else abt.HoleWord(p) for p in tmpl))

    @staticmethod
    def _fresh_binder(base: str, used: set[str]) -> str:
        clean = sanitize_ident(base)
        cand = f"_{clean}_v"
        idx = 2
        while cand in used:
            cand = f"_{clean}_v{idx}"
            idx += 1
        used.add(cand)
        return cand

    @classmethod
    def _rebind_port(cls, word: abt.Word, old_port: str, new_binder: str) -> abt.Word:
        match word:
            case abt.HoleWord(abt.PortRef(p, fld)) if p == old_port:
                return abt.HoleWord(abt.PortRef(new_binder, fld))
            case abt.JoinWord(parts):
                rebound = tuple(
                    abt.HoleWord(abt.PortRef(new_binder, p.ref.field))
                    if isinstance(p, abt.HoleWord) and p.ref.port == old_port
                    else p
                    for p in parts
                )
                return abt.JoinWord(rebound)
            case _:
                return word

    @classmethod
    def _binding_words(
        cls, pname: str, ptype: types.Type, binding: Any, known: frozenset[str], used_binders: set[str]
    ) -> tuple[abt.Word, ...] | None:
        if not cls._only_allowed_attrs(binding, cls._ALLOWED_BINDING_ATTRS):
            return None
        if getattr(binding, "shellQuote", None) is False:
            return None
        vf = getattr(binding, "valueFrom", None)
        prefix = getattr(binding, "prefix", None)
        separate = getattr(binding, "separate", True)
        if separate is None:
            separate = True
        val_word: abt.Word | None = None
        if vf is not None:
            if not isinstance(vf, str):
                return None
            tmpl = cls._parse_template(vf, known)
            if tmpl is None:
                return None
            val_word = cls._tmpl_to_word(tmpl)

        src_ref = abt.PortRef(pname)
        if isinstance(ptype, types.BoolT):
            if prefix is None or vf is not None:
                return None
            return (abt.FlagWord(src_ref, (abt.LitWord(str(prefix)),)),)
        if isinstance(ptype, types.SumT) and types.is_opt(ptype):
            inner_t = ptype.arms["Some"]
            if isinstance(inner_t, types.BoolT):
                if prefix is None or vf is not None:
                    return None
                return (abt.FlagWord(src_ref, (abt.LitWord(str(prefix)),)),)
            if isinstance(inner_t, types.ListT):
                if prefix is not None or vf is not None:
                    return None
                b_opt = cls._fresh_binder(pname, used_binders)
                b_item = cls._fresh_binder(f"{pname}_it", used_binders)
                rep = abt.RepeatWord(abt.PortRef(b_opt), b_item, (abt.HoleWord(abt.PortRef(b_item)),))
                return (abt.OptWord(src_ref, b_opt, (rep,)),)
            if isinstance(inner_t, types.RecordT) and vf is None:
                return None
            b_opt = cls._fresh_binder(pname, used_binders)
            bound_val = cls._rebind_port(
                val_word, pname, b_opt) if val_word is not None else abt.HoleWord(abt.PortRef(b_opt))
            words = cls._with_prefix(prefix, separate, bound_val)
            return (abt.OptWord(src_ref, b_opt, words),)
        if isinstance(ptype, types.ListT):
            if prefix is not None or vf is not None:
                return None
            b_item = cls._fresh_binder(pname, used_binders)
            return (abt.RepeatWord(src_ref, b_item, (abt.HoleWord(abt.PortRef(b_item)),)),)
        if isinstance(ptype, types.RecordT) and vf is None:
            return None
        plain_val = val_word if val_word is not None else abt.HoleWord(src_ref)
        return cls._with_prefix(prefix, separate, plain_val)

    @classmethod
    def _with_prefix(cls, prefix: Any, separate: bool, val_word: abt.Word) -> tuple[abt.Word, ...]:
        if prefix is None:
            return (val_word,)
        ps = str(prefix)
        if separate:
            return (abt.LitWord(ps), val_word)
        if isinstance(val_word, (abt.LitWord, abt.HoleWord)):
            return (abt.JoinWord((abt.LitWord(ps), val_word)),)
        if isinstance(val_word, abt.JoinWord):
            return (abt.JoinWord((abt.LitWord(ps), *val_word.parts)),)
        return (abt.LitWord(ps), val_word)

    @staticmethod
    def _binding_position(obj: Any) -> int | None:
        raw = getattr(obj, "position", None)
        if raw is None:
            return 0
        if isinstance(raw, bool) or not isinstance(raw, int):
            return None
        return raw

    @classmethod
    def _try_exec_task(
        cls,
        name: str,
        doc: Any,
        inputs: tuple[abt.PortDecl, ...],
        outputs: tuple[tuple[str, types.Type, Any], ...],
        container: str | None,
        needs: abt.Needs,
    ) -> abt.ExecTask | None:
        if not cls._only_allowed_attrs(doc, cls._ALLOWED_TOOL_ATTRS):
            return None
        known = frozenset(p.name for p in inputs)
        stages, st_opaque = cls._extract_stages(doc, known)
        if st_opaque:
            return None

        raw_bc = getattr(doc, "baseCommand", None)
        bc_words: list[abt.Word] = []
        if isinstance(raw_bc, str) and raw_bc:
            bc_words = [abt.LitWord(raw_bc)]
        elif isinstance(raw_bc, list):
            bc_words = [abt.LitWord(str(w)) for w in raw_bc if str(w)]

        # CWL v1.2 §4.1.3 sort key: (position, kind [0=argument, 1=input], arg_index, input_name).
        positioned: list[tuple[int, int, int, str, tuple[abt.Word, ...]]] = []
        for arg_idx, arg in enumerate(getattr(doc, "arguments", None) or ()):
            if isinstance(arg, str):
                tmpl = cls._parse_template(arg, known)
                if tmpl is None:
                    return None
                positioned.append((0, 0, arg_idx, "", (cls._tmpl_to_word(tmpl),)))
                continue
            if not cls._only_allowed_attrs(arg, cls._ALLOWED_BINDING_ATTRS) or getattr(arg, "shellQuote", None) is False:
                return None
            vf = getattr(arg, "valueFrom", None)
            if not isinstance(vf, str):
                return None
            tmpl = cls._parse_template(vf, known)
            if tmpl is None:
                return None
            pos_v = cls._binding_position(arg)
            if pos_v is None:
                return None
            prefix = getattr(arg, "prefix", None)
            sep = getattr(arg, "separate", True)
            words = cls._with_prefix(prefix, True if sep is None else bool(sep), cls._tmpl_to_word(tmpl))
            positioned.append((pos_v, 0, arg_idx, "", words))

        raw_in_map = {cls._short_id(getattr(i, "id", "")): i for i in (getattr(doc, "inputs", None) or ())}
        used_binders: set[str] = set(known) | {"runtime"}
        for p in inputs:
            raw_in = raw_in_map.get(p.name)
            binding = getattr(raw_in, "inputBinding", None) if raw_in is not None else None
            if binding is None:
                continue
            pos_v = cls._binding_position(binding)
            if pos_v is None:
                return None
            bwords = cls._binding_words(p.name, p.typ, binding, known, used_binders)
            if bwords is None:
                return None
            positioned.append((pos_v, 1, 0, p.name, bwords))

        positioned.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        arg_words: list[abt.Word] = []
        for _, _, _, _, ws in positioned:
            arg_words.extend(ws)

        if bc_words:
            cmd: abt.ExecCmd = abt.Command(bc_words[0], tuple(bc_words[1:] + arg_words), container)
        elif container is not None:
            cmd = abt.Entrypoint(container, tuple(arg_words))
        else:
            return None

        raw_stdin = getattr(doc, "stdin", None)
        stdin_ref: abt.PortRef | None = None
        if isinstance(raw_stdin, str):
            st_tmpl = cls._parse_template(raw_stdin, known)
            if st_tmpl is None or len(st_tmpl) != 1 or not isinstance(st_tmpl[0], abt.PortRef):
                return None
            stdin_ref = st_tmpl[0]

        stdout_t: abt.Template | None = None
        if isinstance(raw_out := getattr(doc, "stdout", None), str):
            stdout_t = cls._parse_template(raw_out, known)
            if stdout_t is None:
                return None

        stderr_t: abt.Template | None = None
        if isinstance(raw_err := getattr(doc, "stderr", None), str):
            stderr_t = cls._parse_template(raw_err, known)
            if stderr_t is None:
                return None

        out_decls: list[abt.OutputDecl] = []
        for oname, otyp, raw_out_obj in outputs:
            if not cls._only_allowed_attrs(raw_out_obj, cls._ALLOWED_OUTPUT_ATTRS):
                return None
            raw_t = getattr(raw_out_obj, "type_", None)
            if raw_t == "stdout":
                out_decls.append(abt.OutputDecl(oname, otyp, abt.StdoutCapture()))
                continue
            if raw_t == "stderr":
                out_decls.append(abt.OutputDecl(oname, otyp, abt.StderrCapture()))
                continue
            ob = getattr(raw_out_obj, "outputBinding", None)
            if ob is None or not cls._only_allowed_attrs(ob, cls._ALLOWED_OB_ATTRS):
                return None
            raw_glob = getattr(ob, "glob", None)
            if not isinstance(raw_glob, str):
                return None
            gt = cls._parse_template(raw_glob, known)
            if gt is None:
                return None
            out_decls.append(abt.OutputDecl(oname, otyp, abt.GlobCapture(gt)))

        return abt.ExecTask(
            name=name,
            inputs=inputs,
            outputs=tuple(out_decls),
            cmd=cmd,
            stdin=stdin_ref,
            stdout=stdout_t,
            stderr=stderr_t,
            stage=stages,
            needs=needs,
        )
