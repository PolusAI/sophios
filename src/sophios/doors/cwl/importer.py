"""CWL importer backed by `cwl-utils`: declarative §3.5 CLTs -> ExecTask; JS/Workflow/Expr -> Opaque('cwl')."""
from collections.abc import Mapping, Sequence
import math
from pathlib import Path
import re
from typing import Any
from cwl_utils.parser import load_document_by_uri

from sophios import diagnostics
from sophios.doors.protocols import sanitize_ident
from sophios.kernel import abt, statics, types

__all__ = ["CwlImporter", "EdamCodec"]


class EdamCodec:
    """Bidirectional mapping between EDAM IRIs and Sophios slash format paths (confined to doors/cwl)."""

    _EDAM_TO_FMT: dict[str, str] = {
        "http://edamontology.org/format_1930": "bio/fastq",
        "http://edamontology.org/format_1929": "bio/fasta",
        "http://edamontology.org/format_2572": "bio/bam",
        "http://edamontology.org/format_2573": "bio/sam",
        "http://edamontology.org/format_3462": "bio/cram",
        "http://edamontology.org/format_3016": "bio/vcf",
        "http://edamontology.org/format_1476": "chem/pdb",
        "http://edamontology.org/format_3814": "chem/sdf",
        "http://edamontology.org/format_3816": "chem/mol2",
        "http://edamontology.org/format_3591": "image/tiff",
        "http://edamontology.org/format_3603": "image/png",
        "http://edamontology.org/format_3752": "data/csv",
        "http://edamontology.org/format_3475": "data/tsv",
        "http://edamontology.org/format_3464": "data/json",
        "http://edamontology.org/format_2331": "report/html",
        "http://edamontology.org/format_2330": "text/plain",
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
            full = f"http://edamontology.org/{m.group(1)}"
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
            return f"http://edamontology.org/{fmt.removeprefix('edam/')}"
        return None


class CwlImporter:
    """Import CWL v1.0/v1.1/v1.2 documents via `cwl-utils` into Kernel `ExecTask` or `OpaqueTask('cwl')`."""

    dialect: str = "cwl"
    _PARAM_REF_RE = re.compile(
        r"\$\((inputs|runtime)\.([A-Za-z_][A-Za-z0-9_-]*)(?:\.(path|basename|nameroot|nameext))?\)"
    )
    _ANY_EXPR_RE = re.compile(r"\$\{|\$\(")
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
            raw_text = path.read_text(encoding="utf-8")
            doc = load_document_by_uri(path.resolve().as_uri())
        except Exception as exc:  # noqa: BLE001 — upstream cwl-utils errors wrapped under E103
            return None, (
                diagnostics.Diagnostic(
                    diagnostics.Severity.ERROR,
                    diagnostics.Code.E103,
                    f"Invalid CWL document {path.name!r}",
                    fix="Fix CWL syntax or schema errors.",
                    span=span,
                    upstream=str(exc),
                ),
            )
        name = sanitize_ident(path.stem)
        payload: dict[str, Any] = {"path": str(path.resolve()), "text": raw_text}
        if isinstance(doc, list):
            main_doc = self._pick_graph_main(doc)
            if main_doc is None:
                return abt.OpaqueTask(name, "cwl", payload, (), ()), ()
            doc = main_doc
        cls_name = type(doc).__name__
        payload["is_workflow"] = cls_name == "Workflow"
        inputs, in_opaque = self._extract_inputs(getattr(doc, "inputs", None) or ())
        outputs, out_opaque = self._extract_outputs(getattr(doc, "outputs", None) or ())
        container, needs, req_opaque = self._extract_requirements(doc)
        if cls_name != "CommandLineTool" or in_opaque or out_opaque or req_opaque:
            return self._opaque(name, payload, inputs, outputs, container, needs), ()
        task = self._try_exec_task(name, doc, inputs, outputs, container, needs)
        if task is None or statics.check_task(task):
            return self._opaque(name, payload, inputs, outputs, container, needs), ()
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
            return cls._SCALAR_MAP.get(raw, types.ANY), sec_opaque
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
            return types.ListT(elem), sec_opaque or sub_op
        if "EnumSchema" in tname:
            syms = [cls._short_id(s) for s in (getattr(raw, "symbols", None) or ())]
            if syms:
                return types.enum_t(*dict.fromkeys(syms)), sec_opaque
            return types.STRING, True
        if "RecordSchema" in tname:
            fmap: dict[str, types.Type] = {}
            opaque = sec_opaque
            for fld in getattr(raw, "fields", None) or ():
                fname = cls._short_id(getattr(fld, "name", ""))
                ft, fop = cls._cwl_type(
                    getattr(fld, "type_", "Any"),
                    getattr(fld, "format", None),
                    getattr(fld, "secondaryFiles", None),
                )
                opaque = opaque or fop
                if fname:
                    fmap[fname] = ft
            return types.RecordT(fmap), opaque
        return types.ANY, True

    @classmethod
    def _coerce_default(cls, raw: Any, typ: types.Type) -> abt.Val | None:
        if raw is None:
            return abt.InjVal("Null", abt.UNIT_VAL) if (isinstance(typ, types.SumT) and types.is_opt(typ)) else None
        if isinstance(typ, types.SumT) and types.is_opt(typ):
            inner = cls._coerce_default(raw, typ.arms["Some"])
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
            vals = [v for it in raw if (v := cls._coerce_default(it, typ.elem)) is not None]
            return abt.ListVal(tuple(vals)) if len(vals) == len(raw) else None
        return None

    @classmethod
    def _extract_inputs(cls, raw_inputs: Sequence[Any]) -> tuple[tuple[abt.PortDecl, ...], bool]:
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
            if getattr(inp, "loadContents", False):
                opaque = True
            raw_def = getattr(inp, "default", None)
            default_val = cls._coerce_default(raw_def, kt) if raw_def is not None else None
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
                parts.append(abt.PortRef(name, prop))
            pos = m.end()
        tail = text[pos:]
        if cls._ANY_EXPR_RE.search(tail):
            return None
        if tail:
            parts.append(tail)
        return tuple(parts) if parts else ("",)

    @classmethod
    def _extract_requirements(cls, doc: Any) -> tuple[str | None, abt.Needs, bool]:
        reqs = list(getattr(doc, "requirements", None) or ()) + list(getattr(doc, "hints", None) or ())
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
                if isinstance(pull, str) and pull and container is None:
                    container = pull
            elif rname == "ResourceRequirement":
                for attr, scale, target_kind in (
                    ("coresMin", 1, "cores"),
                    ("ramMin", 1024 * 1024, "mem"),
                    ("outdirMin", 1024 * 1024, "disk"),
                ):
                    v = getattr(req, attr, None)
                    if v is None:
                        continue
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        iv = math.ceil(float(v) * scale)
                        if target_kind == "cores":
                            cores = max(1, iv)
                        elif target_kind == "mem":
                            memory = max(1, iv)
                        else:
                            disk = max(1, iv)
                    else:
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
            elif rname == "InitialWorkDirRequirement":
                pass
            elif rname == "SoftwareRequirement":
                pass
            elif isinstance(req, Mapping) and str(req.get("class", "")).endswith("CUDARequirement"):
                g = req.get("cudaDeviceCountMin", req.get("cudaDeviceCount"))
                if isinstance(g, int) and g >= 0:
                    gpus = g
            else:
                opaque = True
        needs = abt.Needs(
            cores=cores,
            memory_bytes=memory,
            disk_bytes=disk,
            gpus=gpus,
            time_seconds=time_s,
            network=network,
            env=tuple(env_pairs),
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
        reqs = list(getattr(doc, "requirements", None) or ()) + list(getattr(doc, "hints", None) or ())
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

    @classmethod
    def _binding_words(cls, pname: str, ptype: types.Type, binding: Any, known: frozenset[str]) -> tuple[abt.Word, ...] | None:
        if getattr(binding, "shellQuote", None) is False or getattr(binding, "itemSeparator", None) is not None:
            return None
        vf = getattr(binding, "valueFrom", None)
        prefix = getattr(binding, "prefix", None)
        separate = getattr(binding, "separate", True)
        if separate is None:
            separate = True
        if vf is not None:
            if not isinstance(vf, str):
                return None
            tmpl = cls._parse_template(vf, known)
            if tmpl is None:
                return None
            val_word = cls._tmpl_to_word(tmpl)
        else:
            val_word = abt.HoleWord(abt.PortRef(pname))

        if isinstance(ptype, types.BoolT):
            if prefix is None:
                return None
            return (abt.OptFlagWord(pname, (abt.LitWord(str(prefix)),)),)
        if isinstance(ptype, types.SumT) and types.is_opt(ptype):
            inner_t = ptype.arms["Some"]
            if isinstance(inner_t, types.BoolT):
                if prefix is None:
                    return None
                return (abt.OptFlagWord(pname, (abt.LitWord(str(prefix)),)),)
            if isinstance(inner_t, types.ListT):
                return None
            words = cls._with_prefix(prefix, separate, val_word)
            return (abt.OptFlagWord(pname, words),)
        if isinstance(ptype, types.ListT):
            words = cls._with_prefix(prefix, separate, val_word)
            return (abt.RepeatWord(pname, words),)
        return cls._with_prefix(prefix, separate, val_word)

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

        positioned: list[tuple[int, int, tuple[abt.Word, ...]]] = []
        seq = 0
        for arg in getattr(doc, "arguments", None) or ():
            seq += 1
            if isinstance(arg, str):
                tmpl = cls._parse_template(arg, known)
                if tmpl is None:
                    return None
                positioned.append((0, seq, (cls._tmpl_to_word(tmpl),)))
                continue
            if getattr(arg, "shellQuote", None) is False:
                return None
            vf = getattr(arg, "valueFrom", None)
            if not isinstance(vf, str):
                return None
            tmpl = cls._parse_template(vf, known)
            if tmpl is None:
                return None
            pos_v = getattr(arg, "position", 0) or 0
            prefix = getattr(arg, "prefix", None)
            sep = getattr(arg, "separate", True)
            words = cls._with_prefix(prefix, True if sep is None else bool(sep), cls._tmpl_to_word(tmpl))
            positioned.append((int(pos_v), seq, words))

        raw_in_map = {cls._short_id(getattr(i, "id", "")): i for i in (getattr(doc, "inputs", None) or ())}
        for p in inputs:
            raw_in = raw_in_map.get(p.name)
            binding = getattr(raw_in, "inputBinding", None) if raw_in is not None else None
            if binding is None:
                continue
            seq += 1
            pos_v = getattr(binding, "position", 0) or 0
            bwords = cls._binding_words(p.name, p.typ, binding, known)
            if bwords is None:
                return None
            positioned.append((int(pos_v), seq, bwords))

        positioned.sort(key=lambda item: (item[0], item[1]))
        arg_words: list[abt.Word] = []
        for _, _, ws in positioned:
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
            raw_t = getattr(raw_out_obj, "type_", None)
            if raw_t == "stdout":
                out_decls.append(abt.OutputDecl(oname, otyp, abt.StdoutCapture()))
                continue
            if raw_t == "stderr":
                out_decls.append(abt.OutputDecl(oname, otyp, abt.StderrCapture()))
                continue
            ob = getattr(raw_out_obj, "outputBinding", None)
            if ob is None or getattr(ob, "outputEval", None) is not None or getattr(ob, "loadContents", False):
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
