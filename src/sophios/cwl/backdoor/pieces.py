"""What the CWL back door's table lowers each construct into, for `assemble` to put together."""
from dataclasses import dataclass
from typing import TypeAlias

from ...lang.diagnostics import Diagnostic
from ...lang.nodes import Value
from .artifacts import Cwl


@dataclass(frozen=True, slots=True)
class PortPiece:
    """A workflow input or output as its document's `inputs:` or `outputs:` writes it."""

    written: Value


@dataclass(frozen=True, slots=True)
class BindingPiece:
    """One `in:` entry of a step."""

    written: str | dict[str, Value]


@dataclass(frozen=True, slots=True)
class BoundaryPiece:
    """One `in:` entry whose one source and input are numbers of two widths, which cwltool does not connect: the
    source as written, read as the CWL number `taken` (checked to fit where it is the 32-bit `int`)."""

    source: str
    taken: str


@dataclass(frozen=True, slots=True)
class ScatterPiece:
    """A step's `scatter:` inputs, and the `scatterMethod` the scatter holds, if it holds one."""

    inputs: tuple[str, ...]
    method: Value


@dataclass(frozen=True, slots=True)
class WhenPiece:
    """A step's `when` as its author wrote it, before the run policy adds its checks."""

    authored: Value


@dataclass(frozen=True, slots=True)
class ProcessPiece:
    """The CWL process a tool step runs."""

    process: Cwl


@dataclass(frozen=True, slots=True)
class TolerantPiece:
    """A tool step whose process runs under a policy that tolerates partial failure."""


@dataclass(frozen=True, slots=True)
class CallPiece:
    """The inputs and outputs of the workflow a step calls, each as that workflow's document writes it."""

    inputs: tuple[tuple[str, Value], ...]
    outputs: tuple[tuple[str, Value], ...]


@dataclass(frozen=True, slots=True)
class Note:
    """A note the table makes of a node, which changes nothing it writes."""

    diagnostic: Diagnostic


Piece: TypeAlias = (PortPiece | BindingPiece | BoundaryPiece | ScatterPiece | WhenPiece | ProcessPiece | TolerantPiece
                    | CallPiece | Note)
