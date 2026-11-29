"""What a pipeline is run with beside its `main.nf`: the configuration, `nextflow.config`, which enables the engine
that runs its containers, and the parameters, `params.json`, the value of each workflow input and of each default a
step input falls back on; and the values a run gives the workflow, as the pipeline reads them."""
from collections.abc import Mapping
from dataclasses import replace
from typing import Final

from ...lang.nodes import Value
from ...lang.values import FileKind, FileValue, Location
from . import groovy
from .workflow import Wiring

#: The pipeline, its configuration, and its parameters.
MAIN: Final = 'main.nf'
CONFIG: Final = 'nextflow.config'
PARAMS: Final = 'params.json'

#: The line of the configuration that enables each engine a pipeline runs its containers with, when a process has a
#: container.
NF_ENGINE_CONFIG: Final[Mapping[str, str]] = {
    'docker': 'docker.enabled = {enabled}',
    'singularity': 'singularity {{ enabled = {enabled}; autoMounts = true }}',
}


def config(engine: str, containers: bool) -> str:
    """The configuration: `engine` enabled when a process has a container. A block a run appends after it, as a
    site's, takes effect where it says the same, as Nextflow reads the last."""
    return NF_ENGINE_CONFIG[engine].format(enabled='true' if containers else 'false') + '\n'


def params(wiring: Wiring) -> dict[str, Value]:
    """The parameters file: each workflow input's and default's value that is not none, each File and Directory
    the path where it is."""
    return {name: _held(value, objects=False) for name, value in wiring.values().items()}


def service_params(wiring: Wiring) -> dict[str, Value]:
    """The parameters a compute service is sent: as `params`, but each File and Directory the object of its class
    and path, which the service stages and gives the pipeline as the path where it put it."""
    return {name: _held(value, objects=True) for name, value in wiring.values().items()}


def _held(value: Value, *, objects: bool) -> Value:
    """A value as the parameters hold it: each float its Python text, which a command reads and Nextflow's reading
    of a JSON number would change; each File and Directory where it is, as an object of its class where `objects`."""
    match value:
        case FileValue():
            if objects:
                return {'class': value.kind.value, 'path': groovy.place(value)}
            return groovy.place(value)
        case float():
            return repr(value)
        case list():
            return [_held(item, objects=objects) for item in value]
        case dict():
            return {key: _held(item, objects=objects) for key, item in value.items()}
    return value


def local_paths(value: Value) -> Value:
    """`value` with a File or Directory's plain local location as its path, and a File's `format` dropped: the
    Python API writes a file value by location, and for a local path with no URI scheme the two name the same file."""
    match value:
        case FileValue():
            return _local_file(value)
        case dict():
            return {key: local_paths(item) for key, item in value.items()}
        case list():
            return [local_paths(item) for item in value]
    return value


def _local_file(value: FileValue) -> FileValue:
    match value:
        case FileValue(kind=FileKind.FILE, has_format=True):
            return _local_file(replace(value, format=None, has_format=False))
        case FileValue(location=Location(text=text, uri=True), companions=(), written=()) if '://' not in text:
            return replace(value, location=Location(text, False))
    return replace(value, companions=tuple(_local_file(item) for item in value.companions),
                   written=tuple((key, local_paths(item)) for key, item in value.written))
