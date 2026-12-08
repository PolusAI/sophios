"""Local run preparation between Stage-3 lowering and spawning the runner process."""
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
import tempfile
from typing import Any

from ..runners import RunSettings
from . import entrypoints, preflight
from ._bundle import (
    EmptyDirectory,
    PreparedLowered,
    directory_literal,
    read_inputs_yaml,
    runner_job_inputs,
    write_cwl_bundle,
)

type Yaml = dict[str, Any]
type NeedsReader = Callable[[Sequence[Path], Sequence[preflight.Job]], preflight.Needs]


@dataclass(frozen=True, slots=True)
class Settings:
    """Configuration for staging and pre-flighting a local run."""

    run: RunSettings
    root_dir: Path
    bound: Yaml
    inputs_file_named: str = "--inputs_file"
    check: bool = False
    pull: bool = True


@dataclass(frozen=True, slots=True)
class Prepared:
    """Written run artifacts and writable output directories to create before execution."""

    name: str
    documents: tuple[Path, ...]
    folders: tuple[str, ...] = ()


def write(
    lowered: PreparedLowered,
    basepath: Path,
    *,
    inputs_file: str,
    empty_directory: EmptyDirectory = directory_literal,
) -> Prepared:
    """Write CWL `lowered` bundle and job inputs file under `basepath`."""
    root_cwl = write_cwl_bundle(lowered, basepath, inputs_file=inputs_file, empty_directory=empty_directory)
    return Prepared(root_cwl.stem, (root_cwl,))


def inputs_job(inputs_file: str, named: str, output_targets: Collection[str] = ()) -> preflight.Job | None:
    """Load `inputs_file` as a `preflight.Job` anchored at its parent directory."""
    if not inputs_file:
        return None
    return preflight.Job(
        runner_job_inputs(read_inputs_yaml(inputs_file), output_targets),
        Path(inputs_file).parent.absolute(),
        named,
    )


def prepare(
    lowered: PreparedLowered,
    basepath: Path,
    settings: Settings,
    *,
    empty_directory: EmptyDirectory = directory_literal,
    needs: NeedsReader,
) -> Prepared:
    """Write `lowered`, run pre-flight checks, pull images, and rebuild `-noentrypoint` images if requested."""
    if not settings.check:
        return _prepare(lowered, basepath, settings, empty_directory=empty_directory, needs=needs)
    with tempfile.TemporaryDirectory(prefix="sophios-check-") as scratch:
        return _prepare(lowered, Path(scratch), settings, empty_directory=empty_directory, needs=needs)


def _prepare(
    lowered: PreparedLowered,
    basepath: Path,
    settings: Settings,
    *,
    empty_directory: EmptyDirectory,
    needs: NeedsReader,
) -> Prepared:
    inputs_file, root_dir = settings.run.inputs_file, settings.root_dir
    write_here = partial(write, basepath=basepath, inputs_file=inputs_file, empty_directory=empty_directory)
    written = write_here(lowered)
    extra = inputs_job(inputs_file, settings.inputs_file_named, lowered.output_targets)
    bound = runner_job_inputs(settings.bound, lowered.output_targets)
    jobs = (
        preflight.Job(
            {key: value for key, value in bound.items() if extra is None or key not in extra.values},
            root_dir,
            "the workflow",
        ),
        *((extra,) if extra else ()),
    )
    preflight.ready(
        written.documents,
        settings.run,
        jobs,
        containers=lambda: needs(written.documents, jobs).containers,
        pulling=settings.pull and not settings.check,
    )
    if settings.check or not settings.run.runner.remove_entrypoints:
        return written
    entrypoints.remove_entrypoints(settings.run.runner.container_engine, (lowered.artifact,))
    no_ep = replace(lowered, artifact=entrypoints.dockerPull_append_noentrypoint_artifact(lowered.artifact))
    return write_here(no_ep)
