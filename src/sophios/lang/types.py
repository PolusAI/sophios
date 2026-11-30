"""The types a port can carry, as Sophios means them and not as any one target spells them.

A port's type is a `Type`: an `Atom`, a `File` or a `Directory`, a `List`, a `Bag` or a `Map` of one type, a `Union`,
a `Record`, an `Enum`, or `Unknown`, which nothing is proved against. A door reads its own spelling into these nodes and
seals what they do not hold on the port; `assignable` is the one judge of an edge. Pure data and functions over it,
importing nothing of a door.
"""
import enum
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, NewType, TypeAlias, TypeVar

from .sealed import Sealed

if TYPE_CHECKING:
    from .nodes import Value


class Atom(str, enum.Enum):
    """A scalar: one integer type and one floating-point type, whatever width a target gives them."""

    NULL = 'null'
    BOOL = 'bool'
    INT = 'int'
    FLOAT = 'float'
    STRING = 'string'


@dataclass(frozen=True, slots=True)
class File:
    """A file: its `format`, a slash path such as `image/tiff/ome`; how its bytes are `encoding` (`gzip`), apart from
    the format; and the `companions` that travel beside it, as suffixes of its name (`.bai`)."""

    format: str | None = None
    encoding: str | None = None
    companions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Directory:
    """A directory: of a `format` of its own, or holding files `of` one type; never both."""

    format: str | None = None
    of: 'Type | None' = None

    def __post_init__(self) -> None:
        if self.format is not None and self.of is not None:
            raise ValueError('a Directory has a format or says what it holds, not both')


@dataclass(frozen=True, slots=True)
class List:
    """An ordered list of `items`."""

    items: 'Type'


@dataclass(frozen=True, slots=True)
class Bag:
    """An unordered collection of `items`, none of them null."""

    items: 'Type'

    def __post_init__(self) -> None:
        if optional(self.items) or self.items is Atom.NULL:
            raise ValueError('a bag never holds null')


@dataclass(frozen=True, slots=True)
class Map:
    """Values of `items`, each under a string key."""

    items: 'Type'


@dataclass(frozen=True, slots=True)
class Union:
    """Any one of `members`: `null` first when it is one, no member twice, none itself a union."""

    members: 'tuple[Type, ...]'


@dataclass(frozen=True, slots=True)
class Record:
    """A value with the named `fields`, each a type, in the order they were declared; an `open` one may hold more."""

    fields: 'tuple[tuple[str, Type], ...]'
    open: bool = False


@dataclass(frozen=True, slots=True)
class Enum:
    """One of the `symbols`, in the order they were declared."""

    symbols: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Unknown:
    """A type nothing is proved against: an untyped foreign port, or one whose type no other node holds."""


#: What a port carries.
Type: TypeAlias = Atom | File | Directory | List | Bag | Map | Union | Record | Enum | Unknown


@dataclass(frozen=True, slots=True)
class PortDeclaration:
    """The complete declaration of one process or workflow port: its type, its `format` as the door read it (which
    inference compares), its `default` (`has_default` tells an authored `default: null` from none), whether it was
    written as its type alone, the fields no node holds (`sealed`) and the door's own spelling of its type
    (`spelling`), each with the refusal of what a target that cannot write it must refuse."""

    type: Type
    format: 'Value' = None
    has_format: bool = False
    default: 'Value' = None
    has_default: bool = False
    shorthand: bool = False
    sealed: Sealed | None = None
    spelling: Sealed | None = None


#: A `PortDeclaration` reduced to what a workflow boundary may state. Only
#: `declarations.boundary_declaration` produces one.
BoundaryDeclaration = NewType('BoundaryDeclaration', PortDeclaration)


def declares_type(declaration: PortDeclaration) -> bool:
    """Whether `declaration` states a type: any but `Unknown`, or `Unknown` as a door spelled it."""
    return declaration.type != Unknown() or declaration.spelling is not None


class ScatterMethod(str, enum.Enum):
    """How a scatter over several inputs combines them: the names of the standard's `scatterMethod`."""

    dotproduct = "dotproduct"
    flat_crossproduct = "flat_crossproduct"
    nested_crossproduct = "nested_crossproduct"


