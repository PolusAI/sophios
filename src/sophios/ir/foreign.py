"""The reader the middle end is handed for the keys a document carries that no node of the language holds."""
from typing import Protocol

from ..lang.needs import Inherited
from ..lang.nodes import Boundary, Document, InputRecord, Step
from ..lang.sealed import Sealed


class ForeignReader(Protocol):
    """What a step, a workflow and a step input ask of the tools beneath them, and the refusal of each key of theirs
    that nothing reads, and the ports a workflow declares, as the language their keys are written in says."""

    def step(self, step: Step) -> tuple[tuple[Inherited, ...], Sealed]:
        """What `step` asks of its tools, and the refusal of each of its keys that nothing reads."""

    def document(self, document: Document) -> tuple[tuple[Inherited, ...], Sealed]:
        """What `document` asks of its tools, and the refusal of each of its keys that nothing reads."""

    def record(self, record: InputRecord) -> Sealed:
        """The refusal of each field of a step input that nothing reads."""

    def boundary(self, document: Document) -> Boundary:
        """The ports `document` declares, each with the refusal of each field it writes that nothing reads."""

    def documented(self, own: Sealed | None, fed: Sealed) -> Sealed | None:
        """A workflow input's sealed fields `own` with the documentation of `fed`, the port it feeds, added."""
