"""CWL's types: a written type read into CWL's own tree of names, that tree read as the neutral type it means, and a
neutral type spelled as CWL names it.

The tree keeps what CWL says and the neutral type does not (`int` beside `long`, a schema's own keys as `Unread`
items), so the CWL back door writes a port's type back as it was read. Imports only `lang`.
"""
import enum
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any, Final, TypeAlias

from ..lang import types as neutral
from ..lang.nodes import Value


class Name(str, enum.Enum):
    """The names a CWL type can be. `Any` stands for a value nothing is proved against."""

    NULL = 'null'
    BOOLEAN = 'boolean'
    INT = 'int'
    LONG = 'long'
    FLOAT = 'float'
    DOUBLE = 'double'
    STRING = 'string'
    FILE = 'File'
    DIRECTORY = 'Directory'
    ANY = 'Any'


@dataclass(frozen=True, slots=True)
class Array:
    """An array of `items`. `items` is None only where the type wrote no `items` at all: a type that wrote
    `items: null` has `Other()` items, a different thing to take an element of."""

    items: 'CwlType | None'


@dataclass(frozen=True, slots=True)
class Union:
    """Any one of `members`: `null` first when it is one, no member twice, none itself a union."""

    members: 'tuple[CwlType, ...]'


@dataclass(frozen=True, slots=True)
class Record:
    """A value with the named `fields`, each a type, in the order they were declared."""

    fields: 'tuple[tuple[str, CwlType], ...]'


@dataclass(frozen=True, slots=True)
class Enum:
    """One of the `symbols`, in the order they were declared."""

    symbols: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Other:
    """A type CWL does not resolve here: a name no schema of the port gives (`name`, which tells two such types
    apart) or no type at all (`name` None, the shape of a type that wrote none or wrote one that is none of the
    above, which an `Unread` item keeps)."""

    name: str | None = None


#: A type as CWL writes it.
CwlType: TypeAlias = Name | Array | Union | Record | Enum | Other

#: Where in a type a node sits: `items` into an array, an index into a union's members, `fields` and a field's name
#: into a record, and `type` after those into the type a field holds.
Place: TypeAlias = tuple[str | int, ...]


@dataclass(frozen=True, slots=True)
class Unread:
    """What a type wrote that no node of it holds: `value` under `key` of the schema at `path` or, with no `key`,
    the whole spelling of the node there."""

    path: Place
    key: str | None
    value: Value


_NAMES: Final = {name.value: name for name in Name}
_STREAMS: Final = ('stdin', 'stdout', 'stderr')
_NEUTRAL_ATOMS: Final = {
    Name.NULL: neutral.Atom.NULL, Name.BOOLEAN: neutral.Atom.BOOL, Name.INT: neutral.Atom.INT,
    Name.LONG: neutral.Atom.INT, Name.FLOAT: neutral.Atom.FLOAT, Name.DOUBLE: neutral.Atom.FLOAT,
    Name.STRING: neutral.Atom.STRING,
}
#: The name CWL gives each neutral atom where the port wrote none: the widest.
_CWL_ATOMS: Final = {
    neutral.Atom.NULL: Name.NULL, neutral.Atom.BOOL: Name.BOOLEAN, neutral.Atom.INT: Name.LONG,
    neutral.Atom.FLOAT: Name.DOUBLE, neutral.Atom.STRING: Name.STRING,
}


def expand_shorthand(declared: Value) -> Value:
    """One layer of CWL's type shorthand, without changing the caller's declaration: `T[]` is an array of `T`, and
    `T?` is `T` or null."""
    if not isinstance(declared, str):
        return declared
    if declared.endswith('[]') and len(declared) > 2:
        return {'type': 'array', 'items': declared[:-2]}
    if declared.endswith('?') and len(declared) > 1:
        return ['null', declared[:-1]]
    return declared


def canonical_type(declared: Value) -> Value:
    """A written type with its shorthand expanded at every layer, through an array's items."""
    match expand_shorthand(declared):
        case ['null', inner] if isinstance(declared, str):
            return ['null', canonical_type(inner)]
        case dict() as array if array.get('type') == 'array' and 'items' in array:
            return {**array, 'items': canonical_type(array['items'])}
    return declared


def required(type_: Value) -> tuple[Value, bool]:
    """A port's written type without its `null`, and whether it had one: the one type that remains, or the list of
    the several."""
    if not isinstance(type_, list) or 'null' not in type_:
        return type_, False
    rest = [member for member in type_ if member != 'null']
    return (rest[0] if len(rest) == 1 else rest), True


