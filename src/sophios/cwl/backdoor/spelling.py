"""A port's type, spelled as CWL writes one: the spelling the port was read from, where it has one."""
from typing import Final

from ...lang.nodes import Value
from ...lang.sealed import Sealed
from ...lang.types import List, PortDeclaration, Type
from ..types import Array, CwlType, Name, Other, Record, Union, Unread, cwl_of, layered, of_cwl, read_typed, spell

#: The language whose spelling this door writes back.
_DIALECT = 'cwl'


def written_type(type_: CwlType, unread: tuple[Unread, ...] = ()) -> Value:
    """`type_` as a port's `type:` field, with what the type wrote beyond its nodes (`unread`) put back: a `null` and
    one other type `X?`, an array of one type `X[]`, where `X` is a named type (and `X?` an array of one) -- CWL
    expands one suffix in that field alone; any other shape in the long form."""
    paths = {item.path for item in unread}
    match type_:
        case Union(members=(Name.NULL, Array(items=Name() as items))) if _named(items) \
                and not paths & {(), (1,), (1, 'items')}:
            return f'{items.value}[]?'
        case Union(members=(Name.NULL, Name() as member)) if _named(member) and not paths & {(), (1,)}:
            return f'{member.value}?'
        case Array(items=Name() as items) if _named(items) and not paths & {(), ('items',)}:
            return f'{items.value}[]'
    return spell(type_, unread)


def _named(type_: Name) -> bool:
    """Whether `type_` takes a suffix: any name but `null` and `Any`."""
    return type_ not in (Name.NULL, Name.ANY)


def _own(spelling: Sealed | None) -> dict[str, Value]:
    """What CWL wrote of a port's type, by key (`type`); nothing where no CWL spelled it."""
    if spelling is None or spelling.dialect != _DIALECT:
        return {}
    return dict(spelling.source)


def _spelled(type_: Type, written: Value) -> tuple[CwlType, tuple[Unread, ...]] | None:
    """The CWL tree of `written`, a port's own spelling, inside the list layers `type_` adds around what it means;
    None where `type_` is not that meaning in layers."""
    tree, unread = read_typed(written)
    meaning = of_cwl(tree)
    rank = 0
    while type_ != meaning and isinstance(type_, List):
        type_ = type_.items
        rank += 1
    if type_ != meaning:
        return None
    return layered(tree, unread, rank)


def _tree(declaration: PortDeclaration) -> tuple[CwlType, tuple[Unread, ...]]:
    """A port's type as CWL's tree: the CWL it was read from, inside the layers a scatter adds, else its neutral type
    as CWL names it."""
    own = _own(declaration.spelling)
    if 'type' in own:
        spelled = _spelled(declaration.type, own['type'])
        if spelled is not None:
            return spelled
    return cwl_of(declaration.type), ()


def port_type(declaration: PortDeclaration) -> Value:
    """The `type:` a port writes."""
    return written_type(*_tree(declaration))


#: CWL's numbers, each of a width.
_NUMBERS: Final = frozenset({Name.INT, Name.LONG, Name.FLOAT, Name.DOUBLE})


def crosses_width(source: PortDeclaration, sink: PortDeclaration) -> bool:
    """Whether a value of `source` reaches `sink` only through a number of another width, which cwltool does not
    connect: no member of the one meets a member of the other but for a number's width."""
    return not _meets(_tree(source)[0], _tree(sink)[0])


def _meets(source: CwlType, sink: CwlType) -> bool:
    """Whether some member of `source` but `null` meets some member of `sink` as far as widths go, at any depth, as a
    scatter adds layers the declarations do not show: a number or `null` only itself, `Any` everything; what is
    neither is judged before any door runs."""
    if isinstance(source, Union):
        return any(_meets(member, sink) for member in source.members if member is not Name.NULL)
    if isinstance(sink, Union):
        return any(_meets(source, member) for member in sink.members)
    match source, sink:
        case (Name.ANY | Other(), _) | (_, Name.ANY | Other()):
            return True
        case Array(items=held), Array(items=taken) if held is not None and taken is not None:
            return _meets(held, taken)
        case Array(items=held), _ if held is not None:
            return _meets(held, sink)
        case _, Array(items=taken) if taken is not None:
            return _meets(source, taken)
        case Record(fields=held), Record(fields=taken):
            fields = dict(held)
            return all(_meets(fields[name], field) for name, field in taken if name in fields)
        case (Name.NULL, Name()) | (Name(), Name.NULL):
            return source is sink
        case Name(), Name() if source in _NUMBERS or sink in _NUMBERS:
            return source is sink
    return True


def scalar_width(declaration: PortDeclaration) -> Name | None:
    """The one number a port's CWL type is, `null` aside; None where it is anything else."""
    tree = _tree(declaration)[0]
    if isinstance(tree, Union) and tree.members[0] is Name.NULL and len(tree.members) == 2:
        tree = tree.members[1]
    if isinstance(tree, Name) and tree in _NUMBERS:
        return tree
    return None
