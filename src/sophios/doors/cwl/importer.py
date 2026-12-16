"""CWL importer backed by `cwl-utils`: declarative §3.5 CLTs -> ExecTask; JS/Workflow/Expr -> Opaque('cwl')."""
from collections.abc import Mapping, Sequence
import math
from pathlib import Path
import re
from typing import Any, TypeGuard

from cwl_utils.parser import cwl_v1_2, load_document_by_string
from schema_salad.fetcher import DefaultFetcher

from sophios import diagnostics
from sophios.doors.protocols import file_uri_to_path, sanitize_ident
from sophios.kernel import abt, statics, types
from .codec import EdamCodec, decode_cwl, parse_cwl_main_doc

__all__ = ["CwlImporter"]

_PARAM_REF_RE = re.compile(r"\$\((inputs|runtime)\.([A-Za-z_][A-Za-z0-9_-]*)(?:\.(path|basename|nameroot|nameext))?\)")
_ANY_EXPR_RE = re.compile(r"\$\{|\$\(")
_ESCAPED_EXPR_RE = re.compile(r"\\+\$[\(\{]")
_IGNORED_META = frozenset(("id", "label", "doc", "name"))
_ALLOWED_TOOL = frozenset((
    "cwlVersion", "class", "baseCommand", "arguments", "inputs", "outputs",
    "requirements", "hints", "stdin", "stdout", "stderr",
))
_ALLOWED_INPUT = frozenset(("type", "format", "secondaryFiles", "default", "inputBinding"))
_ALLOWED_BINDING = frozenset(("position", "prefix", "separate", "valueFrom", "shellQuote"))
_ALLOWED_OUTPUT = frozenset(("type", "format", "secondaryFiles", "outputBinding"))
_ALLOWED_OB = frozenset(("glob",))
_SCALAR_MAP: Mapping[str, types.Type] = {
    "boolean": types.BOOL,
    "int": types.INT,
    "long": types.INT,
    "float": types.FLOAT,
    "double": types.FLOAT,
    "string": types.STRING,
    "null": types.UNIT,
    "Any": types.ANY,
}
_UNION_LABELS: Mapping[type, str] = {
    types.BoolT: "Bool",
    types.IntT: "Int",
    types.FloatT: "Float",
    types.StringT: "String",
    types.FileT: "File",
    types.DirT: "Dir",
    types.ListT: "List",
    types.MapT: "Map",
}


def _short_id(raw: Any) -> str:
    text = str(raw or "")
    if "#" in text:
        text = text.rsplit("#", 1)[-1]
    if "/" in text:
        text = text.rsplit("/", 1)[-1]
    return text


def _only_allowed(node: Mapping[str, Any], allowed: frozenset[str]) -> bool:
    """Return False if any populated CWL attribute on `node` is outside `allowed` (explicit `False` counts)."""
    permitted = allowed | _IGNORED_META
    for key, val in node.items():
        if key in permitted or ":" in key:
            continue
        if val is None or val == [] or val == {}:
            continue
        return False
    return True


def _union_label(typ: types.Type) -> str:
    if (lbl := _UNION_LABELS.get(type(typ))) is not None:
        return lbl
    if isinstance(typ, types.RecordT):
        return "Unit" if not typ.items else "Record"
    if isinstance(typ, types.SumT):
        if types.is_opt(typ):
            return "Opt"
        return "Enum" if types.is_enum(typ) else "Sum"
    return "Any"


def _parse_secondary_files(raw: Any) -> tuple[frozenset[str], bool]:
    if raw is None:
        return frozenset(), False
    items = raw if isinstance(raw, list) else [raw]
    suffixes: set[str] = set()
    for it in items:
        pat = it if isinstance(it, str) else (it.get("pattern") if isinstance(it, Mapping) else None)
        req = it.get("required") if isinstance(it, Mapping) else None
        if not isinstance(pat, str) or req is False or not pat.startswith(".") or "^" in pat or "?" in pat:
            return frozenset(), True
        if _ANY_EXPR_RE.search(pat):
            return frozenset(), True
        suffixes.add(pat)
    return frozenset(suffixes), False


