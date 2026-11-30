"""The targets a workflow compiles to: one table, which every entry point reads.

A row is a target's whole contract: how it lowers a compilation, refusing what it cannot run with a `NotLowered`
whose diagnostics carry their codes; and how it writes what it lowered; its runners are those of
`sophios.runners`. The command line, `Workflow.compile`, `check`, `run`, `start` and `run_async`, and the run
path find a target here, by the name `--target` and `target=` give it, and nowhere else.

The names alone are `wic_types.TargetName`, which the command line's parser reads without importing a target.
Below the table are the compile helpers `api`, `sites` and `compute` share: a workflow compiled once, its bound view,
and the documents a compute service is sent. They hand the middle end the CWL importer's reader, which reads what a
document carries beyond the language.
"""
import copy
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Generic, NamedTuple, Protocol, TypeVar

from . import compiler
from .config import SHIPPED_RENAMINGS
from .cwl.backdoor import (
    CWL, assemble as cwl_assemble, io as cwl_io, notes as cwl_notes, post_compile as _cwl_post_compile,
)
from .cwl.backdoor.artifacts import CompilationArtifact
from .cwl.importer import READER
from .frontdoor import SourceBundle
from .ir.artifacts import CompilationResult
from .ir.complete import coerce_job_value
from .ir.declared import RunDeclaration
from .ir.infer import InferencePolicy
from .cwl.backdoor.inputs import name_output_targets, resolve_file_formats
from .ir.inputs import output_target_inputs
from .ir.locations import absolute_paths
from .ir.policy import RunPolicy
from .ir.resolve import Resolved, resolve as ir_resolve
from .ir.resolved import ResolvedWorkflow, bind
from .ir.types import AuthoredName
from .lang.aliases import Json
from .lang.diagnostics import Diagnostic, Severity, SophiosError
from .lang.error_codes import SophiosErrorCode
from .lang.nodes import Value
from .lang.spans import SourceSpan
from .lang.values import read_value, write_value
from .ir.backdoor import AppliedView, apply
from .ir.refusals import NotLowered
from .nextflow.backdoor import (
    CONFIG as NEXTFLOW_CONFIG,
    MAIN as NEXTFLOW_MAIN,
    NEXTFLOW,
    NF_ENGINE_CONFIG,
    OUTPUT_MARKER as NEXTFLOW_OUTPUT_MARKER,
    PARAMS as NEXTFLOW_PARAMS,
    NextflowPipeline,
    assemble,
    groovy_literal,
    local_paths,
    notes,
    service,
)
from .nextflow.backdoor.pieces import Piece
from .runners import RUNNERS, Runner, RunSettings, build, named
from .settings import Inference
from .wic_types import Tools

