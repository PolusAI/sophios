"""Stage-3 capability, 53-bit integer domain, and opaque CWL packing audit."""
from collections.abc import Mapping
import shutil
import subprocess
import sys
from typing import Any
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
        if sys.platform == "win32" or not isinstance(raw_path, str) or not shutil.which("cwltool"):
            out.append(
                cwl_diag(
                    diagnostics.Code.E303,
                    f"Opaque('cwl') {task.name!r} uses relative $include/$import/run references and requires cwltool --pack",
                    "Install `cwltool` on PATH (POSIX) or pre-pack the CWL file.",
                    origin,
                )
            )
            return
        if raw_path in packed:
            return
        try:
            packed[raw_path] = subprocess.run(
                ["cwltool", "--pack", raw_path],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        except subprocess.CalledProcessError as exc:
            out.append(
                cwl_diag(
                    diagnostics.Code.E303,
                    f"Failed to pack Opaque('cwl') {task.name!r} with `cwltool --pack`",
                    "Check relative $include/$import/run paths in the CWL file.",
                    origin,
                    upstream=(exc.stderr or exc.stdout or str(exc)).strip(),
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
