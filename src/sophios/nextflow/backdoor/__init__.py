"""The Nextflow back door: the table `NEXTFLOW` that `ir.backdoor.apply` asks; `assemble`, which writes what it
lowered as a strict DSL2 pipeline, a `NextflowPipeline`: the files, and what the run reads of them; and `service`,
which writes it as the one file a compute service runs.

It imports only `sophios.ir` and `sophios.lang`.
"""
import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TypeVar

from ...ir.backdoor import AppliedView, Key
from ...lang.diagnostics import Diagnostic, Locator
from ...lang.nodes import Value
from ...lang.tools import ContainerImage
from . import groovy
from .groovy import string as groovy_literal
from .names import distinct
from .outputs import OUTPUT_MARKER, copied, declared, recorded
from .pieces import Gpus, Image, Note, Piece, Resources
from .process import Engine, render
from .settings import CONFIG, MAIN, NF_ENGINE_CONFIG, PARAMS, config, local_paths, params, service_params
from .table import NEXTFLOW
from .workflow import Wiring

__all__ = ['CONFIG', 'MAIN', 'NEXTFLOW', 'NF_ENGINE_CONFIG', 'OUTPUT_MARKER', 'PARAMS', 'Engine', 'NextflowPipeline',
           'ServiceParts', 'assemble', 'groovy_literal', 'local_paths', 'notes', 'service']

T = TypeVar('T')


@dataclass(frozen=True, slots=True)
class NextflowPipeline:
    """A workflow as a Nextflow pipeline: its files by name, and what a run reads of it."""

    files: Mapping[str, str]
    #: Each process's Sophios step, by process name.
    process_to_step: Mapping[str, str]
    #: Each published output's Sophios name, by its Nextflow name.
    output_names: Mapping[str, str]
    containers: tuple[ContainerImage, ...]
    #: The parameters that are output folders, which a run makes empty and the pipeline fills.
    output_folders: frozenset[str]
    params: Mapping[str, Value]


@dataclass(frozen=True, slots=True)
class ServiceParts:
    """A workflow as the one file a compute service runs, its containers under Singularity, with no configuration of
    its own: the script, its parameters, each File and Directory an object of its class and path, the parameters
    that are output folders, and each output's Sophios name by the name it is published under."""

    script: str
    params: Mapping[str, Value]
    output_folders: frozenset[str]
    output_names: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class _Written:
    """What both forms of a pipeline hold: its wiring, its helpers and processes, the images its processes run,
    the parameters that are output folders, and each output's identifier by its Sophios name."""

    wiring: Wiring
    sections: tuple[str, ...]
    images: tuple[str, ...]
    folders: frozenset[str]
    outputs: Mapping[str, str]


def _piece(pieces: Mapping[Key, tuple[Piece, ...]], key: Key, kind: type[T]) -> T | None:
    return next((piece for piece in pieces.get(key, ()) if isinstance(piece, kind)), None)


def _written(applied: AppliedView[Piece], engine: Engine) -> _Written:
    """The helpers and processes of `applied`, its containers run by `engine`, and the entry workflow's lines up to
    its outputs."""
    wiring = Wiring.of(applied)
    sections = [groovy.HELPERS]
    images: list[str] = []
    folders: set[str] = set()
    for number, tool in enumerate(wiring.ordered()):
        step = tool.step.name
        image = _piece(applied.pieces, Key('container', step), Image)
        if image is not None and image.name not in images:
            images.append(image.name)
        sections.append(render(wiring.processes[step], wiring.commands[step], image,
                               _piece(applied.pieces, Key('resources', step), Resources),
                               _piece(applied.pieces, Key('accelerator', step), Gpus), engine))
        wiring.step(number, tool)
        folders |= wiring.folders(tool)
    outputs = distinct(port.name for port in applied.view.outputs)
    return _Written(wiring, tuple(sections), tuple(images), frozenset(folders), outputs)


def _entry(lines: list[str]) -> str:
    return '\n'.join(['workflow {', '    main:', *lines, '}'])


def notes(applied: AppliedView[Piece]) -> tuple[Diagnostic, ...]:
    """The notes the table made of `applied`, each at its step."""
    return tuple(replace(piece.diagnostic, locator=Locator(step=key.step))
                 for key, pieces in applied.pieces.items() for piece in pieces if isinstance(piece, Note))


def assemble(applied: AppliedView[Piece], engine: Engine) -> NextflowPipeline:
    """The pipeline `applied` is, its containers run by `engine`, each output recorded on standard output."""
    written = _written(applied, engine)
    lines = [*written.wiring.lines, *copied(applied, written.outputs, written.wiring, True), *recorded(written.outputs)]
    main = '\n\n'.join([*written.sections, _entry(lines)]) + '\n'
    values = params(written.wiring)
    files = {MAIN: main, CONFIG: config(engine, bool(written.images)), PARAMS: json.dumps(values, indent=2) + '\n'}
    return NextflowPipeline(files, {name: step for step, name in written.wiring.processes.items()},
                            {name: output for output, name in written.outputs.items()},
                            tuple(ContainerImage(pull=image) for image in written.images), written.folders, values)


def service(applied: AppliedView[Piece]) -> ServiceParts:
    """The single-file pipeline `applied` is for a compute service: its containers run by Singularity, each output
    copied into the outputs folder and published, its paths those of the copies, by its `output {}` block."""
    written = _written(applied, 'singularity')
    publish, block = declared(written.outputs)
    lines = [*written.wiring.lines, *copied(applied, written.outputs, written.wiring, False), *publish]
    sections = [*written.sections, _entry(lines)]
    if block is not None:
        sections.append(block)
    return ServiceParts('\n\n'.join(sections) + '\n', service_params(written.wiring), written.folders,
                        {name: output for output, name in written.outputs.items()})
