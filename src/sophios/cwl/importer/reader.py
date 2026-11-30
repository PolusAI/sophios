"""The CWL reader of the keys a document, a step, a step input or a port carries that no node of the language holds:
what each asks of the tools beneath it, and the keys sealed, with the refusal of each, by the table of CWL fields."""
from dataclasses import replace
from typing import Final

from ...lang.needs import Inherited
from ...lang.nodes import Boundary, Document, InputRecord, Step, Value
from ...lang.sealed import ForeignItem, ForeignKind, Sealed
from .fields import CWL, unread
from .ports import read_boundary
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

    def boundary(self, document: Document) -> Boundary:
        """The ports `document`'s `inputs:` and `outputs:` declare, read as CWL ports."""
        return read_boundary(document.passthrough, document.port_spans)

    def documented(self, own: Sealed | None, fed: Sealed) -> Sealed | None:
        """`own` with the `doc` and `label` of `fed` each added on a line of its own, where it does not end with them
        already; `own` as it is where either is not CWL."""
        sealed = own or Sealed(fed.dialect)
        if sealed.dialect != CWL or fed.dialect != CWL:
            return own
        additions = dict(fed.source)
        values = dict(sealed.source)
        for key in ('doc', 'label'):
            addition = _text(additions.get(key, ''))
            if not addition:
                continue
            existing = _text(values.get(key, ''))
            if existing == addition or (isinstance(existing, str) and existing.endswith(f'\n{addition}')):
                continue
            values[key] = f'{existing}\n{addition}' if existing else addition
        return replace(sealed, source=tuple(values.items()))


def _text(value: Value) -> Value:
    """A `doc` written as a list of lines, as one text."""
    return '\n'.join(map(str, value)) if isinstance(value, list) else value


#: The one reader of CWL.
READER: Final = CwlReader()
