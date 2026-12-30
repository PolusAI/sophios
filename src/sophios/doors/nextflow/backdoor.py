"""Nextflow DSL2 (v26+) back door façade over Layer-1 processes and Layer-2 `Ch[A, T]` lowering."""
from collections.abc import Mapping
from dataclasses import dataclass
import json
from typing import Any

from sophios import diagnostics
from sophios.doors.protocols import (
    Artifact,
    Lowered,
    Refused,
    TargetReport,
    lower_tolerate_workflows,
    sanitize_ident,
)
from sophios.kernel import abt, types
from .audit import any_container, audit_workflow, find_service_output_folders
from .codec import (
    NF_MAX_SAFE_INT,
    NfIntOverflowError,
    decode_nextflow,
    dumps_nextflow_params,
    encode_nextflow,
    groovy_single_quote,
    is_valid_nf_output_name,
    nf_diag,
)
from .layer2 import Layer2Compiler

__all__ = [
    "NF_ENGINE_CONFIG",
    "NF_MAX_SAFE_INT",
    "NF_OUTPUT_MARKER",
    "NF_TOLERATED_MARKER",
    "NEXTFLOW_CONFIG",
    "NEXTFLOW_PARAMS",
    "NEXTFLOW_SCRIPT",
    "NextflowBackdoor",
    "NfIntOverflowError",
    "ServiceBundle",
    "decode_nextflow",
    "dumps_nextflow_params",
    "encode_nextflow",
    "find_service_output_folders",
    "groovy_single_quote",
]

NEXTFLOW_SCRIPT = "workflow.nf"
NEXTFLOW_CONFIG = "nextflow.config"
NEXTFLOW_PARAMS = "nextflow_params.json"
NF_OUTPUT_MARKER = "sophios-output"
NF_TOLERATED_MARKER = "sophios-tolerated"
NF_ENGINE_CONFIG = ("docker", "singularity")


@dataclass(frozen=True, slots=True)
class ServiceBundle:
    """Single-file Nextflow service pipeline, parameter JSON, and writable output folder names."""

    script: str
    params: dict[str, Any]
    output_folders: frozenset[str]


def _render_config(containers_enabled: bool, engine: str, rules: tuple[str, ...] = ()) -> str:
    enabled = "true" if containers_enabled else "false"
    if engine == "singularity":
        lines = [f"singularity {{ enabled = {enabled}; autoMounts = true }}"]
    else:
        lines = [f"docker.enabled = {enabled}"]
    if rules:
        lines.append("process {\n" + "\n".join(rules) + "\n}")
    return "\n".join(lines) + "\n"


class NextflowBackdoor:
    """Nextflow DSL2 (v26+) back door satisfying `doors.protocols.Backdoor`."""

    target: str = "nextflow"

    def __init__(self, *, engine: str = "docker") -> None:
        if engine not in ("docker", "singularity"):
            raise ValueError(f"Unsupported Nextflow container engine: {engine!r}")
        self._engine = engine

    def check_type(self, typ: types.Type) -> tuple[diagnostics.Diagnostic, ...]:
        """Verify Nextflow representation injectivity for `typ`."""
        _ = typ
        return ()

    def compile(self, workflow: abt.Workflow) -> TargetReport:
        """Lower a statically checked Kernel `Workflow` into a Nextflow DSL2 artifact bundle."""
        diags: list[diagnostics.Diagnostic] = []
        audit_workflow(workflow, False, diags)
        if diags:
            return Refused(tuple(diags))
        lowered_wf = lower_tolerate_workflows(workflow)
        if lowered_wf is not workflow:
            audit_workflow(lowered_wf, False, diags)
            if diags:
                return Refused(tuple(diags))
        compiler = Layer2Compiler(engine=self._engine, service=False, record=True)
        script = compiler.render_script(lowered_wf)
        l1 = compiler.l1
        config = _render_config(any_container(workflow), self._engine, tuple(l1.config_rules))
        params = {
            inp.name: encode_nextflow(inp.default, inp.typ)
            for inp in workflow.inputs
            if inp.default is not None
        }
        names_txt = (
            json.dumps(
                {
                    "processes": l1.process_names,
                    "outputs": {oname: oname for oname, _ in workflow.outputs},
                    "containers": l1.process_containers,
                },
                indent=2,
            )
            + "\n"
        )
        files = {
            **l1.extra_files,
            NEXTFLOW_SCRIPT: script,
            NEXTFLOW_CONFIG: config,
            NEXTFLOW_PARAMS: dumps_nextflow_params(params),
            "nextflow_names.json": names_txt,
        }
        return Lowered(Artifact("nextflow", NEXTFLOW_SCRIPT, files), tuple(l1.notes))

    def compile_service(
        self,
        workflow: abt.Workflow,
        inputs: Mapping[str, abt.Val] | None = None,
        *,
        engine: str = "singularity",
    ) -> ServiceBundle | Refused:
        """Compile `workflow` into single-file Singularity compute-service form."""
        diags: list[diagnostics.Diagnostic] = []
        audit_workflow(workflow, False, diags, service=True)
        for oname, _ in workflow.outputs:
            if not is_valid_nf_output_name(oname):
                suggested = sanitize_ident(oname)
                diags.append(
                    nf_diag(
                        diagnostics.Code.E303,
                        f"Workflow output {oname!r} is not a valid Nextflow published output identifier",
                        f"Rename the workflow output to a valid Nextflow identifier such as {suggested!r}.",
                    )
                )
        if diags:
            return Refused(tuple(diags))
        lowered_wf = lower_tolerate_workflows(workflow)
        if lowered_wf is not workflow:
            audit_workflow(lowered_wf, False, diags, service=True)
            if diags:
                return Refused(tuple(diags))
        compiler = Layer2Compiler(engine=engine, service=True, record=False)
        script = compiler.render_script(lowered_wf)
        given = dict(inputs or {})
        params: dict[str, Any] = {}
        for inp in workflow.inputs:
            if inp.name in given:
                params[inp.name] = encode_nextflow(given[inp.name], inp.typ, service=True)
            elif inp.default is not None:
                params[inp.name] = encode_nextflow(inp.default, inp.typ, service=True)
        return ServiceBundle(script, params, find_service_output_folders(workflow))
