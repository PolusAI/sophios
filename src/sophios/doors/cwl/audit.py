"""Stage-3 capability, 53-bit integer domain, and opaque CWL packing audit."""
from collections.abc import Mapping
import contextlib
import io
import json
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from cwltool.context import LoadingContext
from cwltool.load_tool import default_loader, fetch_document, resolve_and_validate_document
from cwltool.pack import pack

from sophios import diagnostics
from sophios.doors.protocols import IntDomain, audit_workflow_common
from sophios.kernel import abt
from .codec import CWL_MAX_SAFE_INT, check_cwl_type, cwl_diag, load_cwl_yaml

__all__ = ["audit_cwl_workflow"]

_CWL_INTS = IntDomain(
    "cwl",
    "CWL 53-bit IEEE-754 exact domain",
    CWL_MAX_SAFE_INT,
    "Use an integer within ±(2^53 - 1) or compile to a 64-bit target.",
)


def _relocation(payload: Mapping[str, Any]) -> Literal["resolve", "pack"] | None:
    """Only an already foreign document can reach this point. Pack when referenced processes must travel with it."""
    doc = load_cwl_yaml(payload["text"])
    workflow = payload.get("is_workflow")
    graph = isinstance(doc, Mapping) and "$graph" in doc
    needs_resolution = False
    stack: list[Any] = [doc]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, Mapping):
            run = node.get("run")
            if workflow and isinstance(run, str) and not run.startswith("#"):
                return "pack"
            if "$import" in node and workflow:
                # An imported step may itself call another file.
                return "pack"
            if "$include" in node or "$import" in node:
                needs_resolution = True
            schemas = node.get("$schemas")
            if isinstance(schemas, list) and any(isinstance(ref, str) and not urlsplit(ref).scheme for ref in schemas):
                needs_resolution = True
            if node.get("class") in ("File", "Directory"):
                ref = node.get("location") or node.get("path")
                if isinstance(ref, str) and not urlsplit(ref).scheme and not Path(ref).is_absolute():
                    needs_resolution = True
            stack.extend(node.values())
    if needs_resolution:
        return "pack" if graph else "resolve"
    return None


def _check_cwl_after(
    deps: tuple[str, ...],
    zero_out_opaque: frozenset[str],
    origin: object | None,
    out: list[diagnostics.Diagnostic],
) -> None:
    for dep in deps:
        if dep in zero_out_opaque:
            out.append(
                cwl_diag(
                    diagnostics.Code.E303,
                    f"CWL cannot order a step `after:` 0-output opaque CWL step {dep!r}",
                    "Declare an output port on the opaque CWL tool or compile to Nextflow.",
                    origin,
                )
            )


def audit_cwl_workflow(
    wf: abt.Workflow, diags: list[diagnostics.Diagnostic], relocated: dict[int, str]
) -> None:
    """Collect Stage-3 CWL capability diagnostics and resolve source-relative references in foreign CWL dependencies."""

    def on_opaque(
        task: abt.OpaqueTask,
        _in_map: bool,
        _in_gated: bool,
        origin: object | None,
        out: list[diagnostics.Diagnostic],
    ) -> None:
        payload = task.payload
        if not (isinstance(payload, Mapping) and isinstance(payload.get("text"), str)):
            out.append(
                cwl_diag(
                    diagnostics.Code.E303,
                    f"Opaque('cwl') task {task.name!r} missing verbatim CWL payload",
                    "Import CWL tool via CwlImporter.",
                    origin,
                )
            )
            return
        if id(task) in relocated:
            return
        try:
            # The packer reads a bare path as a URL (`D:` is a scheme) and narrates each step it reads on stderr.
            with contextlib.redirect_stderr(io.StringIO()):
                mode = _relocation(payload)
                if mode is None:
                    return
                uri = payload.get("source_uri")
                if uri is None and isinstance(raw_path := payload.get("path"), str):
                    uri = Path(raw_path).resolve().as_uri()
                if not isinstance(uri, str):
                    raise ValueError("Source-relative references require the original document URI.")
                # Resolve against the declaring document before emitting under _tools/ or embedding it.
                loader = default_loader()
                loader.cache[uri] = payload["text"]
                context = LoadingContext({"loader": loader, "skip_schemas": True, "do_update": False})
                if mode == "pack":
                    document: Any = pack(context, uri)
                else:
                    context, raw, uri = fetch_document(uri, context)
                    context, uri = resolve_and_validate_document(context, raw, uri, preprocess_only=True)
                    assert context.loader is not None
                    document, _ = context.loader.resolve_ref(uri)
                relocated[id(task)] = json.dumps(document, indent=2)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 — loader and packer failures become E303
            out.append(
                cwl_diag(
                    diagnostics.Code.E303,
                    f"Failed to resolve references in Opaque('cwl') {task.name!r}",
                    "Check source-relative files and imports in the CWL document.",
                    origin,
                    upstream=str(exc),
                )
            )

    audit_workflow_common(
        wf,
        domain=_CWL_INTS,
        check_type=check_cwl_type,
        on_opaque=on_opaque,
        out=diags,
        check_expr_types=True,
        on_after=_check_cwl_after,
    )