class Merge(str, enum.Enum):
    """How a step input joins several sources into one value."""

    NESTED = 'merge_nested'
    FLATTENED = 'merge_flattened'


class Pick(str, enum.Enum):
    """Which of the non-null values a step input takes."""

    FIRST = 'first_non_null'
    ONLY = 'the_only_non_null'
    ALL = 'all_non_null'


_Name = TypeVar('_Name', bound=enum.Enum)


@dataclass(frozen=True, slots=True)
class UnnamedWay:
    """A merge, a pick or a scatter method the standard has no name for: `value`, as the author wrote it. Nothing
    judges it; a target that cannot run it refuses it by name."""

    value: 'Value'


def named(names: 'type[_Name]', written: 'Value') -> '_Name | UnnamedWay | None':
    """The member of `names` that `written` is, an `UnnamedWay` of it where it is none of them, None where it is
    null."""
    if written is None:
        return None
    return next((way for way in names if way == written), UnnamedWay(written))


#: The names of the methods above, which a document spells them with.
SCATTER_METHODS: Final = frozenset(method.value for method in ScatterMethod)
#: The two picks that give one value where `all_non_null` gives a list.
PICKS_ONE: Final = frozenset({Pick.FIRST.value, Pick.ONLY.value})


def type_name(type_: Type) -> str:
    """`type_` named in a message: `File?`, `list<string>`, `union(int, string)`, `record`."""
    match type_:
        case Atom():
            return type_.value
        case File():
            return 'File'
        case Directory():
            return 'Directory'
        case List(items=items):
            return f'list<{type_name(items)}>'
        case Bag(items=items):
            return f'bag<{type_name(items)}>'
        case Map(items=items):
            return f'map<{type_name(items)}>'
        case Union(members=members):
            rest, absent = without_null(type_)
            if absent and not isinstance(rest, Union):
                return f'{type_name(rest)}?'
            return 'union(' + ', '.join(type_name(member) for member in members) + ')'
        case Record():
            return 'record'
        case Enum():
            return 'enum'
        case Unknown():
            return 'Unknown'


def nullable(type_: Type) -> Type:
    """`type_` or `null`: a union with `null` first and no member twice."""
    members = type_.members if isinstance(type_, Union) else (type_,)
    return Union((Atom.NULL, *(member for member in members if member is not Atom.NULL)))


def without_null(type_: Type) -> tuple[Type, bool]:
    """`type_` without its `null`, and whether it had one: the one type that remains, or the union of the several."""
    if not isinstance(type_, Union) or Atom.NULL not in type_.members:
        return type_, False
    rest = tuple(member for member in type_.members if member is not Atom.NULL)
    if len(rest) == 1:
        return rest[0], True
    return Union(rest), True


def optional(type_: Type) -> bool:
    """Whether a port of `type_` accepts `null` itself, not merely in its items."""
    return isinstance(type_, Union) and Atom.NULL in type_.members


def lists(type_: Type) -> bool:
    """Whether a value of `type_` is a list or a bag, `null` aside."""
    return isinstance(without_null(type_)[0], (List, Bag))


def layered(type_: Type, rank: int) -> Type:
    """`type_` inside `rank` list layers."""
    for _ in range(rank):
        type_ = List(type_)
    return type_


def delivered(produced: Type, *, sources: int, merge: 'Merge | UnnamedWay | None',
              pick: 'Pick | UnnamedWay | None') -> Type:
    """The type a step-input record delivers from sources of type `produced`: the list `merge` makes of them (a
    merged list stays flat; one source with no `merge` is not wrapped) or, for a `pick` that picks one value, one
    element of it. `Unknown` where a pick has no list to take an element of."""
    if (sources == 1 and merge is None) or (merge is Merge.FLATTENED and isinstance(produced, List)):
        merged = produced
    else:
        merged = List(produced)
    if pick not in (Pick.FIRST, Pick.ONLY):
        return merged
    if isinstance(merged, List):
        return merged.items
    return Unknown()


def permits_format(type_: Type) -> bool:
    """Whether a value of `type_` can carry a format: a `File`, or a collection or union holding one."""
    match type_:
        case File():
            return True
        case List(items=items) | Bag(items=items):
            return permits_format(items)
        case Union(members=members):
            return any(permits_format(member) for member in members)
    return False