def _cwl_type(raw: Any, fmt: Any = None, sec: Any = None) -> tuple[types.Type, bool]:
    comps, sec_opaque = _parse_secondary_files(sec)
    match raw:
        case "File":
            return types.FileT(fmts=EdamCodec.to_fmts(fmt), companions=comps), sec_opaque
        case "Directory":
            return types.DirT(fmt=EdamCodec.to_fmt(fmt)), sec_opaque
        case "stdin":
            return types.FileT(fmts=EdamCodec.to_fmts(fmt), companions=comps), True
        case str() if raw in _SCALAR_MAP:
            return _SCALAR_MAP[raw], sec_opaque or (raw == "Any")
        case list():
            nullable = any(x == "null" for x in raw)
            non_null: list[types.Type] = []
            opaque = sec_opaque
            for item in raw:
                if item == "null":
                    continue
                kt, sub_op = _cwl_type(item, fmt, sec)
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
                lbl = _union_label(member)
                if lbl in arms:
                    lbl = f"Arm{idx}"
                arms[lbl] = member
            union_t = types.SumT(arms)
            return (types.opt_t(union_t) if nullable else union_t), opaque
        case {"type": "array"}:
            elem, sub_op = _cwl_type(raw.get("items", "Any"), fmt, sec)
            return types.ListT(elem), sec_opaque or sub_op or (raw.get("inputBinding") is not None)
        case {"type": "enum"}:
            syms = [_short_id(s) for s in (raw.get("symbols") or ())]
            has_ib = raw.get("inputBinding") is not None
            return (types.enum_t(*dict.fromkeys(syms)), sec_opaque or has_ib) if syms else (types.STRING, True)
        case {"type": "record"}:
            fmap: dict[str, types.Type] = {}
            opaque = sec_opaque or (raw.get("inputBinding") is not None)
            for fld in raw.get("fields") or ():
                if not isinstance(fld, Mapping):
                    continue
                fname = _short_id(fld.get("name", ""))
                ft, fop = _cwl_type(fld.get("type", "Any"), fld.get("format"), fld.get("secondaryFiles"))
                opaque = opaque or fop or (fld.get("inputBinding") is not None)
                if fname:
                    fmap[fname] = ft
            return types.RecordT(fmap), opaque
        case _:
            return types.ANY, True


def _normalize_default_loc(loc: str, base_dir: Path | None) -> str:
    if loc.startswith("file://"):
        return file_uri_to_path(loc)
    if "://" not in loc and not Path(loc).is_absolute() and base_dir is not None:
        cand = base_dir / loc
        if cand.exists():
            return str(cand.resolve())
    return loc


def _coerce_default(raw: Any, typ: types.Type, base_dir: Path | None = None) -> abt.Val | None:
    if isinstance(typ, types.AnyT):
        return decode_cwl(raw, types.ANY)
    if raw is None:
        return abt.InjVal("Null", abt.UNIT_VAL) if types.is_opt(typ) else None
    match typ:
        case types.SumT() if types.is_opt(typ):
            inner = _coerce_default(raw, typ.arms["Some"], base_dir)
            return abt.InjVal("Some", inner) if inner is not None else None
        case types.SumT() if types.is_enum(typ) and isinstance(raw, str):
            return abt.InjVal(raw, abt.UNIT_VAL) if raw in typ.arms else None
        case types.BoolT() if isinstance(raw, bool):
            return abt.BoolVal(raw)
        case types.IntT() if isinstance(raw, int) and not isinstance(raw, bool):
            return abt.IntVal(raw)
        case types.FloatT() if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            fv = float(raw)
            return abt.FloatVal(fv) if math.isfinite(fv) else None
        case types.StringT() if isinstance(raw, str):
            return abt.StringVal(raw)
        case types.ListT(elem) if isinstance(raw, list):
            vals = [v for it in raw if (v := _coerce_default(it, elem, base_dir)) is not None]
            return abt.ListVal(tuple(vals)) if len(vals) == len(raw) else None
        case types.FileT():
            if isinstance(raw, str):
                loc: Any = raw
                bn: Any = None
            elif isinstance(raw, Mapping):
                if raw.get("contents") is not None or raw.get("secondaryFiles"):
                    return None
                loc = raw.get("location") or raw.get("path")
                bn = raw.get("basename")
            else:
                return None
            if isinstance(loc, str) and loc:
                norm = _normalize_default_loc(loc, base_dir)
                bname = bn if isinstance(bn, str) and bn else Path(norm).name
                return abt.FileVal(loc=norm, basename=bname, fmt=typ.default_fmt, enc=typ.enc)
        case types.DirT():
            if isinstance(raw, str):
                loc = raw
            elif isinstance(raw, Mapping) and not raw.get("listing"):
                loc = raw.get("location") or raw.get("path")
            else:
                return None
            if isinstance(loc, str) and loc:
                return abt.DirVal(loc=_normalize_default_loc(loc, base_dir), fmt=typ.fmt)
        case types.RecordT(items) if isinstance(raw, Mapping):
            fvals: dict[str, abt.Val] = {}
            for fn, ft in items:
                if fn not in raw or (fv_rec := _coerce_default(raw[fn], ft, base_dir)) is None:
                    return None
                fvals[fn] = fv_rec
            return abt.RecordVal(fvals)
    return None


