"""What the Nextflow back door's table lowers each construct into, for `assemble` to put together."""
from dataclasses import dataclass
from enum import StrEnum
from typing import TypeAlias

from ...ir.resolved import InputRef, OutputRef
from ...lang.diagnostics import Diagnostic
from ...lang.nodes import Value


@dataclass(frozen=True, slots=True)
class Output:
    """A process output: its declaration without its emit, its emit, and the closure that makes what a task emits
    into its value, `{ files -> ... }`, where the declaration alone does not."""

    name: str
    declaration: str
    emit: str
    transform: str | None = None


@dataclass(frozen=True, slots=True)
class Command:
    """A tool body as a process: its inputs, in the order a call gives them, with the declaration and the value
    of each that no edge feeds; its outputs; and its script: the Groovy that builds the command, then the task's
    lines that run before it and the line that runs it."""

    ports: tuple[str, ...]
    declarations: tuple[str, ...]
    defaults: tuple[str, ...]
    outputs: tuple[Output, ...]
    groovy: tuple[str, ...]
    setup: tuple[str, ...]
    line: str
    #: The inputs that are output folders: a Directory staged writable that an output's glob names.
    folders: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Image:
    """The container a process runs in."""

    name: str


@dataclass(frozen=True, slots=True)
class Resources:
    """What a process asks of the machine: cores, and memory in MiB."""

    cpus: int | None
    memory_mb: int | None


@dataclass(frozen=True, slots=True)
class Gpus:
    """The number of GPUs a process asks for."""

    count: int


@dataclass(frozen=True, slots=True)
class Note:
    """A note the lowering makes, for the run to print."""

    diagnostic: Diagnostic


class Carried(StrEnum):
    """How a workflow input's value reaches a process: a value, one path, or a list of paths."""

    VALUE = 'value'
    PATH = 'path'
    PATHS = 'paths'


@dataclass(frozen=True, slots=True)
class Param:
    """A workflow input: its value as the parameters file holds it, None for none, and how a process takes it."""

    value: Value
    carried: Carried


@dataclass(frozen=True, slots=True)
class Feed:
    """What a step input takes: a workflow input, a step's output, or a value (its default) when it has no source."""

    source: InputRef | OutputRef | None
    value: Value = None


@dataclass(frozen=True, slots=True)
class Publish:
    """A workflow output, what it publishes, and whether its value is a list, which may be empty: for any other
    value, the empty list stands for none."""

    source: InputRef | OutputRef
    listed: bool
    #: Whether it publishes floats of the parameters file, which holds each as its text.
    floats: bool = False


#: Every piece the table lowers into.
Piece: TypeAlias = Command | Image | Resources | Gpus | Note | Param | Feed | Publish