def read_type(raw: Value) -> neutral.Type:
    """The neutral type a written CWL type means."""
    return of_cwl(read_typed(raw)[0])


def read_typed(raw: Value) -> tuple[CwlType, tuple[Unread, ...]]:
    """A written type as CWL's tree, and what it wrote that no node of the tree holds: every key of a schema but the
    ones its node holds, a record field's keys but its name and type, and the whole of a shape that is none of the
    types. `T?` and `T[]` shorthand is expanded wherever it is written, so `string?[]` is an array of nullable
    strings. `stdin`, `stdout` and `stderr` mean `File`; a type that holds itself is `Other` where it comes round
    again."""
    found: list[Unread] = []
    return _read(raw, (), found, frozenset()), tuple(found)


def _fields(raw: dict[str, Any]) -> 'list[tuple[str, Any, dict[str, Any]]] | None':
    """A record's fields as `(name, type, other keys)` in the order written, from the list form or the map form, or
    None where it writes neither."""
    match raw.get('fields'):
        case list() as entries if all(isinstance(entry, dict) and isinstance(entry.get('name'), str)
                                      and 'type' in entry for entry in entries):
            return [(entry['name'], entry['type'], {key: value for key, value in entry.items()
                                                    if key not in ('name', 'type')}) for entry in entries]
        case dict() as entries:
            return [(str(name), entry['type'], {key: value for key, value in entry.items() if key != 'type'})
                    if isinstance(entry, dict) and 'type' in entry else (str(name), entry, {})
                    for name, entry in entries.items()]
    return None


def _read_union(raw: list[Any], path: Place, unread: list[Unread], inside: frozenset[int]) -> Union:
    """A list of types as one union: each member's own shorthand expanded, `null` once and first, no duplicates. What
    a member left unread moves to the place its type takes in the union, not the place it was written."""
    read: list[tuple[CwlType, list[Unread]]] = []
    for item in raw:
        held: list[Unread] = []
        read.append((_read(item, (), held, inside), held))
    members: list[CwlType] = []
    for expanded, _ in read:
        for member in expanded.members if isinstance(expanded, Union) else (expanded,):
            if member not in members:
                members.append(member)
    union = Union((*[Name.NULL] * (Name.NULL in members), *(member for member in members if member != Name.NULL)))
    for expanded, held in read:
        for item in held:
            if isinstance(expanded, Union):
                inner = expanded.members[int(item.path[0])]
                rest = item.path[1:]
            else:
                inner = expanded
                rest = item.path
            unread.append(replace(item, path=(*path, union.members.index(inner), *rest)))
    return union


def _read(raw: Any, path: Place, unread: list[Unread], open_: frozenset[int]) -> CwlType:
    """`raw` as a type, the keys no node holds appended to `unread` at `path`."""
    if isinstance(raw, str):
        if raw in _STREAMS:
            return Name.FILE
        layer = expand_shorthand(raw)
        if layer is not raw:
            return _read(layer, path, unread, open_)
        return _NAMES.get(raw) or Other(raw)
    if id(raw) in open_:
        unread.append(Unread(path, None, deepcopy(raw)))
        return Other()
    inside = open_ | {id(raw)}
    if isinstance(raw, list):
        return _read_union(raw, path, unread, inside)
    kind = raw.get('type') if isinstance(raw, dict) else None
    fields = _fields(raw) if kind == 'record' else None
    if kind not in ('array', 'record', 'enum') or kind == 'record' and fields is None \
            or kind == 'enum' and not (isinstance(raw.get('symbols'), list)
                                       and all(isinstance(symbol, str) for symbol in raw['symbols'])):
        if raw is not None:
            unread.append(Unread(path, None, deepcopy(raw)))
        return Other()
    keys = {'array': ('type', 'items'), 'record': ('type', 'fields'), 'enum': ('type', 'symbols')}[kind]
    unread.extend(Unread(path, str(key), deepcopy(value))
                  for key, value in sorted(raw.items(), key=lambda entry: str(entry[0])) if key not in keys)
    match kind:
        case 'array':
            return Array(_read(raw['items'], (*path, 'items'), unread, inside) if 'items' in raw else None)
        case 'record':
            for name, _, other in fields or ():
                unread.extend(Unread((*path, 'fields', name), key, deepcopy(value)) for key, value in other.items())
            return Record(tuple((name, _read(member, (*path, 'fields', name, 'type'), unread, inside))
                                for name, member, _ in fields or ()))
    return Enum(tuple(raw['symbols']))


