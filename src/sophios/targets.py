"""The targets a workflow compiles to: one table, which every entry point reads.

A row is a target's whole contract: how it lowers a compilation, refusing what it cannot run with a `NotLowered`
whose diagnostics carry their codes; and how it writes what it lowered; its runners are those of
`sophios.runners`. The command line, `Workflow.compile`, `check`, `run`, `start` and `run_async`, and the run
path find a target here, by the name `--target` and `target=` give it, and nowhere else.

The names alone are `wic_types.TargetName`, which the command line's parser reads without importing a target.
Below the table are the compile helpers `api`, `sites` and `compute` share: a workflow compiled once, its bound view,
and the documents a compute service is sent.
"""
import copy
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Generic, NamedTuple, Protocol, TypeVar

from . import compiler
from .config import SHIPPED_RENAMINGS
from .cwl import emit, io as cwl_io, post_compile as _cwl_post_compile
from .cwl.artifacts import CompilationArtifact
from .frontdoor import SourceBundle
from .ir.artifacts import CompilationResult
from .ir.complete import coerce_job_value
from .ir.declared import RunDeclaration
from .ir.infer import InferencePolicy
from .cwl.inputs import name_output_targets, resolve_file_formats
from .ir.inputs import output_target_inputs
from .ir.locations import absolute_paths
from .ir.policy import RunPolicy
from .ir.resolved import ResolvedWorkflow, bind
from .ir.types import AuthoredName
from .lang.aliases import Json
from .lang.diagnostics import Diagnostic, Severity, SophiosError
from .lang.error_codes import SophiosErrorCode
from .lang.nodes import Value
from .lang.spans import SourceSpan
from .lang.values import read_value, write_value
from .nextflow import render as io_nf
from .nextflow.expr import groovy_literal
from .nextflow.lower import NEXTFLOW as _NEXTFLOW_LOWERING, nextflow_names
from .nextflow.model import ExecutableNextflowWorkflow, NfLiteral, NfWorkflowInputConnection
from .nextflow.tool import local_paths
from .runners import RUNNERS, Runner, RunSettings, build, named
from .settings import Inference
from .wic_types import Tools

#: Nextflow configuration filename and supported container engine blocks, routed through targets.
NEXTFLOW_CONFIG: Final = io_nf.NEXTFLOW_CONFIG
NF_ENGINE_CONFIG: Final = io_nf.NF_ENGINE_CONFIG

__all__ = [
    'NEXTFLOW_CONFIG',
    'NF_ENGINE_CONFIG',
    'TARGETS',
    'CompilableWorkflow',
    'Lowered',
    'ServiceDocument',
    'ServicePipeline',
    'Target',
    'WorkflowSourceInput',
    'bind_workflow_view',
    'compile_settings',
    'compile_workflow_view',
    'for_run',
    'groovy_literal',
    'inline_cwl_artifact',
    'nextflow_names',
    'render_nextflow_service',
    'resolve',
    'service_document',
    'service_pipeline',
    'target',
]

ModelT = TypeVar('ModelT')


@dataclass(frozen=True, slots=True)
class Lowered(Generic[ModelT]):
    """What a target made of one compilation: its model, the notes it made, and the resolved view it read, with this
    run's values and the outputs it keeps."""

    model: ModelT
    notes: tuple[Diagnostic, ...]
    view: ResolvedWorkflow


class Target(Protocol[ModelT]):
    """What a target is."""

    @property
    def name(self) -> str:
        """As `--target` and `target=` name it."""

    @property
    def takes_plain_cwl(self) -> bool:
        """Whether `--allow_raw_cwl` hands it a plain CWL workflow as it is, without compiling it."""

    @property
    def write_option(self) -> str | None:
        """The command-line flag that asks it to write without running, `--<option>`; None when it writes whenever
        it does not run."""

    def run_values(self, view: ResolvedWorkflow) -> dict[str, Value]:
        """`view`'s root values as the target's runner reads them, before a relative path in them is made absolute:
        the rewrite that must come first, because it reads the path as written."""

    def lower(self, view: ResolvedWorkflow) -> Lowered[ModelT]:
        """The model `view` lowers to, and the notes the target makes.

        Raises:
            NotLowered: The target cannot run the workflow: every refusal, each an error diagnostic with its code.
        """

    def clear(self, basepath: Path) -> None:
        """Remove what an earlier write of this target left under `basepath`, so a refused workflow leaves none."""

    def write(self, lowered: Lowered[ModelT], basepath: Path, *, run: RunSettings) -> None:
        """Write the model under `basepath` for `run`'s runner; `run.inputs_file` holds values that win over the
        workflow's."""


