"""The Nextflow back door: the table `NEXTFLOW` that `ir.backdoor.apply` asks, and `assemble`, which writes what it
lowered as a strict DSL2 pipeline, a `NextflowPipeline`: the files, and what the run reads of them.

It imports only `sophios.ir` and `sophios.lang`.
"""
import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Final, TypeVar

from ...ir.backdoor import AppliedView, Key
from ...ir.resolved import InputRef, OutputRef, ResolvedStep
from ...lang.diagnostics import Diagnostic, Locator
from ...lang.nodes import Value
from ...lang.tools import ContainerImage, ToolNode
from ...lang.values import FileValue
from . import groovy
from .names import PROCESS_RESERVED, distinct
from .pieces import Carried, Command, Feed, Gpus, Image, Note, Param, Piece, Publish, Resources
from .process import Engine, render
from .table import NEXTFLOW

__all__ = ['CONFIG', 'MAIN', 'NEXTFLOW', 'PARAMS', 'Engine', 'NextflowPipeline', 'assemble']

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


def _param_value(value: Value) -> Value:
    """A value as the parameters file holds it: each File or Directory where it is, and each float its Python text,
    which a command reads and Nextflow's reading of a JSON number would change."""
    match value:
        case FileValue():
            return groovy.place(value)
        case float():
            return repr(value)
        case list():
            return [_param_value(item) for item in value]
        case dict():
            return {key: _param_value(item) for key, item in value.items()}
    return value


def _param_channel(name: str, param: Param) -> str:
    if param.value is None:
        return 'channel.value([])'
    if param.carried is Carried.PATHS:
        return f'channel.value(params.{name}.collect {{ entry -> file(entry, glob: false, checkIfExists: true) }})'
    if param.carried is Carried.VALUE:
        return f'channel.value(params.{name})'
    return f'channel.value(file(params.{name}, glob: false, checkIfExists: true))'


@dataclass(frozen=True, slots=True)
class _Pipeline:
    """What `assemble` reads: the applied view's pieces, and the identifier of each process, parameter and output."""

    applied: AppliedView[Piece]
    processes: Mapping[str, str]
    params: Mapping[str, str]
    commands: Mapping[str, Command]

    def source(self, ref: InputRef | OutputRef) -> str:
        """The channel of a workflow input or a step's output."""
        if isinstance(ref, InputRef):
            param = _piece(self.applied.pieces, Key('workflow_input', None, ref.name), Param)
            assert param is not None  # every workflow input is lowered to its Param
            return _param_channel(self.params[ref.name], param)
        output = next(each for each in self.commands[ref.step].outputs if each.name == ref.port)
        channel = f'{self.processes[ref.step]}.out.{output.emit}'
        return channel if output.transform is None else f'{channel}.map {output.transform}'

    def feed(self, step: ResolvedStep, port: str, default: str) -> str:
        feed = _piece(self.applied.pieces, Key('edge', step.name, port), Feed)
        if feed is None:
            return f'channel.value({default})'
        if feed.source is not None:
            return self.source(feed.source)
        return f'channel.value({groovy.literal(feed.value) if feed.value is not None else "[]"})'


def _ordered(steps: list[ResolvedStep], pipeline: _Pipeline) -> list[ResolvedStep]:
    """`steps`, each after the steps it reads an output of, else in their order."""
    after = {step.name: {source.step for source in (_sources(pipeline, step)) if isinstance(source, OutputRef)}
             for step in steps}
    ordered: list[ResolvedStep] = []
    while len(ordered) < len(steps):
        done = {each.name for each in ordered}
        ordered.append(next(step for step in steps if step.name not in done and after[step.name] <= done))
    return ordered


def _sources(pipeline: _Pipeline, step: ResolvedStep) -> list[InputRef | OutputRef]:
    feeds = (_piece(pipeline.applied.pieces, Key('edge', step.name, port.name), Feed) for port in step.inputs)
    return [feed.source for feed in feeds if feed is not None and feed.source is not None]


