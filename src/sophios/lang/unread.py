"""A field a CWL value writes that no node holds a value of, with what it does when it runs.

The front door reads a CWL value into a node and names, for each field the node holds no value of, its kind; a
target that cannot run it refuses it by its kind, item by item, and reads no CWL. Nothing here reads CWL.
"""
from dataclasses import dataclass
from enum import StrEnum


class ForeignKind(StrEnum):
    """What a foreign item does when it runs, whatever language it is written in: a back door answers each kind."""

    INERT = 'inert'                #: nothing: documentation and metadata
    EXPRESSION = 'expression'      #: computes a value in the language it is written in
    TOOL_FEATURE = 'tool feature'  #: changes how a tool runs or what it makes
    PROCESS = 'process'            #: is a whole process body that is no command line


@dataclass(frozen=True, slots=True)
class UnreadField:
    """The field `name` of a CWL `owner` (the class it is written in, for a label), which no node holds a value of,
    what refusing it says (the `note` of the finding, which is at the field), and its `kind`."""

    name: str
    owner: str
    note: str
    kind: ForeignKind