def _raw_null_default_ports(raw_text: str) -> frozenset[str]:
    """Return input port names whose raw CWL YAML explicitly declares `default: null`."""
    doc = parse_cwl_main_doc(raw_text)
    sec = doc.get("inputs") if doc is not None else None
    if isinstance(sec, Mapping):
        pairs = ((k, v) for k, v in sec.items())
    elif isinstance(sec, list):
        pairs = ((it["id"], it) for it in sec if isinstance(it, Mapping) and "id" in it)
    else:
        return frozenset()
    return frozenset(
        _short_id(k) for k, v in pairs if isinstance(v, Mapping) and "default" in v and v["default"] is None
    )


def _parse_template(text: str, known_inputs: frozenset[str]) -> abt.Template | None:
    if _ESCAPED_EXPR_RE.search(text):
        return None
    parts: list[str | abt.PortRef] = []
    pos = 0
    for m in _PARAM_REF_RE.finditer(text):
        if m.start() > pos:
            chunk = text[pos:m.start()]
            if _ANY_EXPR_RE.search(chunk):
                return None
            parts.append(chunk)
        root = m.group(1)
        name = m.group(2)
        prop = m.group(3)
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
    if _ANY_EXPR_RE.search(tail):
        return None
    if tail:
        parts.append(tail)
    return tuple(parts) if parts else ("",)


def _is_num(val: Any) -> TypeGuard[int | float]:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _is_cuda_req(req: Any) -> bool:
    return isinstance(req, Mapping) and str(req.get("class", "")).endswith("CUDARequirement")


def _scheduler_text(value: Any) -> tuple[str | None, bool]:
    if value is None:
        return None, False
    if isinstance(value, str):
        return (value, False) if value.strip() else (None, False)
    return None, True


