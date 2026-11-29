"""What the Nextflow back door's table lowers each construct into, for `assemble` to put together."""
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TypeAlias

from ...lang.diagnostics import Diagnostic
from ...lang.nodes import Value


class Taken(StrEnum):
    """How an output's value is taken of the files a task emits for it, where the files alone are not it: the one
    file or none, the first, the first or none, the text of the one file, or of the one file or none."""

    ONE = 'one'
    FIRST = 'first'
    FIRST_OR_NONE = 'first or none'
    TEXT = 'text'
    TEXT_OR_NONE = 'text or none'


@dataclass(frozen=True, slots=True)
class Output:
    """A process output: the glob of its `path(...)`, a GString, and how many files it takes, its emit, and how its
    value is taken of its files."""

    name: str
    glob: str
    arity: str
    emit: str
    taken: Taken | None = None

    def tolerant(self) -> 'Output':
        """This output of a task that may exit with a code tolerated before it wrote its files: one file, or none."""
        if self.taken is None and self.arity == '1':
            return replace(self, arity='0..*', taken=Taken.ONE)
        return self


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
    #: The exit codes but 0 that count as success under partial failure, which the line then runs tolerating.
    tolerated: tuple[int, ...] = ()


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
    """A workflow input, or a step input's default: its value as the parameters file holds it, None for none, and
    how a process takes it."""

    value: Value
    carried: Carried


@dataclass(frozen=True, slots=True)
class Publish:
    """A workflow output: the list levels of its type, inside which `[]` is an empty list and not none."""

    depth: int
    #: Whether it publishes floats of the parameters file, which holds each as its text.
    floats: bool = False


#: Every piece the table lowers into.
Piece: TypeAlias = Command | Image | Resources | Gpus | Note | Param | Publish
