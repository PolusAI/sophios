"""The CWL reader of the keys a document, a step, a step input or a port carries that no node of the language holds:
what each asks of the tools beneath it, and the refusal of each other key, by the table of CWL fields."""
from typing import Final

from ...lang.needs import Inherited
from ...lang.nodes import Document, InputRecord, Step
from ...lang.types import PortDeclaration
from ...lang.unread import ForeignKind, UnreadField
from .fields import refused_port, unread
from .tool import split


class CwlReader:
    """The foreign reader the middle end is handed: each document is read as CWL."""

    def step(self, step: Step) -> tuple[tuple[Inherited, ...], tuple[UnreadField, ...]]:
        """What `step` asks of its tools, and the refusal of each key nothing reads: a method with nothing to scatter,
        then those of its `passthrough`."""
        needs, refused = split(step.passthrough, 'WorkflowStep')
        alone: tuple[UnreadField, ...] = ()
        if 'scatterMethod' in dict(step.interpreted) and step.scatter is None:
            alone = (UnreadField('scatterMethod', 'WorkflowStep', 'scatterMethod without scatter is not executable',
                                 ForeignKind.TOOL_FEATURE),)
        return needs, (*alone, *refused)

    def document(self, document: Document) -> tuple[tuple[Inherited, ...], tuple[UnreadField, ...]]:
        """What `document` asks of its tools, and the refusal of each key it carries that nothing reads."""
        return split(document.carried, 'Workflow')

    def record(self, record: InputRecord) -> tuple[UnreadField, ...]:
        """The fields of a step input's `passthrough` a target reading none of them must refuse: a `valueFrom`
        written null says nothing, and a merge or a pick, of the standard or not, is a field of the node."""
        return unread('WorkflowStepInput', (
            key for key, value in record.passthrough
            if (value is not None or key != 'valueFrom') and key not in ('linkMerge', 'pickValue')))

    def port(self, declaration: PortDeclaration, *, output: bool) -> PortDeclaration:
        """`declaration` with the refusal of each field it passes through and of each array schema's own fields."""
        return refused_port(declaration, output=output)


#: The one reader of CWL.
READER: Final = CwlReader()