def _extract_requirements(
    doc: Mapping[str, Any], known: frozenset[str]
) -> tuple[str | None, abt.Needs, tuple[tuple[str, abt.Template], ...], bool]:
    all_reqs = [r for r in (*(doc.get("hints") or ()), *(doc.get("requirements") or ())) if isinstance(r, Mapping)]
    active_res = next((r for r in reversed(all_reqs) if r.get("class") == "ResourceRequirement"), None)
    active_cuda = next((r for r in reversed(all_reqs) if _is_cuda_req(r)), None)
    container: str | None = None
    time_s: int | None = None
    network: bool | None = None
    env_pairs: list[tuple[str, abt.Template]] = []
    opaque = False

    for req in all_reqs:
        cls_name = str(req.get("class") or "")
        match cls_name:
            case "DockerRequirement":
                pull = req.get("dockerPull")
                if isinstance(pull, str) and pull:
                    container = pull
            case "ResourceRequirement":
                for attr in ("coresMin", "coresMax", "ramMin", "ramMax", "outdirMin", "outdirMax"):
                    v = req.get(attr)
                    if v is not None and not _is_num(v):
                        opaque = True
            case "ToolTimeLimit":
                tl = req.get("timelimit")
                if _is_num(tl) and tl > 0:
                    time_s = math.ceil(float(tl))
                elif tl is not None:
                    opaque = True
            case "NetworkAccess":
                na = req.get("networkAccess")
                if isinstance(na, bool):
                    network = na
                elif na is not None:
                    opaque = True
            case "EnvVarRequirement":
                for ev in req.get("envDef") or ():
                    if (
                        isinstance(ev, Mapping)
                        and isinstance(ename := ev.get("envName"), str)
                        and isinstance(eval_s := ev.get("envValue"), str)
                        and (tmpl := _parse_template(eval_s, known)) is not None
                    ):
                        env_pairs.append((ename, tmpl))
                    else:
                        opaque = True
            case "InlineJavascriptRequirement":
                if req.get("expressionLib"):
                    opaque = True
            case "InitialWorkDirRequirement" | "SoftwareRequirement":
                pass
            case _ if cls_name.endswith("CUDARequirement"):
                pass
            case _:
                opaque = True

    if network is None and doc.get("cwlVersion") == "v1.0":
        network = True

    res_vals: dict[str, int | None] = {"cores": None, "mem": None, "disk": None}
    if active_res is not None:
        for min_k, max_k, scale, slot in (
            ("coresMin", "coresMax", 1, "cores"),
            ("ramMin", "ramMax", 1024 * 1024, "mem"),
            ("outdirMin", "outdirMax", 1024 * 1024, "disk"),
        ):
            v_min = active_res.get(min_k)
            v_max = active_res.get(max_k)
            chosen = v_min if _is_num(v_min) else (v_max if v_min is None and _is_num(v_max) else None)
            if chosen is not None:
                res_vals[slot] = max(1, math.ceil(float(chosen) * scale))

    gpus: int | None = None
    gpu_runtime: str | None = None
    gpu_capability: str | None = None
    if active_cuda is not None:
        count_keys = ("cudaDeviceCountMin", "cudaDeviceCount", "cudaDeviceCountMax")
        g_raw = next((active_cuda[k] for k in count_keys if active_cuda.get(k) is not None), None)
        if g_raw is None:
            gpus = 1
        elif _is_num(g_raw) and g_raw >= 0:
            gpus = math.ceil(float(g_raw))
        else:
            opaque = True
        gpu_runtime, bad_rt = _scheduler_text(active_cuda.get("cudaVersionMin"))
        gpu_capability, bad_cap = _scheduler_text(active_cuda.get("cudaComputeCapability"))
        if bad_rt or bad_cap:
            opaque = True

    needs = abt.Needs(
        cores=res_vals["cores"],
        memory_bytes=res_vals["mem"],
        disk_bytes=res_vals["disk"],
        gpus=gpus,
        time_seconds=time_s,
        network=network,
        gpu_runtime=gpu_runtime,
        gpu_capability=gpu_capability,
    )
    return container, needs, tuple(env_pairs), opaque


def _extract_stages(doc: Mapping[str, Any], known: frozenset[str]) -> tuple[tuple[abt.Stage, ...], bool]:
    reqs = [*(doc.get("hints") or ()), *(doc.get("requirements") or ())]
    stages: list[abt.Stage] = []
    for req in reqs:
        if not isinstance(req, Mapping) or req.get("class") != "InitialWorkDirRequirement":
            continue
        listing = req.get("listing")
        if not isinstance(listing, list):
            return (), True
        for item in listing:
            if isinstance(item, str):
                tmpl = _parse_template(item, known)
                if tmpl is None or len(tmpl) != 1 or not isinstance(tmpl[0], abt.PortRef) or tmpl[0].field:
                    return (), True
                stages.append(abt.StageInput(tmpl[0].port, (abt.PortRef(tmpl[0].port, "basename"),), False))
                continue
            if not isinstance(item, Mapping) or not isinstance(entry := item.get("entry"), str):
                return (), True
            et = _parse_template(entry, known)
            if et is None:
                return (), True
            entryname = item.get("entryname")
            if len(et) == 1 and isinstance(et[0], abt.PortRef) and et[0].field is None:
                if isinstance(entryname, str):
                    as_t = _parse_template(entryname, known)
                else:
                    as_t = (abt.PortRef(et[0].port, "basename"),)
                if as_t is None:
                    return (), True
                stages.append(abt.StageInput(et[0].port, as_t, bool(item.get("writable", False))))
            else:
                if not isinstance(entryname, str) or (nt := _parse_template(entryname, known)) is None:
                    return (), True
                stages.append(abt.StageText(nt, et))
    return tuple(stages), False


def _tmpl_to_word(tmpl: abt.Template) -> abt.Word:
    if len(tmpl) == 1:
        p = tmpl[0]
        return abt.LitWord(p) if isinstance(p, str) else abt.HoleWord(p)
    return abt.JoinWord(tuple(abt.LitWord(p) if isinstance(p, str) else abt.HoleWord(p) for p in tmpl))


def _fresh_binder(base: str, used: set[str]) -> str:
    clean = sanitize_ident(base)
    cand = f"_{clean}_v"
    idx = 2
    while cand in used:
        cand = f"_{clean}_v{idx}"
        idx += 1
    used.add(cand)
    return cand


