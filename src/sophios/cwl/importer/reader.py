"""The CWL reader of the keys a document, a step, a step input or a port carries that no node of the language holds:
what each asks of the tools beneath it, and the keys sealed, with the refusal of each, by the table of CWL fields."""
from typing import Final

from ...lang.needs import Inherited
from ...lang.nodes import Document, InputRecord, Step
from ...lang.sealed import ForeignItem, ForeignKind, Sealed
from ...lang.types import PortDeclaration
from .fields import CWL, refused_port, unread
from .tool import split


class CwlReader:
    """The foreign reader the middle end is handed: each document is read as CWL."""

    def step(self, step: Step) -> tuple[tuple[Inherited, ...], Sealed]:
        """What `step` asks of its tools, and its keys nothing reads sealed: a method with nothing to scatter and a
        `when` the subset does not read, then those of its `passthrough`; the method's refusal first."""
        needs, refused = split(step.passthrough, 'WorkflowStep')
        alone: tuple[ForeignItem, ...] = ()
        if 'scatterMethod' in dict(step.interpreted) and step.scatter is None:
            alone = (ForeignItem(ForeignKind.TOOL_FEATURE, 'scatterMethod', 'WorkflowStep',
                                 'scatterMethod without scatter is not executable'),)
        return needs, Sealed(CWL, (*step.held, *step.passthrough), (*alone, *refused.items))

    def document(self, document: Document) -> tuple[tuple[Inherited, ...], Sealed]:
        """What `document` asks of its tools, and the keys it carries that nothing reads, sealed."""
        needs, refused = split(document.carried, 'Workflow')
        return needs, Sealed(CWL, document.carried, refused.items)

    def record(self, record: InputRecord) -> Sealed:
        """The fields of a step input's `passthrough` sealed, with the refusal of each a target reading none of them
        must refuse: a `valueFrom` written null says nothing, and a merge or a pick, of the standard or not, is a
        field of the node."""
        return Sealed(CWL, record.passthrough, unread('WorkflowStepInput', (
            key for key, value in record.passthrough
            if (value is not None or key != 'valueFrom') and key not in ('linkMerge', 'pickValue'))))

    def port(self, declaration: PortDeclaration, *, output: bool) -> PortDeclaration:
        """`declaration` with the refusal of each field it passes through and of each array schema's own fields."""
        return refused_port(declaration, output=output)


#: The one reader of CWL.
READER: Final = CwlReader()