class _Cwl:
    """CWL: it refuses nothing, and its model is the CWL it emits from the view."""

    name = 'cwl'
    write_option = 'generate_cwl_workflow'
    takes_plain_cwl = True

    def run_values(self, view: ResolvedWorkflow) -> dict[str, Value]:
        """Each output-target Directory a name for the run to create: a runner given an absolute path for a
        Directory would never create it."""
        values: dict[str, Value] = read_value(
            name_output_targets(write_value(view.values), output_target_inputs(view)))
        return values

    def lower(self, view: ResolvedWorkflow) -> Lowered[CompilationArtifact]:
        """The artifact tree emitted from the view, and `wic056` at each `when` that cannot give `true` or `false`."""
        return Lowered(emit.artifact_tree(view), compiler.cwl_notes(view), view)

    def clear(self, basepath: Path) -> None:
        """Nothing: a write replaces every document it names."""

    def write(self, lowered: Lowered[CompilationArtifact], basepath: Path, *, run: RunSettings) -> None:
        """Each document under its own name, and the root's job."""
        cwl_io.write_artifacts_to_disk(lowered.model, basepath, run.inputs_file,
                                       output_targets=output_target_inputs(lowered.view))


class _Nextflow:
    """Nextflow DSL2: the resolved view, lowered to the executable model (design_docs/sophios_nextflow_backend.md)."""

    name = 'nextflow'
    write_option = None
    takes_plain_cwl = False

    def run_values(self, view: ResolvedWorkflow) -> dict[str, Value]:
        """Each local `location` a `path`, and no format: the model refuses a URI, which an absolute `location` is."""
        values: dict[str, Value] = local_paths(view.values)
        return values

    def lower(self, view: ResolvedWorkflow) -> Lowered[ExecutableNextflowWorkflow]:
        """The model the view lowers to, and the notes the lowering made."""
        model, notes = _NEXTFLOW_LOWERING.lower(view)
        return Lowered(model, notes, view)

    def clear(self, basepath: Path) -> None:
        """The four files a write makes."""
        io_nf.remove_nextflow_artifacts(basepath)

    def write(self, lowered: Lowered[ExecutableNextflowWorkflow], basepath: Path, *, run: RunSettings) -> None:
        """The pipeline, for the runner's container engine, its configuration, its parameters and its model; an
        inputs file is a CWL runner's, so it is not written."""
        io_nf.write_nextflow_artifacts(lowered.model, basepath, run.runner.container_engine)


#: Every target, by name.
TARGETS: Final[Mapping[str, Target[Any]]] = MappingProxyType({'cwl': _Cwl(), 'nextflow': _Nextflow()})


def for_run(row: Target[Any], view: ResolvedWorkflow, root_dir: Path) -> ResolvedWorkflow:
    """`view` for a run of `row`, here or on a site: its values as the runner reads them, each relative path read
    against `root_dir` and written absolute, because a runner does not run where the workflow's paths are read."""
    return bind(view, values=absolute_paths(row.run_values(view), root_dir))


def target(name: str) -> Target[Any]:
    """The target called `name`: the one place an unknown target is reported.

    Raises:
        ValueError: No target has that name.
    """
    try:
        return TARGETS[name]
    except KeyError:
        raise ValueError(f"unknown target {name!r}; the targets are {', '.join(TARGETS)}") from None


def resolve(name: str, runner: Runner | None) -> Runner:
    """`runner`, or when None the default runner of the target `name`: the one place a runner is chosen for a target.

    Raises:
        ValueError: No target has that name, or `runner` does not run it.
    """
    row = target(name)
    if runner is None:
        return build(row.name, None, ())
    if not isinstance(runner, RUNNERS):
        raise ValueError(f"runner= takes a value such as Cwltool(...), Toil(...) or Nextflow(...), not {runner!r}")
    named(row.name, runner.name)
    return runner


def inline_cwl_artifact(artifact: CompilationArtifact) -> CompilationArtifact:
    """Inline all step ``run:`` references inside a compiled CWL artifact tree."""
    return _cwl_post_compile.inline_artifact_runs(artifact)


def render_nextflow_service(executable: ExecutableNextflowWorkflow) -> tuple[str, Json]:
    """Render a Nextflow model in single-file Singularity service form with its parameter map."""
    return io_nf.render_nextflow(executable, engine='singularity', record=False), io_nf.nextflow_params(executable)


def service_output_folders(executable: ExecutableNextflowWorkflow) -> frozenset[str]:
    """The pipeline's parameters that are output folders: each a Directory input its process stages writable and a
    Directory output's glob names, as the service finds one in a CWL workflow."""
    made = {(process.name, port.name) for process in executable.processes for port in process.inputs
            if port.entry and port.entry.copy and port.name in {
                segment.name for output in process.outputs if output.glob and output.path_kind == 'directory'
                for segment in output.glob.segments if not isinstance(segment, NfLiteral)}}
    return frozenset(edge.from_port for edge in executable.connections
                     if isinstance(edge, NfWorkflowInputConnection) and (edge.to_process, edge.to_port) in made)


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
    artifact = inline_cwl_artifact(TARGETS['cwl'].lower(view).model)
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
    executable = TARGETS['nextflow'].lower(view).model
    renamed = {
        name: published
        for published, name in nextflow_names(view)['outputs'].items()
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
    script, params = render_nextflow_service(executable)
    return ServicePipeline(executable, script, params, service_output_folders(executable), result.declarations)
