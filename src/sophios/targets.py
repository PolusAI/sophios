"""The targets a workflow compiles to: one table, which every entry point reads.

A row is a target's whole contract: how it lowers a compilation, refusing what it cannot run with a `NotLowered`
whose diagnostics carry their codes; and how it writes what it lowered; its runners are those of
`sophios.runtime.runners`. The command line, `Workflow.compile`, `check`, `run`, `start` and `run_async`, and the run
path find a target here, by the name `--target` and `target=` give it, and nowhere else.

The names alone are `wic_types.TargetName`, which the command line's parser reads without importing a target.
"""
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Protocol, TypeVar

from .compiler import cwl_notes
from .cwl import emit, io as cwl_io, post_compile as _cwl_post_compile
from .cwl.artifacts import CompilationArtifact
from .ir.locations import absolute_paths
from .ir.resolved import ResolvedWorkflow, bind
from .lang.nodes import Value
from .lang.values import read_value, write_value
from .nextflow import render as io_nf
from .nextflow.expr import groovy_literal
from .nextflow.lower import NEXTFLOW as _NEXTFLOW_LOWERING, nextflow_names
from .nextflow.model import ExecutableNextflowWorkflow, NfLiteral, NfWorkflowInputConnection
from .nextflow.tool import local_paths
from .runtime import realtime
from .runtime.backends import Backend, CwltoolBackend, NextflowBackend, ToilBackend
from .runtime.inputs import name_output_targets, output_target_inputs
from .runtime.runners import RUNNERS, Cwltool, Nextflow, Runner, RunSettings, Toil, build, named
from .runtime.setup import Lowered
from .wic_types import Json

#: Nextflow configuration filename and supported container engine blocks, routed through targets.
NEXTFLOW_CONFIG: Final = io_nf.NEXTFLOW_CONFIG
NF_ENGINE_CONFIG: Final = io_nf.NF_ENGINE_CONFIG

__all__ = [
    'NEXTFLOW_CONFIG',
    'NF_ENGINE_CONFIG',
    'TARGETS',
    'Target',
    'backend',
    'for_run',
    'groovy_literal',
    'inline_cwl_artifact',
    'nextflow_names',
    'render_nextflow_service',
    'resolve',
    'target',
]

ModelT = TypeVar('ModelT')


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

    def write(self, lowered: Lowered[ModelT], analyses: tuple[realtime.Analysis, ...], basepath: Path, *,
              run: RunSettings, root_dir: Path) -> None:
        """Write the model under `basepath` for `run`'s runner, with the real-time analyses it runs; `run.inputs_file`
        holds values that win over the workflow's, and a relative path is read against `root_dir`."""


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
        return Lowered(emit.artifact_tree(view), cwl_notes(view), view)

    def clear(self, basepath: Path) -> None:
        """Nothing: a write replaces every document it names."""

    def write(self, lowered: Lowered[CompilationArtifact], analyses: tuple[realtime.Analysis, ...], basepath: Path,
              *, run: RunSettings, root_dir: Path) -> None:
        """Each document under its own name, the root's job, and each analysis beside them."""
        cwl_io.write_artifacts_to_disk(lowered.model, basepath, run.inputs_file,
                                       output_targets=output_target_inputs(lowered.view))
        realtime.write(analyses, basepath, lowered.model.name, root_dir)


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

    def write(self, lowered: Lowered[ExecutableNextflowWorkflow], analyses: tuple[realtime.Analysis, ...],
              basepath: Path, *, run: RunSettings, root_dir: Path) -> None:
        """The pipeline, for the runner's container engine, its configuration, its parameters and its model."""
        # A real-time analysis watches cwltool's job directories, which a Nextflow run has none of, and an inputs
        # file is a CWL runner's: neither is written, and no relative path of theirs is read.
        del analyses, root_dir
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


#: The backend of each runner, by its name.
_BACKENDS: Final[Mapping[str, Backend]] = MappingProxyType({
    Cwltool.name: CwltoolBackend(), Toil.name: ToilBackend(), Nextflow.name: NextflowBackend()})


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


def backend(runner: Runner) -> Backend:
    """The backend that runs a workflow with `runner`."""
    return _BACKENDS[runner.name]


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