def _rebind_port(word: abt.Word, old_port: str, new_binder: str) -> abt.Word:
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


def _with_prefix(prefix: Any, separate: bool, val_word: abt.Word) -> tuple[abt.Word, ...]:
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


def _binding_position(obj: Mapping[str, Any]) -> int | None:
    raw = obj.get("position")
    if raw is None:
        return 0
    return None if (isinstance(raw, bool) or not isinstance(raw, int)) else raw


def _binding_words(
    pname: str, ptype: types.Type, binding: Mapping[str, Any], known: frozenset[str], used_binders: set[str]
) -> tuple[abt.Word, ...] | None:
    if not _only_allowed(binding, _ALLOWED_BINDING) or binding.get("shellQuote") is False:
        return None
    vf = binding.get("valueFrom")
    prefix = binding.get("prefix")
    separate = True if binding.get("separate") is None else bool(binding["separate"])
    val_word: abt.Word | None = None
    if vf is not None:
        if not isinstance(vf, str) or (tmpl := _parse_template(vf, known)) is None:
            return None
        val_word = _tmpl_to_word(tmpl)

    src_ref = abt.PortRef(pname)
    if isinstance(ptype, types.BoolT) or (types.is_opt(ptype) and isinstance(ptype.arms["Some"], types.BoolT)):
        return (abt.FlagWord(src_ref, (abt.LitWord(str(prefix)),)),) if (prefix is not None and vf is None) else None
    match ptype:
        case types.SumT() if types.is_opt(ptype):
            match ptype.arms["Some"]:
                case types.ListT():
                    if prefix is not None or vf is not None:
                        return None
                    b_opt = _fresh_binder(pname, used_binders)
                    b_item = _fresh_binder(f"{pname}_it", used_binders)
                    rep = abt.RepeatWord(abt.PortRef(b_opt), b_item, (abt.HoleWord(abt.PortRef(b_item)),))
                    return (abt.OptWord(src_ref, b_opt, (rep,)),)
                case types.RecordT() if vf is None:
                    return None
                case _:
                    b_opt = _fresh_binder(pname, used_binders)
                    if val_word is not None:
                        bound_val = _rebind_port(val_word, pname, b_opt)
                    else:
                        bound_val = abt.HoleWord(abt.PortRef(b_opt))
                    return (abt.OptWord(src_ref, b_opt, _with_prefix(prefix, separate, bound_val)),)
        case types.ListT():
            if prefix is not None or vf is not None:
                return None
            b_item = _fresh_binder(pname, used_binders)
            return (abt.RepeatWord(src_ref, b_item, (abt.HoleWord(abt.PortRef(b_item)),)),)
        case types.RecordT() if vf is None:
            return None
        case _:
            return _with_prefix(prefix, separate, val_word if val_word is not None else abt.HoleWord(src_ref))


