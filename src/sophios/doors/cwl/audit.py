"""Stage-3 capability, 53-bit integer domain, and opaque CWL packing audit."""
from collections.abc import Mapping
import contextlib
import io
import json
from pathlib import Path
from typing import Any
from cwltool.context import LoadingContext
from cwltool.load_tool import default_loader
from cwltool.pack import pack
from ruamel.yaml import YAML

from sophios import diagnostics
from sophios.doors.protocols import IntDomain, audit_workflow_common
from sophios.kernel import abt
from .codec import CWL_MAX_SAFE_INT, check_cwl_type, cwl_diag

__all__ = ["audit_cwl_workflow"]

_CWL_INTS = IntDomain(
    "cwl",
    "CWL 53-bit IEEE-754 exact domain",
    CWL_MAX_SAFE_INT,
    "Use an integer within ±(2^53 - 1) or compile to a 64-bit target.",
)


def _opaque_needs_pack(payload: Mapping[str, Any]) -> bool:
    if payload.get("is_workflow"):
        return True
    raw_text = payload.get("text")
    if not isinstance(raw_text, str):
        return False
    if "$include" not in raw_text and "$import" not in raw_text:
        return False
    try:
        parsed = YAML(typ="safe").load(raw_text)
    except Exception:  # noqa: BLE001 — already validated at import
        return True
    stack: list[Any] = [parsed]
    while stack:
        node = stack.pop()
        if isinstance(node, Mapping):
            if "$include" in node or "$import" in node:
                return True
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return False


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
    wf: abt.Workflow, diags: list[diagnostics.Diagnostic], packed: dict[str, str]
) -> None:
    """Collect Stage-3 CWL capability diagnostics and pre-pack multi-file opaque CWL dependencies."""

    def on_opaque(
        task: abt.OpaqueTask,
        _in_map: bool,
        _in_gated: bool,
        origin: object | None,
        out: list[diagnostics.Diagnostic],
    ) -> None:
        payload = task.payload
        if not (isinstance(payload, Mapping) and "text" in payload):
            out.append(
                cwl_diag(
                    diagnostics.Code.E303,
                    f"Opaque('cwl') task {task.name!r} missing verbatim CWL payload",
                    "Import CWL tool via CwlImporter.",
                    origin,
                )
            )
            return
        if not _opaque_needs_pack(payload):
            return
        raw_path = payload.get("path")
        if not isinstance(raw_path, str):
            out.append(
                cwl_diag(
                    diagnostics.Code.E303,
                    f"Opaque('cwl') {task.name!r} has relative $include/$import/run references and no file to pack",
                    "Import the CWL tool from its file, or pre-pack it.",
                    origin,
                )
            )
            return
        if raw_path in packed:
            return
        try:
            # The packer reads a bare path as a URL (`D:` is a scheme) and narrates each step it reads on stderr.
            with contextlib.redirect_stderr(io.StringIO()):
                context = LoadingContext({"loader": default_loader(), "skip_schemas": True, "do_update": False})
                packed[raw_path] = json.dumps(pack(context, Path(raw_path).resolve().as_uri()), indent=2)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 — packer failures become E303
            out.append(
                cwl_diag(
                    diagnostics.Code.E303,
                    f"Failed to pack Opaque('cwl') {task.name!r}",
                    "Check relative $include/$import/run paths in the CWL file.",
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
