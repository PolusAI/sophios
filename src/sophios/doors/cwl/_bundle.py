"""CWL v1.2 artifact transforms: flat `<root>~<step>.cwl` emission and pure-Python single-file inlining."""
from collections.abc import Mapping
import copy
from pathlib import Path, PurePosixPath
from typing import Any

from sophios.doors.protocols import Artifact
from .codec import dump_cwl, load_cwl_yaml

__all__ = ["flatten_cwl_artifact", "inline_cwl_artifact"]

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


def flatten_cwl_artifact(artifact: Artifact) -> Artifact:
    """Flatten a multi-file CWL `artifact` into `<root>.cwl` + `<root>~<step_address>.cwl`."""
    if len(artifact.files) <= 1:
        return artifact
    parsed_files = _parse_artifact_files(artifact)
    root_key = PurePosixPath(artifact.root_file).as_posix()
    if root_key not in parsed_files:
        return artifact

    out_files: dict[str, str] = {}

    def _emit_flat(doc: dict[str, Any], cur_rel: str, prefix: str, dest_name: str) -> None:
        node = copy.deepcopy(doc)
        cur_parent = PurePosixPath(cur_rel).parent
        for sid, sdoc in _iter_cwl_steps(node):
            run_ref = sdoc.get("run")
            if not isinstance(run_ref, str):
                continue
            cand_rel = (cur_parent / run_ref).as_posix() if str(cur_parent) != "." else run_ref
            norm_rel = PurePosixPath(cand_rel).as_posix()
            if norm_rel not in parsed_files:
                continue
            child_prefix = f"{prefix}~{sid}"
            child_dest = f"{child_prefix}.cwl"
            sdoc["run"] = child_dest
            _emit_flat(parsed_files[norm_rel], norm_rel, child_prefix, child_dest)
        out_files[dest_name] = dump_cwl(node)

    root_name = Path(artifact.root_file).name
    _emit_flat(parsed_files[root_key], root_key, Path(root_name).stem, root_name)
    return Artifact("cwl", root_name, out_files)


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