def _try_exec_task(
    name: str,
    doc: Mapping[str, Any],
    inputs: tuple[abt.PortDecl, ...],
    outputs: tuple[tuple[str, types.Type, Mapping[str, Any]], ...],
    container: str | None,
    env: tuple[tuple[str, abt.Template], ...],
    needs: abt.Needs,
) -> abt.ExecTask | None:
    if not _only_allowed(doc, _ALLOWED_TOOL):
        return None
    known = frozenset(p.name for p in inputs)
    stages, st_opaque = _extract_stages(doc, known)
    if st_opaque:
        return None

    raw_bc = doc.get("baseCommand")
    if isinstance(raw_bc, str) and raw_bc:
        bc_words: list[abt.Word] = [abt.LitWord(raw_bc)]
    elif isinstance(raw_bc, list):
        bc_words = [abt.LitWord(str(w)) for w in raw_bc if str(w)]
    else:
        bc_words = []

    positioned: list[tuple[int, int, int, str, tuple[abt.Word, ...]]] = []
    for arg_idx, arg in enumerate(doc.get("arguments") or ()):
        if isinstance(arg, str):
            if (tmpl := _parse_template(arg, known)) is None:
                return None
            positioned.append((0, 0, arg_idx, "", (_tmpl_to_word(tmpl),)))
            continue
        if not isinstance(arg, Mapping) or not _only_allowed(arg, _ALLOWED_BINDING) or arg.get("shellQuote") is False:
            return None
        vf = arg.get("valueFrom")
        if not isinstance(vf, str) or (tmpl := _parse_template(vf, known)) is None:
            return None
        if (pos_v := _binding_position(arg)) is None:
            return None
        sep = True if arg.get("separate") is None else bool(arg["separate"])
        positioned.append((pos_v, 0, arg_idx, "", _with_prefix(arg.get("prefix"), sep, _tmpl_to_word(tmpl))))

    raw_in_map = {_short_id(i.get("id", "")): i for i in (doc.get("inputs") or ()) if isinstance(i, Mapping)}
    used_binders: set[str] = set(known) | {"runtime"}
    for p in inputs:
        raw_in = raw_in_map.get(p.name)
        binding = raw_in.get("inputBinding") if isinstance(raw_in, Mapping) else None
        if not isinstance(binding, Mapping):
            continue
        if (pos_v := _binding_position(binding)) is None:
            return None
        if (bwords := _binding_words(p.name, p.typ, binding, known, used_binders)) is None:
            return None
        positioned.append((pos_v, 1, 0, p.name, bwords))

    positioned.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    arg_words = [w for _, _, _, _, ws in positioned for w in ws]
    if bc_words:
        cmd: abt.ExecCmd = abt.Command(bc_words[0], tuple(bc_words[1:] + arg_words), container)
    elif container is not None:
        cmd = abt.Entrypoint(container, tuple(arg_words))
    else:
        return None

    stdin_ref: abt.PortRef | None = None
    if isinstance(raw_stdin := doc.get("stdin"), str):
        st_tmpl = _parse_template(raw_stdin, known)
        if st_tmpl is None or len(st_tmpl) != 1 or not isinstance(st_tmpl[0], abt.PortRef):
            return None
        stdin_ref = st_tmpl[0]

    stdout_t = _parse_template(raw_out, known) if isinstance(raw_out := doc.get("stdout"), str) else None
    if isinstance(raw_out, str) and stdout_t is None:
        return None
    stderr_t = _parse_template(raw_err, known) if isinstance(raw_err := doc.get("stderr"), str) else None
    if isinstance(raw_err, str) and stderr_t is None:
        return None

    out_decls: list[abt.OutputDecl] = []
    for oname, otyp, raw_out_obj in outputs:
        if not _only_allowed(raw_out_obj, _ALLOWED_OUTPUT):
            return None
        raw_t = raw_out_obj.get("type")
        if raw_t == "stdout":
            out_decls.append(abt.OutputDecl(oname, otyp, abt.StdoutCapture()))
            continue
        if raw_t == "stderr":
            out_decls.append(abt.OutputDecl(oname, otyp, abt.StderrCapture()))
            continue
        ob = raw_out_obj.get("outputBinding")
        if not isinstance(ob, Mapping) or not _only_allowed(ob, _ALLOWED_OB):
            return None
        raw_glob = ob.get("glob")
        if not isinstance(raw_glob, str) or (gt := _parse_template(raw_glob, known)) is None:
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
        env=env,
        stage=stages,
        needs=needs,
    )


