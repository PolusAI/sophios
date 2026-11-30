"""Reading one written CWL port declaration: its type, its CWL spelling and the fields a workflow boundary may state of
it; and the ports a workflow's `inputs:` and `outputs:` declare, which the middle end is handed."""
from copy import deepcopy
from typing import Final

from ...lang.nodes import Boundary, BoundaryPort, Value
from ...lang.sealed import Sealed
from ...lang.spans import SourceSpan
from ...lang.subset import EXPRESSION
from ...lang.types import PortDeclaration
from ...lang.values import read_value
from .fields import CWL, sealed, unread
from ..types import Array, CwlType, Place, Union, read_type, read_typed


#: What a workflow boundary port may state, by direction: the fields the CWL
#: v1.2 schema gives `WorkflowOutputParameter` and `WorkflowInputParameter`.
#: An allowlist, not a denylist, because a tool's port record is a superset of a
#: workflow's (`inputBinding` is a `CommandLineBinding` on a tool and an
#: `InputBinding` on a workflow input, so a promoted `position` fails
#: validation; `outputBinding` has no workflow counterpart). Only an input may
#: ask for `loadContents` and `loadListing`.
_OUTPUT_BOUNDARY_FIELDS: Final = frozenset({'type', 'format', 'label', 'doc', 'secondaryFiles', 'streamable'})
_INPUT_BOUNDARY_FIELDS: Final = _OUTPUT_BOUNDARY_FIELDS | {'loadContents', 'loadListing'}


def _evaluated(entry: Value) -> bool:
    """Whether a `secondaryFiles` entry holds an expression, as its pattern or as its `required`."""
    texts = entry.values() if isinstance(entry, dict) else (entry,)
    return any(isinstance(text, str) and EXPRESSION.search(text) for text in texts)


def _statable_secondary_files(value: Value) -> Value:
    """The `secondaryFiles` entries a workflow boundary can state.

    An expression is evaluated by the tool that wrote it, against that tool's
    `inputs` and `expressionLib`. The boundary has neither, so it would
    evaluate the expression differently or fail on it at run time; the tool
    still declares the entry and keeps evaluating it.

    A bare pattern or a single mapping is stated as a one-element list: it is
    the same declaration, and cwltool's checker reads every entry as a mapping
    at workflow level, so it fails on the bare form.
    """
    if isinstance(value, list):
        entries = value
    elif value is None:
        entries = []
    else:
        entries = [value]
    return [entry for entry in entries if not _evaluated(entry)]


def named_entries(raw: object) -> tuple[tuple[str, Value], ...]:
    """CWL's map form (`{name: decl}`) or its `id`-keyed list form."""
    match raw:
        case dict():
            return tuple(raw.items())
        case list():
            return tuple((str(item['id']).rsplit('#', 1)[-1], {k: v for k, v in item.items() if k != 'id'})
                         for item in raw)
        case _:
            return ()


def _spelling(written: Value, *, output: bool) -> Sealed | None:
    """A port's type as CWL wrote it, and the refusal of what each array of it (or of its members) writes beside
    `type` and `items`; None where it wrote no type."""
    if written is None:
        return None
    tree, found = read_typed(written)
    owner = 'OutputArraySchema' if output else 'InputArraySchema'
    places: list[tuple[Place, CwlType]] = [((), tree)]
    if isinstance(tree, Union):
        places = [((index,), member) for index, member in enumerate(tree.members)]
    items = (item for path, member in places if isinstance(member, Array)
             for item in unread(owner, [each.key for each in found if each.path == path and each.key is not None]))
    return Sealed(CWL, (('type', deepcopy(written)),), tuple(items))


def _kept(fields: tuple[tuple[str, Value], ...], *, output: bool) -> tuple[tuple[str, Value], ...]:
    """The fields of a port a workflow boundary promoted from it may state, reduced, in order."""
    allowed = _OUTPUT_BOUNDARY_FIELDS if output else _INPUT_BOUNDARY_FIELDS
    kept: list[tuple[str, Value]] = []
    for name, value in fields:
        if name not in allowed:
            continue
        if name == 'secondaryFiles':
            value = _statable_secondary_files(value)
            if not value:
                continue
        kept.append((name, deepcopy(value)))
    return tuple(kept)


def port_declaration(raw: Value, *, output: bool, promoted: bool) -> PortDeclaration:
    """One CWL port declaration: its neutral type, its CWL spelling, and the fields no node holds sealed with the
    refusal of each. A `promoted` port, a tool's, is only ever stated on a workflow boundary, so it keeps only the
    fields a boundary may state."""
    owner = 'WorkflowOutputParameter' if output else 'WorkflowInputParameter'
    if not isinstance(raw, dict):
        return PortDeclaration(read_type(raw), shorthand=True, sealed=sealed(()),
                               spelling=_spelling(raw, output=output))
    reserved = {'type', 'format', 'default'}
    if output:
        reserved.add('outputSource')
    fields = tuple((key, deepcopy(value)) for key, value in raw.items() if key not in reserved)
    if promoted:
        fields = _kept(fields, output=output)
    spelling = _spelling(raw.get('type'), output=output)
    return PortDeclaration(
        type=read_type(raw.get('type')),
        format=deepcopy(raw.get('format')),
        has_format='format' in raw,
        default=read_value(deepcopy(raw.get('default'))),
        has_default='default' in raw,
        sealed=Sealed(CWL, fields, unread(owner, (name for name, _ in fields))),
        spelling=spelling,
    )


def read_boundary(passthrough: tuple[tuple[str, Value], ...],
                  port_spans: tuple[tuple[str, str, SourceSpan], ...]) -> Boundary:
    """The ports a document's `inputs:` and `outputs:` declare, read out of the keys it passes through. A side written
    as a list is `listed` and holds no port."""
    written = dict(passthrough)
    ports: dict[str, tuple[BoundaryPort, ...]] = {}
    for side in ('inputs', 'outputs'):
        spans = {name: span for section, name, span in port_spans if section == side}
        raw = written.get(side)
        entries = tuple(raw.items()) if isinstance(raw, dict) else ()
        ports[side] = tuple(_boundary_port(str(name), declaration, side == 'outputs', spans.get(str(name)))
                            for name, declaration in entries)
    return Boundary(ports['inputs'], ports['outputs'],
                    tuple(side for side in ('inputs', 'outputs') if isinstance(written.get(side), list)))


def _boundary_port(name: str, raw: Value, output: bool, span: SourceSpan | None) -> BoundaryPort:
    """One port of a document's `inputs:` or `outputs:`; the declaration is read as it is written, whatever it is."""
    declaration = port_declaration(raw, output=output, promoted=False)
    if not (output and isinstance(raw, dict)):
        return BoundaryPort(name, declaration, span=span)
    unread: list[str] = [key for key in ('linkMerge', 'pickValue') if key in raw]
    unread += ['a list outputSource'] * isinstance(raw.get('outputSource'), list)
    return BoundaryPort(name, declaration, raw.get('outputSource'), 'outputSource' in raw, span, tuple(unread))