def subformat(format_: str, of: str) -> bool:
    """Whether `format_` is `of` or narrows it: `of`'s slash-separated segments are the first of `format_`'s, so
    `image/tiff/ome` is a subformat of `image/tiff` and of `image`."""
    narrow = format_.split('/')
    wide = of.split('/')
    return narrow[:len(wide)] == wide


class Verdict(enum.Enum):
    """What Sophios can prove of a value of one type going where another is declared."""

    YES = 'yes'
    NO = 'no'
    UNKNOWN = 'unknown'


def _all(verdicts: list[Verdict]) -> Verdict:
    """Every part holds: no if one does not, yes if every one does."""
    if Verdict.NO in verdicts:
        return Verdict.NO
    if all(verdict is Verdict.YES for verdict in verdicts):
        return Verdict.YES
    return Verdict.UNKNOWN


def _any(verdicts: list[Verdict]) -> Verdict:
    """Some member holds: yes if one does, no only if every one does not."""
    if Verdict.YES in verdicts:
        return Verdict.YES
    if verdicts and all(verdict is Verdict.NO for verdict in verdicts):
        return Verdict.NO
    return Verdict.UNKNOWN


def _format(source: str | None, sink: str | None) -> Verdict:
    """A format going where `sink` is declared: anything where none is; unknown from a source that names none."""
    if sink is None:
        return Verdict.YES
    if source is None:
        return Verdict.UNKNOWN
    return Verdict.YES if subformat(source, sink) else Verdict.NO


def _file(source: File, sink: File) -> Verdict:
    """A file by its format, its encoding (apart from the format) and the companions the sink asks for."""
    encoding = Verdict.YES
    if sink.encoding is not None and source.encoding is None:
        encoding = Verdict.UNKNOWN
    elif sink.encoding is not None and source.encoding != sink.encoding:
        encoding = Verdict.NO
    companions = Verdict.YES if set(sink.companions) <= set(source.companions) else Verdict.NO
    return _all([_format(source.format, sink.format), encoding, companions])


def _directory(source: Directory, sink: Directory) -> Verdict:
    """A directory by its format, and by what it holds where the sink says."""
    held = Verdict.YES
    if sink.of is not None:
        held = Verdict.UNKNOWN if source.of is None else assignable(source.of, sink.of)
    return _all([_format(source.format, sink.format), held])


def _record(source: Record, sink: Record) -> Verdict:
    """A record by each field the sink declares: the source's field, or null where a closed source has none, or
    unknown where an open one may. A field the sink does not declare is never read, so it never refuses."""
    held = dict(source.fields)
    verdicts: list[Verdict] = []
    for name, field in sink.fields:
        if name in held:
            verdicts.append(assignable(held[name], field))
        elif source.open and not optional(field):
            verdicts.append(Verdict.UNKNOWN)
        else:
            verdicts.append(assignable(Atom.NULL, field))
    return _all(verdicts)


def assignable(source: Type, sink: Type) -> Verdict:
    """Whether a value of `source` may go where `sink` is declared: the one judge of every edge.

    Conservative: a caller refuses only `NO`. A union is judged by its members, `YES` when one is; `Unknown`, a
    record or an enum against anything else is `UNKNOWN`; there is no widening from `int` to `float`.
    """
    if isinstance(source, Unknown) or isinstance(sink, Unknown):
        return Verdict.UNKNOWN
    if isinstance(source, Union):
        return _any([assignable(member, sink) for member in source.members])
    if isinstance(sink, Union):
        return _any([assignable(source, member) for member in sink.members])
    match source, sink:
        case Atom(), Atom():
            return Verdict.YES if source is sink else Verdict.NO
        case File(), File():
            return _file(source, sink)
        case Directory(), Directory():
            return _directory(source, sink)
        case (List(items=held), List(items=taken)) | (Bag(items=held), Bag(items=taken)) \
                | (Map(items=held), Map(items=taken)):
            return assignable(held, taken)
        case Record(), Record():
            return _record(source, sink)
        case Enum(symbols=held), Enum(symbols=taken):
            return Verdict.YES if set(held) <= set(taken) else Verdict.UNKNOWN
        case (Record() | Enum(), _) | (_, Record() | Enum()):
            return Verdict.UNKNOWN
    return Verdict.NO
