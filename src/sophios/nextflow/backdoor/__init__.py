"""The Nextflow back door: the table `NEXTFLOW` that `ir.backdoor.apply` asks, and `assemble`, which writes what it
lowered as a strict DSL2 pipeline, a `NextflowPipeline`: the files, and what the run reads of them.

It imports only `sophios.ir` and `sophios.lang`.
"""
import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Final, TypeVar

from ...ir.backdoor import AppliedView, Key
from ...lang.diagnostics import Diagnostic, Locator
from ...lang.nodes import Value
from ...lang.tools import ContainerImage
from . import groovy
from .names import distinct
from .outputs import OUTPUT_MARKER, published
from .pieces import Gpus, Image, Note, Piece, Resources
from .process import Engine, render
from .table import NEXTFLOW
from .workflow import Wiring

__all__ = ['CONFIG', 'MAIN', 'NEXTFLOW', 'OUTPUT_MARKER', 'PARAMS', 'Engine', 'NextflowPipeline', 'assemble']

#: The pipeline, its configuration, and its parameters.
MAIN: Final = 'main.nf'
CONFIG: Final = 'nextflow.config'
PARAMS: Final = 'params.json'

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
    notes: tuple[Diagnostic, ...]


def _piece(pieces: Mapping[Key, tuple[Piece, ...]], key: Key, kind: type[T]) -> T | None:
    return next((piece for piece in pieces.get(key, ()) if isinstance(piece, kind)), None)


def assemble(applied: AppliedView[Piece], engine: Engine) -> NextflowPipeline:
    """The pipeline `applied` is, its containers run by `engine`."""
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
    main = [*wiring.lines, *published(applied, outputs, wiring.source)]
    sections.append('\n'.join(['workflow {', '    main:', *main, '}']))
    params = wiring.params()
    notes = tuple(replace(piece.diagnostic, locator=Locator(step=key.step))
                  for key, pieces in applied.pieces.items() for piece in pieces if isinstance(piece, Note))
    files = {MAIN: '\n\n'.join(sections) + '\n', CONFIG: _config(engine, bool(images)),
             PARAMS: json.dumps(params, indent=2) + '\n'}
    return NextflowPipeline(files, {name: step for step, name in wiring.processes.items()},
                            {name: output for output, name in outputs.items()},
                            tuple(ContainerImage(pull=image) for image in images), frozenset(folders), params, notes)


def _config(engine: Engine, containers: bool) -> str:
    """The configuration: `engine` enabled when a process has a container."""
    enabled = 'true' if containers else 'false'
    if engine == 'singularity':
        return f"singularity.enabled = {enabled}\nsingularity.autoMounts = true\n"
    return f"docker.enabled = {enabled}\n"
