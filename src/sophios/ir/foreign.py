"""The reader the middle end is handed for the keys a document carries that no node of the language holds."""
from typing import Protocol

from ..lang.needs import Inherited
from ..lang.nodes import Document, InputRecord, Step
from ..lang.types import PortDeclaration
from ..lang.unread import UnreadField


class ForeignReader(Protocol):
    """What a step, a workflow, a step input and a port ask of the tools beneath them, and the refusal of each key
    of theirs that nothing reads, as the language their keys are written in says."""

    def step(self, step: Step) -> tuple[tuple[Inherited, ...], tuple[UnreadField, ...]]:
        """What `step` asks of its tools, and the refusal of each of its keys that nothing reads."""

    def document(self, document: Document) -> tuple[tuple[Inherited, ...], tuple[UnreadField, ...]]:
        """What `document` asks of its tools, and the refusal of each of its keys that nothing reads."""

    def record(self, record: InputRecord) -> tuple[UnreadField, ...]:
        """The refusal of each field of a step input that nothing reads."""

    def port(self, declaration: PortDeclaration, *, output: bool) -> PortDeclaration:
        """`declaration` with the refusal of each field it writes that nothing reads."""
