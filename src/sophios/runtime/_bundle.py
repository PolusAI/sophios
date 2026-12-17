"""ABT-native runtime lowering, job-input encoding, CWL inlining, and resource inspection."""
from collections.abc import Callable, Collection, Mapping
import copy
from dataclasses import dataclass, replace
import math
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

from sophios import diagnostics
from sophios.doors.cwl import CwlBackdoor, encode_cwl
from sophios.doors.cwl.codec import dump_cwl, load_cwl_yaml, read_cwl_file
from sophios.doors.nextflow import (
    NF_ENGINE_CONFIG,
    NextflowBackdoor,
    dumps_nextflow_params,
    encode_nextflow,
    find_service_output_folders,
)
from sophios.doors.protocols import Artifact, Lowered, Refused
from sophios.kernel import abt, statics, types
from sophios.surface import values, wic
from ._job_folders import name_folders_in_job

__all__ = [
    "EmptyDirectory",
    "PreparedLowered",
    "bind_workflow_inputs",
    "cwl_containers_from_files",
    "directory_literal",
    "extract_input_file_entries",
    "inline_cwl_artifact",
    "local_path_from_uri_or_str",
    "lower_for_runtime",
    "read_inputs_yaml",
    "resolve_cwl_job_paths",
    "runner_job_inputs",
    "workflow_resource_summary",
    "write_cwl_bundle",
]

