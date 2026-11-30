"""Content written in a language no node of Sophios holds, sealed: what each item of it does when it runs.

The front door reads a foreign value into a node and names, for each field the node holds no value of, its kind; a
target that cannot run it refuses it by its kind, item by item. Only the back door of the sealed dialect reads its
source. Nothing here reads a foreign language.
"""
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .nodes import Value


class ForeignKind(StrEnum):
    """What a foreign item does when it runs, whatever language it is written in: a back door answers each kind."""

    INERT = 'inert'                #: nothing: documentation and metadata
    EXPRESSION = 'expression'      #: computes a value in the language it is written in
    TOOL_FEATURE = 'tool feature'  #: changes how a tool runs or what it makes
    PROCESS = 'process'            #: is a whole process body that is no command line


@dataclass(frozen=True, slots=True)
class ForeignItem:
    """The field `name` of a foreign `owner` (the class it is written in, for a label), what it does when it runs,
    and what refusing it says (`note`)."""

    kind: ForeignKind
    name: str
    owner: str
    note: str


@dataclass(frozen=True, slots=True)
class Sealed:
    """Foreign content of one node: its `dialect`, the `source` that dialect's back door writes back as it was read,
    and the `items` every other back door answers by kind."""

    dialect: str
    source: 'tuple[tuple[str, Value], ...]' = ()
    items: tuple[ForeignItem, ...] = ()