def _pick_graph_main(items: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    for item in items:
        raw_id = str(item.get("id") or "")
        if raw_id.endswith("#main") or raw_id == "main":
            return item
    for item in items:
        if item.get("class") == "Workflow":
            return item
    return items[0] if len(items) == 1 else None


def _cwl_err(
    code: diagnostics.Code,
    msg: str,
    fix: str,
    span: diagnostics.SourceSpan | None,
    upstream: str | None = None,
) -> tuple[None, tuple[diagnostics.Diagnostic, ...]]:
    return None, (diagnostics.Diagnostic(diagnostics.Severity.ERROR, code, msg, fix=fix, span=span, upstream=upstream),)


class CwlImporter:
    """Import CWL v1.0/v1.1/v1.2 documents via `cwl-utils` into Kernel `ExecTask` or `OpaqueTask('cwl')`."""

    dialect: str = "cwl"

    def load(
        self, path: Path, ref: str, span: diagnostics.SourceSpan | None = None
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        """Load `path` with `cwl-utils` and lower to `ExecTask` (declarative) or `OpaqueTask('cwl')`."""
        del ref
        if not path.exists():
            return _cwl_err(diagnostics.Code.E104, f"Missing CWL file {str(path)!r}", "Check the `.cwl` file path.", span)
        try:
            resolved = path.resolve()
            raw_text = resolved.read_text(encoding="utf-8")
        except OSError as exc:
            return _cwl_err(
                diagnostics.Code.E104,
                f"Cannot read CWL file {path.name!r}",
                "Check file permissions and path.",
                span,
                upstream=str(exc),
            )
        return self.load_string(
            raw_text, sanitize_ident(path.stem), base_dir=resolved.parent, source_path=resolved, span=span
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
                return raw_text if url.split("#", 1)[0] == real_uri else super().fetch_text(url, content_types)

            def check_exists(self, url: str) -> bool:
                if url.split("#", 1)[0] == real_uri or url.startswith(("http://", "https://")):
                    return True
                return super().check_exists(url)

        try:
            loading_opts = cwl_v1_2.LoadingOptions(
                fetcher=_InMemoryFetcher({}, None), fileuri=real_uri, baseuri=anchor_dir.as_uri()
            )
            parsed = load_document_by_string(raw_text, real_uri, loading_opts)
        except Exception as exc:  # noqa: BLE001 — upstream cwl-utils errors wrapped under E103
            label = source_path.name if source_path is not None else f"{name}.cwl"
            return _cwl_err(
                diagnostics.Code.E103,
                f"Invalid CWL document {label!r}",
                "Fix CWL syntax or schema errors.",
                span,
                upstream=str(exc),
            )

        clean_name = sanitize_ident(name)
        payload: dict[str, Any] = {"text": raw_text}
        if source_path is not None:
            payload["path"] = str(source_path.resolve())
        else:
            payload["source_uri"] = real_uri

        # `relative_uris=False` avoids schema-salad calling `os.path.relpath` against `_:` on Windows.
        if isinstance(parsed, list):
            doc = _pick_graph_main([item.save(relative_uris=False) for item in parsed])
            if doc is None:
                return abt.OpaqueTask(clean_name, "cwl", payload, (), ()), ()
        else:
            doc = parsed.save(relative_uris=False)

        cls_name = str(doc.get("class") or "")
        payload["is_workflow"] = cls_name == "Workflow"
        null_defaults = _raw_null_default_ports(raw_text)

        ports: list[abt.PortDecl] = []
        in_opaque = False
        for inp in doc.get("inputs") or ():
            if not isinstance(inp, Mapping):
                in_opaque = True
                continue
            pname = _short_id(inp.get("id", ""))
            kt, sub_op = _cwl_type(inp.get("type", "Any"), inp.get("format"), inp.get("secondaryFiles"))
            in_opaque = in_opaque or sub_op or not _only_allowed(inp, _ALLOWED_INPUT)
            raw_def = inp.get("default")
            default_val: abt.Val | None = None
            if pname not in null_defaults and raw_def is not None:
                default_val = _coerce_default(raw_def, kt, anchor_dir)
                in_opaque = in_opaque or default_val is None
            if pname in null_defaults or (raw_def is not None and default_val is None):
                if not types.is_opt(kt):
                    kt = types.opt_t(kt)
                default_val = abt.InjVal("Null", abt.UNIT_VAL)
            ports.append(abt.PortDecl(pname, kt, default_val))
        inputs = tuple(ports)

        raw_outs: list[tuple[str, types.Type, Mapping[str, Any]]] = []
        out_opaque = False
        for out in doc.get("outputs") or ():
            if not isinstance(out, Mapping):
                out_opaque = True
                continue
            oname = _short_id(out.get("id", ""))
            raw_t = out.get("type", "Any")
            if raw_t in ("stdout", "stderr"):
                raw_outs.append((oname, types.FileT(), out))
                continue
            kt, sub_op = _cwl_type(raw_t, out.get("format"), out.get("secondaryFiles"))
            out_opaque = out_opaque or sub_op
            raw_outs.append((oname, kt, out))
        outputs = tuple(raw_outs)

        known = frozenset(p.name for p in inputs)
        container, needs, env, req_opaque = _extract_requirements(doc, known)
        if cls_name == "CommandLineTool" and not (in_opaque or out_opaque or req_opaque):
            task = _try_exec_task(clean_name, doc, inputs, outputs, container, env, needs)
            if task is not None and not statics.check_task(task):
                return task, ()

        opaque_outs = tuple(abt.OutputDecl(oname, otyp) for oname, otyp, _ in outputs)
        return abt.OpaqueTask(clean_name, "cwl", payload, inputs, opaque_outs, container=container, needs=needs), ()