type EmptyDirectory = Callable[[str], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class PreparedLowered:
    """Lowered target artifact and encoded job inputs ready for `runtime`, `sites`, or CLI writing."""

    workflow: abt.Workflow
    artifact: Artifact
    target: str
    job_inputs: dict[str, Any]
    bound_inputs: dict[str, Any]
    output_targets: frozenset[str]
    notes: tuple[diagnostics.Diagnostic, ...] = ()


def directory_literal(name: str) -> dict[str, Any]:
    """Standard CWL empty `Directory` object used for writable output folder inputs."""
    return {"class": "Directory", "basename": name, "listing": []}


def local_path_from_uri_or_str(raw: str | None) -> str | None:
    """Extract local path from a path string or `file://` URI; return None for remote `http(s)://` URIs."""
    if not raw:
        return None
    parsed = urlparse(raw)
    if parsed.scheme == "file":
        return url2pathname(parsed.path)
    if len(parsed.scheme) > 1:
        return None
    return raw


def _is_bare_folder_name(raw: str) -> bool:
    return bool(raw) and raw not in (".", "..") and "/" not in raw and "\\" not in raw and "://" not in raw


def _resolve_loc(loc: str, base_dir: Path | None, *, keep_bare_folder: bool = False) -> str:
    if base_dir is None:
        return loc
    if keep_bare_folder and _is_bare_folder_name(loc):
        return loc
    local = local_path_from_uri_or_str(loc)
    if local is None:
        return loc
    p = Path(local)
    if p.is_absolute():
        return local
    return str((base_dir / p).resolve())


def _check_runtime_file(raw: Any, expected: types.FileT, base_dir: Path | None) -> abt.FileVal | None:
    if isinstance(raw, (str, Path)):
        loc = _resolve_loc(str(raw), base_dir)
        return wic.file_input(abt.FileVal(loc, Path(loc).name), expected)
    if isinstance(raw, Mapping) and raw.get("class") == "File":
        given = read_cwl_file(raw)
        if given.loc:
            return wic.file_input(_resolve_file_locs(given, base_dir), expected)
    return None


def _check_runtime_dir(raw: Any, expected: types.DirT, base_dir: Path | None, is_output_target: bool) -> abt.DirVal | None:
    if isinstance(raw, (str, Path)):
        return abt.DirVal(loc=_resolve_loc(str(raw), base_dir, keep_bare_folder=is_output_target), fmt=expected.fmt)
    if isinstance(raw, Mapping) and raw.get("class") == "Directory":
        raw_loc = raw.get("path") or raw.get("location") or raw.get("basename")
        if isinstance(raw_loc, str):
            return abt.DirVal(loc=_resolve_loc(raw_loc, base_dir, keep_bare_folder=is_output_target), fmt=expected.fmt)
    return None


def _check_runtime_enum(raw: Any, expected: types.SumT) -> abt.InjVal | None:
    lbl = getattr(raw, "_enum_label", None) if hasattr(raw, "_enum_label") else raw
    return abt.InjVal(lbl, abt.UNIT_VAL) if isinstance(lbl, str) and lbl in expected.arms else None


def coerce_runtime_val(
    raw: Any,
    expected: types.Type,
    *,
    port_name: str,
    base_dir: Path | None = None,
    is_output_target: bool = False,
) -> abt.Val:
    """Validate and convert a runtime Python/YAML input value into a Kernel `abt.Val`."""
    policy = values.ValuePolicy(
        check_file=lambda item, ft: _check_runtime_file(item, ft, base_dir),
        check_dir=lambda item, dt: _check_runtime_dir(item, dt, base_dir, is_output_target),
        check_enum=_check_runtime_enum,
        null_sentinel=None,
        int_to_float=True,
        any_wraps_nested=True,
        label=f"Input {port_name!r}",
    )
    diags: list[diagnostics.Diagnostic] = []
    checked = values.coerce_value(raw, expected, policy, diags)
    if diags or checked is None:
        raise diagnostics.SophiosError(diags[0])
    return checked


def _resolve_file_locs(given: abt.FileVal, base_dir: Path | None) -> abt.FileVal:
    """`given` with its location and its companions' read from `base_dir`."""
    companions = tuple((suffix, _resolve_file_locs(cf, base_dir)) for suffix, cf in given.companions)
    return replace(given, loc=_resolve_loc(given.loc, base_dir), companions=companions)


def _resolve_val_locs(val: abt.Val, base_dir: Path | None, *, keep_bare_folder: bool = False) -> abt.Val:
    if base_dir is None:
        return val
    match val:
        case abt.FileVal():
            return _resolve_file_locs(val, base_dir)
        case abt.DirVal(loc, entries, fmt):
            return abt.DirVal(_resolve_loc(loc, base_dir, keep_bare_folder=keep_bare_folder), entries, fmt)
        case abt.ListVal(items):
            return abt.ListVal(tuple(_resolve_val_locs(it, base_dir, keep_bare_folder=keep_bare_folder) for it in items))
        case abt.MapVal(items):
            return abt.MapVal(tuple((k, _resolve_val_locs(v, base_dir)) for k, v in items))
        case abt.RecordVal(fields):
            return abt.RecordVal(tuple((k, _resolve_val_locs(v, base_dir)) for k, v in fields))
        case abt.InjVal(tag, payload):
            return abt.InjVal(tag, _resolve_val_locs(payload, base_dir, keep_bare_folder=keep_bare_folder))
        case abt.DynVal(payload):
            return abt.DynVal(_resolve_val_locs(payload, base_dir))
        case _:
            return val


def read_inputs_yaml(inputs_file: str | Path) -> dict[str, Any]:
    """Load a YAML job-inputs mapping from `inputs_file`."""
    raw = load_cwl_yaml(Path(inputs_file).read_text(encoding="utf-8"))
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise diagnostics.SophiosError.error(
            diagnostics.Code.E102,
            f"Inputs file {str(inputs_file)!r} must contain a YAML mapping, got {type(raw).__name__}",
            "Write a top-level mapping of input names to values.",
        )
    return dict(raw)


def _resolve_raw_cwl_node(value: Any, base_dir: Path, *, is_output_target: bool = False) -> Any:
    if isinstance(value, list):
        return [_resolve_raw_cwl_node(it, base_dir, is_output_target=is_output_target) for it in value]
    if isinstance(value, dict):
        cls_name = value.get("class")
        if cls_name in ("File", "Directory"):
            copied = dict(value)
            keep_bare = is_output_target and cls_name == "Directory"
            for key in ("path", "location"):
                if isinstance(raw_p := copied.get(key), str):
                    copied[key] = _resolve_loc(raw_p, base_dir, keep_bare_folder=keep_bare)
            if isinstance(sec := copied.get("secondaryFiles"), list):
                copied["secondaryFiles"] = [_resolve_raw_cwl_node(s, base_dir) for s in sec]
            return copied
        return {k: _resolve_raw_cwl_node(v, base_dir) for k, v in value.items()}
    return value


def resolve_cwl_job_paths(
    job: Mapping[str, Any], base_dir: Path, *, output_targets: Collection[str] = ()
) -> dict[str, Any]:
    """Resolve relative `File`/`Directory` paths in a CWL job dictionary against `base_dir`."""
    targets = set(output_targets)
    return {
        k: _resolve_raw_cwl_node(v, base_dir, is_output_target=k in targets)
        for k, v in job.items()
    }


def _normalize_job_node_formats(node: Any) -> Any:
    if isinstance(node, list):
        return [_normalize_job_node_formats(it) for it in node]
    if isinstance(node, Mapping):
        copied = {k: _normalize_job_node_formats(v) for k, v in node.items()}
        if copied.get("class") == "File" and isinstance(fmts := copied.get("format"), list):
            if len(fmts) == 1 and isinstance(fmts[0], str):
                copied["format"] = fmts[0]
            else:
                copied.pop("format", None)
        return copied
    return copy.deepcopy(node)


def runner_job_inputs(
    raw_inputs: Mapping[str, Any],
    output_targets: Collection[str] = (),
    *,
    empty_directory: EmptyDirectory = directory_literal,
) -> dict[str, Any]:
    """Convert writable `output_targets` bare folder names into empty CWL `Directory` objects."""
    targets = set(output_targets)
    out: dict[str, Any] = {}
    for k, val in raw_inputs.items():
        if k in targets:
            if isinstance(val, str) and _is_bare_folder_name(val):
                out[k] = empty_directory(val)
                continue
            if isinstance(val, Mapping) and val.get("class") == "Directory":
                cand = val.get("path") or val.get("location") or val.get("basename")
                if isinstance(cand, str) and _is_bare_folder_name(cand) and "listing" not in val:
                    out[k] = empty_directory(cand)
                    continue
        out[k] = _normalize_job_node_formats(val)
    return out


_CWL_DOCUMENT_FIELDS = ("$namespaces", "$schemas", "cwlVersion")
_CWL_V10_IMPLIED_HINTS: dict[str, dict[str, Any]] = {
    "LoadListingRequirement": {"loadListing": "deep_listing"},
    "NetworkAccess": {"networkAccess": True},
}
_CWLTOOL_RENAMES: dict[str, str] = {
    f"{ns}{cls}": cls
    for ns in ("cwltool:", "http://commonwl.org/cwltool#")
    for cls in ("LoadListingRequirement", "NetworkAccess")
}


def _rename_cwltool_classes(section: Any) -> Any:
    if isinstance(section, dict):
        return {_CWLTOOL_RENAMES.get(k, k): v for k, v in section.items()}
    if isinstance(section, list):
        return [
            {**it, "class": _CWLTOOL_RENAMES.get(it["class"], it["class"])}
            if isinstance(it, dict) and "class" in it
            else it
            for it in section
        ]
    return section


def _declared_req_classes(section: Any) -> set[str]:
    if isinstance(section, dict):
        return set(section)
    if isinstance(section, list):
        return {str(it["class"]) for it in section if isinstance(it, dict) and "class" in it}
    return set()


def _iter_cwl_steps(doc: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Return `(step_id, step_dict)` pairs from a CWL Workflow's mapping or list `steps:` section."""
    steps = doc.get("steps")
    if isinstance(steps, dict):
        return [(str(sid), sdoc) for sid, sdoc in steps.items() if isinstance(sdoc, dict)]
    if isinstance(steps, list):
        return [(str(sdoc.get("id", f"step_{i}")), sdoc) for i, sdoc in enumerate(steps, 1) if isinstance(sdoc, dict)]
    return []


def _parse_artifact_files(artifact: Artifact) -> dict[str, dict[str, Any]]:
    """Parse every YAML mapping in `artifact.files` keyed by normalized POSIX path."""
    return {
        PurePosixPath(rel).as_posix(): loaded
        for rel, text in artifact.files.items()
        if isinstance(loaded := load_cwl_yaml(text), dict)
    }


def _prepare_embedded_cwl_process(process: dict[str, Any]) -> dict[str, Any]:
    """Preserve CWL v1.0 implied hints and list-normalize `secondaryFiles` before stripping `cwlVersion`."""
    node = copy.deepcopy(process)
    if node.get("cwlVersion") == "v1.0":
        for sec in ("hints", "requirements"):
            if sec in node:
                node[sec] = _rename_cwltool_classes(node[sec])
        declared = _declared_req_classes(node.get("hints")) | _declared_req_classes(node.get("requirements"))
        implied = {k: copy.deepcopy(v) for k, v in _CWL_V10_IMPLIED_HINTS.items() if k not in declared}
        if implied:
            hints = node.get("hints")
            if isinstance(hints, list):
                node["hints"] = [{"class": k, **v} for k, v in implied.items()] + hints
            else:
                node["hints"] = {**implied, **(hints or {})}
    for sec in ("inputs", "outputs"):
        ports = node.get(sec)
        pvals = ports.values() if isinstance(ports, dict) else (ports if isinstance(ports, list) else ())
        for pval in pvals:
            if isinstance(pval, dict) and "secondaryFiles" in pval and not isinstance(pval["secondaryFiles"], list):
                pval["secondaryFiles"] = [pval["secondaryFiles"]]
    return node


def _unpacked(doc: dict[str, Any]) -> dict[str, Any]:
    """A packed document (`$graph`) as its `#main` process, each `run: "#id"` in it carrying that graph entry."""
    if "$graph" not in doc:
        return doc
    graph = {"#" + entry["id"].removeprefix("#"): entry for entry in doc["$graph"]}

    # cwltool shares named definitions across graph entries using local $import references.
    definitions: dict[str, dict[str, Any]] = {}
    pending: list[Any] = list(graph.values())
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            for field in ("id", "name"):
                ident = node.get(field)
                if isinstance(ident, str) and ident.startswith("#"):
                    definitions[ident] = node
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)

    def carried(node: Any) -> Any:
        if isinstance(node, list):
            return [carried(item) for item in node]
        if not isinstance(node, dict):
            return node
        if set(node) == {"$import"} and node["$import"] in definitions:
            return carried(definitions[node["$import"]])
        out = {key: carried(value) for key, value in node.items()}
        if isinstance(node.get("run"), str) and node["run"] in graph:
            out["run"] = carried(graph[node["run"]])
        return out

    main: dict[str, Any] = carried(graph["#main"])
    return main | {field: doc[field] for field in _CWL_DOCUMENT_FIELDS if field in doc}


def inline_cwl_artifact(artifact: Artifact) -> tuple[dict[str, Any], Artifact]:
    """Inline all step `run:` file references in `artifact` into one self-contained CWL v1.2 document."""
    parsed_files = _parse_artifact_files(artifact)

    def _embed_step(sdoc: dict[str, Any], parent_doc: dict[str, Any], cur_parent: PurePosixPath) -> None:
        """`sdoc` running its process in place: a file it names, or a process already written in it, inlined in turn."""
        run_ref = sdoc.get("run")
        if isinstance(run_ref, dict):
            process = _inline_doc(run_ref, cur_parent)
        elif isinstance(run_ref, str):
            norm_rel = (cur_parent / run_ref).as_posix()
            if norm_rel not in parsed_files:
                return
            process = _inline_doc(_unpacked(parsed_files[norm_rel]), PurePosixPath(norm_rel).parent)
        else:
            return
        child = _prepare_embedded_cwl_process(process)
        merged_ns = dict(parent_doc.get("$namespaces") or {}) | dict(child.get("$namespaces") or {})
        merged_schemas = list(
            dict.fromkeys(list(parent_doc.get("$schemas") or []) + list(child.get("$schemas") or []))
        )
        if merged_ns:
            parent_doc["$namespaces"] = merged_ns
        if merged_schemas:
            parent_doc["$schemas"] = merged_schemas
        for doc_field in _CWL_DOCUMENT_FIELDS:
            child.pop(doc_field, None)
        sdoc["run"] = child

    def _inline_doc(doc: dict[str, Any], cur_parent: PurePosixPath) -> dict[str, Any]:
        node = copy.deepcopy(doc)
        for _, sdoc in _iter_cwl_steps(node):
            _embed_step(sdoc, node, cur_parent)
        return node

    root_key = PurePosixPath(artifact.root_file).as_posix()
    inlined = _inline_doc(parsed_files[root_key], PurePosixPath(root_key).parent)
    single = Artifact("cwl", artifact.root_file, {artifact.root_file: dump_cwl(inlined)})
    return inlined, single


def bind_workflow_inputs(
    workflow: abt.Workflow,
    inputs: Mapping[str, Any] | None = None,
    *,
    target: str = "cwl",
    out_targets: frozenset[str] = frozenset(),
    root_dir: Path | None = None,
    inputs_root_dir: Path | None = None,
    resolve_relative: bool = False,
    require_all: bool = False,
) -> tuple[dict[str, abt.Val], dict[str, abt.Val]]:
    """Validate, coerce, and default workflow inputs; raise `E201` on unknown or (when `require_all`) missing ports."""
    given = dict(inputs or {})
    ports_by_name = {p.name: p for p in workflow.inputs}
    unknown = sorted(set(given) - set(ports_by_name))
    if unknown:
        raise diagnostics.SophiosError.error(
            diagnostics.Code.E201,
            f"Unknown workflow input(s): {', '.join(unknown)}",
            f"Declared inputs are: {', '.join(ports_by_name) or '(none)'}.",
        )
    if require_all:
        missing = [
            p.name for p in workflow.inputs
            if p.name not in given and p.default is None and not types.is_opt(p.typ)
        ]
        if missing:
            raise diagnostics.SophiosError.error(
                diagnostics.Code.E201,
                f"Missing required workflow input(s): {', '.join(missing)}",
                f"Supply values for: {', '.join(missing)}.",
            )
    bound_vals: dict[str, abt.Val] = {}
    resolved_vals: dict[str, abt.Val] = {}
    eff_dir = root_dir.resolve() if (resolve_relative and root_dir is not None) else None
    given_dir = inputs_root_dir.resolve() if (resolve_relative and inputs_root_dir is not None) else eff_dir
    for port in workflow.inputs:
        is_out_t = port.name in out_targets
        keep_bare = is_out_t and target == "cwl"
        if port.name in given:
            bval = coerce_runtime_val(given[port.name], port.typ, port_name=port.name,
                                      base_dir=None, is_output_target=is_out_t)
            bound_vals[port.name] = bval
            resolved_vals[port.name] = _resolve_val_locs(bval, given_dir, keep_bare_folder=keep_bare)
        elif port.default is not None:
            bound_vals[port.name] = port.default
            resolved_vals[port.name] = _resolve_val_locs(port.default, eff_dir, keep_bare_folder=keep_bare)
    return bound_vals, resolved_vals


def lower_for_runtime(
    workflow: abt.Workflow,
    *,
    target: str = "cwl",
    inputs: Mapping[str, Any] | None = None,
    root_dir: Path | None = None,
    inputs_root_dir: Path | None = None,
    resolve_relative: bool = False,
    require_inputs: bool = False,
    inline_cwl: bool = False,
    container_engine: str = "docker",
    notes: tuple[diagnostics.Diagnostic, ...] = (),
) -> PreparedLowered:
    """Validate inputs and lower `workflow` to `target` (`'cwl'` or `'nextflow'`)."""
    if target not in ("cwl", "nextflow"):
        raise ValueError(f"unknown target {target!r}; the targets are cwl, nextflow")

    checked = statics.check_workflow(workflow)
    if not checked.ok:
        from sophios.surface import wic

        raise diagnostics.SophiosError([wic.static_error_to_diagnostic(e) for e in checked.errors])

    given = dict(inputs or {})
    if target == "cwl":
        workflow, given = name_folders_in_job(workflow, given)
    out_targets = find_service_output_folders(workflow)
    bound_vals, resolved_vals = bind_workflow_inputs(
        workflow,
        given,
        target=target,
        out_targets=out_targets,
        root_dir=root_dir,
        inputs_root_dir=inputs_root_dir,
        resolve_relative=resolve_relative,
        require_all=require_inputs,
    )

    if target == "cwl":
        report = CwlBackdoor().compile(workflow)
    else:
        nf_engine = container_engine if container_engine in NF_ENGINE_CONFIG else "docker"
        report = NextflowBackdoor(engine=nf_engine).compile(workflow)

    if isinstance(report, Refused):
        raise diagnostics.SophiosError(report.diagnostics)
    assert isinstance(report, Lowered)
    artifact = report.artifact

    bound_cwl = {p.name: encode_cwl(bound_vals[p.name], p.typ) for p in workflow.inputs if p.name in bound_vals}
    if target == "cwl":
        job_inputs = {
            p.name: encode_cwl(resolved_vals[p.name], p.typ) for p in workflow.inputs if p.name in resolved_vals
        }
        if inline_cwl:
            _, artifact = inline_cwl_artifact(artifact)
    else:
        job_inputs = {
            p.name: encode_nextflow(resolved_vals[p.name], p.typ) for p in workflow.inputs if p.name in resolved_vals
        }
        files = dict(artifact.files)
        files["nextflow_params.json"] = dumps_nextflow_params(job_inputs)
        artifact = Artifact("nextflow", artifact.root_file, files)

    merged: list[diagnostics.Diagnostic] = []
    for note in (*notes, *report.notes):
        if note not in merged:
            merged.append(note)
    return PreparedLowered(
        workflow=workflow,
        artifact=artifact,
        target=target,
        job_inputs=job_inputs,
        bound_inputs=bound_cwl,
        output_targets=out_targets,
        notes=tuple(merged),
    )


def _authored_step(origin: object) -> tuple[str, int] | None:
    """Authored 0.0.1 step name and index, when the origin handle carries them."""
    if getattr(origin, "synthesized", False):
        return None
    name = getattr(origin, "authored_name", None)
    index = getattr(origin, "index", None)
    if isinstance(name, str) and isinstance(index, int):
        return name, index
    return None


def _step_display_and_children(
    workflow: abt.Workflow | None,
) -> tuple[dict[str, str], dict[str, abt.Workflow]]:
    if workflow is None:
        return {}, {}
    counts: dict[str, int] = {}
    for b in workflow.bindings:
        authored = _authored_step(b.meta.origin)
        if authored is not None:
            counts[authored[0]] = counts.get(authored[0], 0) + 1
    renames: dict[str, str] = {}
    children: dict[str, abt.Workflow] = {}
    for b in workflow.bindings:
        authored = _authored_step(b.meta.origin)
        if authored is not None:
            base, index = authored
            renames[b.meta.step_id] = f"{base}@{index}" if counts[base] > 1 else base
        expr = b.expr
        while isinstance(expr, abt.MapExpr):
            expr = expr.body
        if isinstance(expr, abt.CallExpr) and isinstance(expr.target, abt.Workflow):
            children[b.meta.step_id] = expr.target
    return renames, children


def _flatten_cwl_artifact(artifact: Artifact, workflow: abt.Workflow) -> dict[str, str]:
    """Flatten multi-file `artifact` into `<root>.cwl` + `<root>~<step_address>.cwl` for isolated provenance."""
    if len(artifact.files) <= 1:
        return dict(artifact.files)
    parsed_files = _parse_artifact_files(artifact)

    root_key = PurePosixPath(artifact.root_file).as_posix()
    if root_key not in parsed_files:
        return dict(artifact.files)

    out_files: dict[str, str] = {}

    def _emit_flat(doc: dict[str, Any], cur_rel: str, prefix: str, cur_wf: abt.Workflow | None, dest_name: str) -> None:
        node = copy.deepcopy(doc)
        cur_parent = PurePosixPath(cur_rel).parent
        renames, child_wfs = _step_display_and_children(cur_wf)
        for sid, sdoc in _iter_cwl_steps(node):
            run_ref = sdoc.get("run")
            if not isinstance(run_ref, str):
                continue
            cand_rel = (cur_parent / run_ref).as_posix() if str(cur_parent) != "." else run_ref
            norm_rel = PurePosixPath(cand_rel).as_posix()
            if norm_rel not in parsed_files:
                continue
            step_label = renames.get(sid, sid)
            child_prefix = f"{prefix}~{step_label}"
            child_dest = f"{child_prefix}.cwl"
            sdoc["run"] = child_dest
            _emit_flat(parsed_files[norm_rel], norm_rel, child_prefix, child_wfs.get(sid), child_dest)
        out_files[dest_name] = dump_cwl(node)

    root_stem = Path(artifact.root_file).stem
    _emit_flat(parsed_files[root_key], root_key, root_stem, workflow, Path(artifact.root_file).name)
    return out_files


def write_cwl_bundle(
    lowered: PreparedLowered,
    basepath: Path,
    *,
    inputs_file: str = "",
    empty_directory: EmptyDirectory = directory_literal,
) -> Path:
    """Write CWL `lowered.artifact` and merged `<stem>_inputs.yml` into `basepath`."""
    basepath.mkdir(parents=True, exist_ok=True)
    flat_files = _flatten_cwl_artifact(lowered.artifact, lowered.workflow)
    for rel, text in flat_files.items():
        dest = basepath / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")

    root_cwl = basepath / Path(lowered.artifact.root_file).name
    merged = dict(lowered.job_inputs)
    if inputs_file:
        in_path = Path(inputs_file)
        extra = resolve_cwl_job_paths(read_inputs_yaml(in_path), in_path.resolve().parent,
                                      output_targets=lowered.output_targets)
        merged.update(extra)
    rendered_job = runner_job_inputs(merged, lowered.output_targets, empty_directory=empty_directory)
    job_path = basepath / f"{root_cwl.stem}_inputs.yml"
    job_path.write_text(dump_cwl(rendered_job), encoding="utf-8")
    return root_cwl


def extract_input_file_entries(values: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    """Return `(input_name, kind, raw_path_or_uri)` for every CWL `File` or `Directory` entry in `values`."""
    entries: list[tuple[str, str, str]] = []

    def _walk(name: str, obj: Any) -> None:
        if isinstance(obj, list):
            for item in obj:
                _walk(name, item)
        elif isinstance(obj, Mapping):
            kind = obj.get("class")
            if kind in ("File", "Directory"):
                raw_loc = obj.get("location") or obj.get("path")
                if isinstance(raw_loc, str):
                    entries.append((name, str(kind), raw_loc))
                for sec in obj.get("secondaryFiles") or ():
                    _walk(name, sec)
            else:
                for v in obj.values():
                    _walk(name, v)

    for top_name, top_val in values.items():
        _walk(top_name, top_val)
    return entries


def cwl_containers_from_files(documents: Collection[Path]) -> list[dict[str, str | None]]:
    """Scan CWL YAML documents (and any referenced relative `.cwl` files) for `DockerRequirement` entries."""
    seen_paths: set[Path] = set()
    found: list[dict[str, str | None]] = []
    seen_reqs: set[tuple[str | None, ...]] = set()
    docker_keys = ("dockerPull", "dockerImageId", "dockerLoad", "dockerImport", "dockerFile")
    out_keys = ("pull", "image_id", "load", "import_", "build")

    def _scan_dict(doc: Mapping[str, Any], base_dir: Path) -> None:
        for sec in ("requirements", "hints"):
            entries = doc.get(sec)
            if isinstance(entries, Mapping):
                docker_entry = entries.get("DockerRequirement")
                items: list[Any] = [docker_entry] if docker_entry is not None else []
            elif isinstance(entries, list):
                items = entries
            else:
                items = []
            for req in items:
                if not isinstance(req, Mapping):
                    continue
                if not isinstance(entries, Mapping) and req.get("class") != "DockerRequirement":
                    continue
                if any(k in req for k in docker_keys):
                    tup = tuple(str(req[k]) if req.get(k) else None for k in docker_keys)
                    if tup not in seen_reqs:
                        seen_reqs.add(tup)
                        found.append(dict(zip(out_keys, tup)))
        if isinstance(graph := doc.get("$graph"), list):
            for gitem in graph:
                if isinstance(gitem, Mapping):
                    _scan_dict(gitem, base_dir)
        for _, step in _iter_cwl_steps(doc):
            run_val = step.get("run")
            if isinstance(run_val, Mapping):
                _scan_dict(run_val, base_dir)
            elif isinstance(run_val, str) and not run_val.startswith("#"):
                child_p = (base_dir / run_val).resolve()
                if child_p.is_file():
                    _scan_path(child_p)

    def _scan_path(path: Path) -> None:
        resolved = path.resolve()
        if resolved in seen_paths or not resolved.is_file():
            return
        seen_paths.add(resolved)
        loaded = load_cwl_yaml(resolved.read_text(encoding="utf-8"))
        if isinstance(loaded, Mapping):
            _scan_dict(loaded, resolved.parent)

    for doc_path in documents:
        _scan_path(doc_path)
    return found


def workflow_resource_summary(
    workflow: abt.Workflow,
) -> tuple[tuple[int, int, int], tuple[tuple[str, diagnostics.SourceSpan | None], ...]]:
    """Return `((max_cores, max_mem_mib, max_gpus), steps_without_memory)` across `workflow` and its subworkflows."""
    max_cores = 1
    max_mem_mib = 0
    max_gpus = 0
    no_mem_steps: list[tuple[str, diagnostics.SourceSpan | None]] = []

    def _span_of(origin: object) -> diagnostics.SourceSpan | None:
        if isinstance(origin, diagnostics.SourceSpan):
            return origin
        cand = getattr(origin, "span", None)
        return cand if isinstance(cand, diagnostics.SourceSpan) else None

    def _walk_expr(expr: abt.Expr, step_name: str, span: diagnostics.SourceSpan | None) -> None:
        nonlocal max_cores, max_mem_mib, max_gpus
        match expr:
            case abt.CallExpr(target, _):
                if isinstance(target, abt.Workflow):
                    _walk_wf(target, prefix=step_name)
                elif isinstance(target, (abt.ExecTask, abt.ScriptTask, abt.OpaqueTask)):
                    needs = target.needs
                    if needs.cores is not None:
                        max_cores = max(max_cores, int(needs.cores))
                    if needs.memory_bytes is not None and needs.memory_bytes > 0:
                        max_mem_mib = max(max_mem_mib, math.ceil(needs.memory_bytes / (1024 * 1024)))
                    else:
                        no_mem_steps.append((step_name, span))
                    if needs.gpus is not None and needs.gpus > 0:
                        max_gpus = max(max_gpus, int(needs.gpus))
            case (
                abt.GuardExpr(_, body)
                | abt.TolerateExpr(_, body)
                | abt.AfterExpr(_, body)
                | abt.MapExpr(_, body, _)
                | abt.LoopExpr(_, _, _, _, body)
            ):
                _walk_expr(body, step_name, span)
            case abt.CaseExpr(_, arms):
                for arm in arms:
                    _walk_expr(arm.body, step_name, span)
            case abt.ChooseExpr(branches, default):
                for br in branches:
                    _walk_expr(br.body, step_name, span)
                _walk_expr(default, step_name, span)
            case _:
                pass

    def _walk_wf(wf: abt.Workflow, prefix: str = "") -> None:
        for b in wf.bindings:
            authored = getattr(b.meta.origin, "authored_name", None)
            local = authored if isinstance(authored, str) else b.meta.step_id
            qual = f"{prefix}~{local}" if prefix else local
            _walk_expr(b.expr, qual, _span_of(b.meta.origin))

    _walk_wf(workflow)
    return (max_cores, max_mem_mib, max_gpus), tuple(no_mem_steps)
