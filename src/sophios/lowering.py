"""Thin compile/lower helpers below ``api``, ``sites``, and ``compute``."""
import copy
from dataclasses import dataclass
from typing import Any, NamedTuple, Protocol

from . import compiler, targets
from .config import SHIPPED_RENAMINGS
from .frontdoor import SourceBundle
from .ir.artifacts import CompilationResult
from .ir.complete import coerce_job_value
from .ir.infer import InferencePolicy
from .ir.policy import RunPolicy
from .ir.declared import RunDeclaration
from .ir.resolved import ResolvedWorkflow, bind
from .ir.types import AuthoredName
from .lang.diagnostics import Diagnostic, Severity, SophiosError
from .lang.error_codes import SophiosErrorCode
from .lang.spans import SourceSpan
from .runtime.inputs import resolve_file_formats
from .settings import Inference
from .wic_types import Json, Tools


@dataclass(frozen=True, slots=True)
class WorkflowSourceInput:
    """Neutral workflow source data produced by a ``CompilableWorkflow``."""

    bundle: SourceBundle
    bound_inputs: tuple[tuple[str, Any, SourceSpan | None], ...]
    declared_outputs: tuple[str, ...]


class CompilableWorkflow(Protocol):
    """Protocol implemented by Python API ``Workflow`` so ``sites`` and ``compute`` never import ``api``."""

    @property
    def process_name(self) -> str:
        """Return the workflow's process name."""

    def _compile_source(self, tool_registry: Tools | None = None) -> WorkflowSourceInput:
        """Validate and return neutral bundle, bound input values, and declared output names."""


def compile_settings(
    inference: Inference,
    lang_version: str | None = None,
    policy: RunPolicy = RunPolicy(),
) -> compiler.CompileSettings:
    """Build ``CompileSettings`` from typed ``Inference`` and ``RunPolicy`` values."""
    if inference.renamings is None and inference.naming_conventions:
        renamings: tuple[tuple[str, str], ...] = SHIPPED_RENAMINGS
    else:
        renamings = tuple(inference.renamings or ())
    return compiler.CompileSettings(
        InferencePolicy(
            disabled=not inference.enabled,
            use_naming_conventions=inference.naming_conventions,
            renaming_conventions=renamings,
            insert_steps_automatically=inference.insert_steps,
            format_rules=tuple(inference.format_rules.items()),
            strict=inference.strict,
        ),
        policy,
        lang_version,
    )


def _bound_values(source: WorkflowSourceInput, view: ResolvedWorkflow) -> dict[str, Any]:
    """Coerce workflow-level bound input values against ``view``'s declared ports."""
    declarations = {port.name: port.declaration for port in view.inputs}
    return {
        name: coerce_job_value(AuthoredName(name), declarations[name], value, span=span)
        for name, value, span in source.bound_inputs
    }


def bind_workflow_view(source: WorkflowSourceInput, result: CompilationResult) -> ResolvedWorkflow:
    """Bind ``source``'s coerced input values and declared outputs onto ``result``'s resolved view."""
    base_view = compiler.resolved_view(result)
    values = _bound_values(source, base_view)
    outputs = list(source.declared_outputs) or None
    return bind(base_view, values=values, outputs=outputs)


def compile_workflow_view(  # pylint: disable=too-many-arguments
    workflow: CompilableWorkflow,
    *,
    tool_registry: Tools | None = None,
    lang_version: str | None = None,
    inference: Inference = Inference(),
    policy: RunPolicy = RunPolicy(),
) -> tuple[CompilationResult, ResolvedWorkflow]:
    """Compile ``workflow`` once and return both the result and its bound ``ResolvedWorkflow`` view."""
    source = workflow._compile_source(tool_registry)  # pylint: disable=protected-access
    settings = compile_settings(inference, lang_version, policy)
    result = compiler.compile_source(source.bundle, settings)
    return result, bind_workflow_view(source, result)


class ServiceDocument(NamedTuple):
    """Compiled CWL document and job inputs sent to a remote compute service."""

    cwl: Json
    job_inputs: Json
    #: The declaration steps compiling took out of the workflow.
    declarations: tuple[RunDeclaration, ...]


def service_document(
    workflow: CompilableWorkflow,
    *,
    tool_registry: Tools | None = None,
    inference: Inference = Inference(),
) -> ServiceDocument:
    """Compile ``workflow`` to an inlined CWL document and job inputs for a remote service."""
    result, view = compile_workflow_view(workflow, tool_registry=tool_registry, inference=inference)
    artifact = targets.inline_cwl_artifact(targets.TARGETS['cwl'].lower(view).model)
    return ServiceDocument(copy.deepcopy(artifact.cwl), resolve_file_formats(artifact.job_inputs), result.declarations)


class ServicePipeline(NamedTuple):
    """Compiled Nextflow service pipeline and parameters sent to a remote compute service."""

    nextflow_workflow: Any
    script: str
    params: Json
    #: The parameters that are output folders, which the service makes empty and the pipeline fills.
    output_folders: frozenset[str]
    #: The declaration steps compiling took out of the workflow.
    declarations: tuple[RunDeclaration, ...]


def service_pipeline(
    workflow: CompilableWorkflow,
    *,
    tool_registry: Tools | None = None,
    inference: Inference = Inference(),
) -> ServicePipeline:
    """Compile ``workflow`` to the single-file Nextflow pipeline a compute service runs."""
    result, view = compile_workflow_view(workflow, tool_registry=tool_registry, inference=inference)
    executable = targets.TARGETS['nextflow'].lower(view).model
    renamed = {
        name: published
        for published, name in targets.nextflow_names(view)['outputs'].items()
        if published != name
    }
    if renamed:
        diagnostics = []
        for name, published in renamed.items():
            if '~' not in name:
                message = (
                    f"workflow output {name!r} would be published as {published!r}, since Nextflow does not keep its "
                    f"name, and a service reports each output by its published name; rename it, as to {published!r}"
                )
            else:
                step, port = name.rsplit('~', 1)
                message = (
                    f"the workflow declares no output, so it returns the output {port!r} of its step {step!r} as "
                    f"{name!r}, a name Nextflow does not keep, and a service reports each output by its published "
                    f"name; declare each output to return, under a name Nextflow keeps, such as {published!r}"
                )
            diagnostics.append(Diagnostic(Severity.ERROR, SophiosErrorCode.NEXTFLOW_OUTPUT_RENAMED, message))
        raise SophiosError(diagnostics)
    script, params = targets.render_nextflow_service(executable)
    return ServicePipeline(executable, script, params, targets.service_output_folders(executable), result.declarations)