def assemble(applied: AppliedView[Piece], engine: Engine) -> NextflowPipeline:
    """The pipeline `applied` is, its containers run by `engine`."""
    view = applied.view
    steps = [step for step in view.steps if isinstance(step.run, ToolNode)]
    commands: dict[str, Command] = {}
    for step in steps:
        lowered = _piece(applied.pieces, Key('command', step.name), Command)
        assert lowered is not None  # a tool step's body is a command line, or apply refused it
        commands[step.name] = lowered
    processes = distinct((step.name for step in steps), PROCESS_RESERVED)
    pipeline = _Pipeline(applied, processes, distinct(port.name for port in view.inputs), commands)
    outputs = distinct(port.name for port in view.outputs)
    sections = [groovy.HELPERS]
    images: list[str] = []
    calls: list[str] = []
    folders: set[str] = set()
    for step in _ordered(steps, pipeline):
        name = pipeline.processes[step.name]
        lowered = commands[step.name]
        image = _piece(applied.pieces, Key('container', step.name), Image)
        if image is not None and image.name not in images:
            images.append(image.name)
        sections.append(render(name, lowered, image, _piece(applied.pieces, Key('resources', step.name), Resources),
                               _piece(applied.pieces, Key('accelerator', step.name), Gpus), engine))
        channels = [pipeline.feed(step, port, default) for port, default in zip(lowered.ports, lowered.defaults)]
        calls.append(f'    {name}({", ".join(channels)})')
        for port in lowered.folders:
            feed = _piece(applied.pieces, Key('edge', step.name, port), Feed)
            if feed is not None and isinstance(feed.source, InputRef):
                folders.add(pipeline.params[feed.source.name])
    published: list[str] = []
    for output in view.outputs:
        publish = _piece(applied.pieces, Key('workflow_output', None, output.name), Publish)
        assert publish is not None  # every workflow output is lowered to what it publishes
        channel = pipeline.source(publish.source)
        if not publish.listed:
            channel += '.filter { value -> value != [] }'
        if publish.floats:
            channel += '.map { value -> sophiosNumber(value) }'
        published.append(f'    {outputs[output.name]} = {channel}.map {{ value -> sophiosObject(value) }}')
    workflow = ['workflow {', '    main:', *calls]
    if published:
        workflow.extend(['', '    publish:', *published])
    sections.append('\n'.join([*workflow, '}']))
    if published:
        blocks = (f'    {name} {{\n        path {groovy.string(name)}\n    }}' for name in outputs.values())
        sections.append('\n'.join(['output {', *blocks, '}']))
    params: dict[str, Value] = {}
    for given in view.inputs:
        param = _piece(applied.pieces, Key('workflow_input', None, given.name), Param)
        assert param is not None  # every workflow input is lowered to its Param
        if param.value is not None:
            params[pipeline.params[given.name]] = _param_value(param.value)
    notes = tuple(replace(piece.diagnostic, locator=Locator(step=key.step))
                  for key, pieces in applied.pieces.items() for piece in pieces if isinstance(piece, Note))
    files = {MAIN: '\n\n'.join(sections) + '\n', CONFIG: _config(engine, bool(images)),
             PARAMS: json.dumps(params, indent=2) + '\n'}
    return NextflowPipeline(files, {name: step for step, name in pipeline.processes.items()},
                            {name: output for output, name in outputs.items()},
                            tuple(ContainerImage(pull=image) for image in images), frozenset(folders), params, notes)


def _config(engine: Engine, containers: bool) -> str:
    """The configuration: published outputs copied, and `engine` enabled when a process has a container."""
    enabled = 'true' if containers else 'false'
    if engine == 'singularity':
        return f"workflow.output.mode = 'copy'\nsingularity.enabled = {enabled}\nsingularity.autoMounts = true\n"
    return f"workflow.output.mode = 'copy'\ndocker.enabled = {enabled}\n"