__all__ = [
    'NEXTFLOW_CONFIG',
    'NEXTFLOW_MAIN',
    'NEXTFLOW_OUTPUT_MARKER',
    'NEXTFLOW_PARAMS',
    'NF_ENGINE_CONFIG',
    'NextflowPipeline',
    'TARGETS',
    'CompilableWorkflow',
    'Lowered',
    'ServiceDocument',
    'ServicePipeline',
    'Target',
    'WorkflowSourceInput',
    'bind_workflow_view',
    'compile_settings',
    'compile_source',
    'compile_workflow_view',
    'for_run',
    'groovy_literal',
    'inline_cwl_artifact',
    'nextflow_pipeline',
    'resolve',
    'resolve_document',
    'resolved_view',
    'service_document',
    'service_pipeline',
    'target',
    'write_pipeline',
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
    """CWL: the resolved view, applied by the CWL back door's table, and the CWL it assembles of it."""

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
        """The artifact tree the back door's table lowers the view into, and the notes the table made."""
        applied = apply(view, CWL)
        if isinstance(applied, NotLowered):
            raise applied
        return Lowered(cwl_assemble(applied), cwl_notes(applied), view)

    def clear(self, basepath: Path) -> None:
        """Nothing: a write replaces every document it names."""

    def write(self, lowered: Lowered[CompilationArtifact], basepath: Path, *, run: RunSettings) -> None:
        """Each document under its own name, and the root's job."""
        cwl_io.write_artifacts_to_disk(lowered.model, basepath, run.inputs_file,
                                       output_targets=output_target_inputs(lowered.view))


class _Nextflow:
    """Nextflow DSL2: the resolved view, applied by the Nextflow back door's table, which a write assembles for the
    runner's container engine."""

    name = 'nextflow'
    write_option = None
    takes_plain_cwl = False

    def run_values(self, view: ResolvedWorkflow) -> dict[str, Value]:
        """Each local `location` a `path`, and no format."""
        values: dict[str, Value] = {name: local_paths(value) for name, value in view.values.items()}
        return values

    def lower(self, view: ResolvedWorkflow) -> Lowered[AppliedView[Piece]]:
        """The view as the back door's table applies it, and the notes the table made."""
        applied = apply(view, NEXTFLOW)
        if isinstance(applied, NotLowered):
            raise applied
        return Lowered(applied, notes(applied), view)

    def clear(self, basepath: Path) -> None:
        """The files a write makes."""
        for name in (NEXTFLOW_MAIN, NEXTFLOW_CONFIG, NEXTFLOW_PARAMS):
            (basepath / name).unlink(missing_ok=True)

    def write(self, lowered: Lowered[AppliedView[Piece]], basepath: Path, *, run: RunSettings) -> None:
        """The pipeline, for the runner's container engine, its configuration and its parameters; an inputs file is a
        CWL runner's, so it is not written."""
        write_pipeline(nextflow_pipeline(lowered, run.runner.container_engine), basepath)


def nextflow_pipeline(lowered: Lowered[AppliedView[Piece]], engine: str) -> NextflowPipeline:
    """The pipeline the Nextflow target lowered, its containers run by `engine`.

    Raises:
        ValueError: An engine other than Docker or Singularity.
    """
    match engine:
        case 'docker' | 'singularity':
            return assemble(lowered.model, engine)
    raise ValueError(f"the Nextflow pipeline runs its containers with {' or '.join(NF_ENGINE_CONFIG)}, not {engine!r}")


def write_pipeline(pipeline: NextflowPipeline, directory: Path) -> tuple[Path, ...]:
    """Each of `pipeline`'s files under `directory`, which is made when missing; the paths written."""
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for name, text in pipeline.files.items():
        path = directory / name
        path.write_text(text, encoding='utf-8')
        written.append(path)
    return tuple(written)


#: Every target, by name.
_NEXTFLOW: Final = _Nextflow()
TARGETS: Final[Mapping[str, Target[Any]]] = MappingProxyType({'cwl': _Cwl(), 'nextflow': _NEXTFLOW})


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


def compile_source(bundle: SourceBundle, settings: compiler.CompileSettings) -> CompilationResult:
    """Compile `bundle` (`compiler.compile_source`), what its documents carry beyond the language read as CWL."""
    return compiler.compile_source(bundle, settings, reader=READER)


def resolved_view(result: CompilationResult) -> ResolvedWorkflow:
    """The view of `result` a target lowers (`compiler.resolved_view`), its step inputs' other fields read as CWL."""
    return compiler.resolved_view(result, reader=READER)


def resolve_document(bundle: SourceBundle) -> Resolved:
    """`bundle`'s root document resolved against its registry, what it carries beyond the language read as CWL."""
    assert bundle.parsed.document is not None  # a bundle whose parse refused nothing
    return ir_resolve(bundle.parsed.document, bundle.registry, reader=READER, name=bundle.name)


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
    base_view = resolved_view(result)
    values = _bound_values(source, base_view)
    outputs = list(source.declared_outputs) or None
    return bind(base_view, values=values, outputs=outputs)


def compile_workflow_view(
    workflow: CompilableWorkflow,
    *,
    tool_registry: Tools | None = None,
    lang_version: str | None = None,
    inference: Inference = Inference(),
    policy: RunPolicy = RunPolicy(),
) -> tuple[CompilationResult, ResolvedWorkflow]:
    """Compile ``workflow`` once and return both the result and its bound ``ResolvedWorkflow`` view."""
    source = workflow._compile_source(tool_registry)
    settings = compile_settings(inference, lang_version, policy)
    result = compile_source(source.bundle, settings)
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
    parts = service(_NEXTFLOW.lower(view).model)
    diagnostics = []
    for published, name in parts.output_names.items():
        if published == name:
            continue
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
    if diagnostics:
        raise SophiosError(diagnostics)
    return ServicePipeline(parts.script, write_value(parts.params), parts.output_folders, result.declarations)