def of_cwl(type_: CwlType) -> neutral.Type:
    """The neutral type CWL's `type_` means: one `int` for `int` and `long`, one `float` for `float` and `double`,
    `Unknown` for `Any` and for what CWL does not resolve here."""
    match type_:
        case Name.FILE:
            return neutral.File()
        case Name.DIRECTORY:
            return neutral.Directory()
        case Name.ANY:
            return neutral.Unknown()
        case Name():
            return _NEUTRAL_ATOMS[type_]
        case Array(items=None) | Other():
            return neutral.Unknown()
        case Array(items=items) if items is not None:
            return neutral.List(of_cwl(items))
        case Union(members=members):
            return _neutral_union([of_cwl(member) for member in members])
        case Record(fields=fields):
            return neutral.Record(tuple((name, of_cwl(field)) for name, field in fields))
        case Enum(symbols=symbols):
            return neutral.Enum(symbols)
    raise TypeError(f'not a CWL type: {type_!r}')


def _neutral_union(members: list[neutral.Type]) -> neutral.Type:
    """The members CWL's union means, `null` first and none twice: one type where only one remains."""
    distinct: list[neutral.Type] = []
    for member in members:
        if member not in distinct:
            distinct.append(member)
    if len(distinct) == 1:
        return distinct[0]
    return neutral.Union(tuple(distinct))


def cwl_of(type_: neutral.Type) -> CwlType:
    """The CWL tree a neutral type is written as where no port wrote one: the widest number, `Any` for `Unknown` and
    for a map, which CWL has no type of, and an array for a bag.

    Raises:
        ValueError: `type_` holds what no CWL type says and the CWL door does not write yet: a File's format,
            encoding or companions, a Directory's format or files, an open record.
    """
    match type_:
        case neutral.Atom():
            return _CWL_ATOMS[type_]
        case neutral.File(format=None, encoding=None, companions=()):
            return Name.FILE
        case neutral.Directory(format=None, of=None):
            return Name.DIRECTORY
        case neutral.List(items=items) | neutral.Bag(items=items):
            return Array(cwl_of(items))
        case neutral.Map() | neutral.Unknown():
            return Name.ANY
        case neutral.Union(members=members):
            return Union(tuple(cwl_of(member) for member in members))
        case neutral.Record(fields=fields, open=False):
            return Record(tuple((name, cwl_of(field)) for name, field in fields))
        case neutral.Enum(symbols=symbols):
            return Enum(symbols)
    raise ValueError(f'no CWL type is written for {type_!r}')


def layered(type_: CwlType, unread: tuple[Unread, ...], rank: int) -> tuple[CwlType, tuple[Unread, ...]]:
    """`type_` inside `rank` array layers, what it wrote beyond its nodes moved inside with it."""
    inside = ('items',) * rank
    for _ in range(rank):
        type_ = Array(type_)
    return type_, tuple(replace(item, path=(*inside, *item.path)) for item in unread)


def spell(type_: CwlType, unread: tuple[Unread, ...] = (), path: Place = ()) -> Value:
    """`type_` in plain `str`, `list` and `dict` values, with what it wrote beyond its nodes (`unread`) put back:
    CWL's long form, which a port's `type:` field shortens (`cwl.backdoor.spelling`)."""
    held = [item for item in unread if item.path == path]
    if any(item.key is None for item in held):
        return deepcopy(held[0].value)
    body: dict[str, Value]
    match type_:
        case Name():
            return type_.value
        case Other(name=name):
            return name
        case Union(members=members):
            return [spell(member, unread, (*path, index)) for index, member in enumerate(members)]
        case Array(items=items):
            body = {'type': 'array'}
            if items is not None:
                body['items'] = spell(items, unread, (*path, 'items'))
        case Record(fields=fields):
            body = {'type': 'record', 'fields': [
                {'name': name, 'type': spell(field, unread, (*path, 'fields', name, 'type')),
                 **{str(item.key): deepcopy(item.value) for item in unread if item.path == (*path, 'fields', name)}}
                for name, field in fields]}
        case Enum(symbols=symbols):
            body = {'type': 'enum', 'symbols': list(symbols)}
        case _:
            raise TypeError(f'not a type: {type_!r}')
    return body | {str(item.key): deepcopy(item.value) for item in held}
