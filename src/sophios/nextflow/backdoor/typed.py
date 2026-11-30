"""Whether a value, or what a step input gives, is of the type of the input it reaches, as cwltool checks it."""
from ...lang.nodes import Value
from ...lang.types import Atom, Bag, Directory, Enum, File, List, Map, Record, Type, Union, Unknown
from ...lang.values import FileKind, FileValue


def holds(type_: Type, value: Value) -> bool:
    """Whether `value` is one of `type_`; a type nothing judges, `Unknown`, holds any value."""
    match type_:
        case Union(members=members):
            return any(holds(member, value) for member in members)
        case List(items=items) | Bag(items=items):
            return isinstance(value, list) and all(holds(items, item) for item in value)
        case Map(items=items):
            return isinstance(value, dict) and all(holds(items, item) for item in value.values())
        case Enum(symbols=symbols):
            return isinstance(value, str) and value in symbols
        case Record(fields=fields):
            if not isinstance(value, dict) or not set(value) <= {name for name, _ in fields}:
                return False
            return all(holds(field, value.get(name)) for name, field in fields)
        case File():
            return isinstance(value, FileValue) and value.kind is FileKind.FILE
        case Directory():
            return isinstance(value, FileValue) and value.kind is FileKind.DIRECTORY
        case Unknown():
            return True
    return _atom(type_, value)


def _atom(atom: Atom, value: Value) -> bool:
    """Whether `value` is one of `atom`: an int is a number of each kind, a bool none."""
    number = isinstance(value, (int, float)) and not isinstance(value, bool)
    match atom:
        case Atom.NULL:
            return value is None
        case Atom.BOOL:
            return isinstance(value, bool)
        case Atom.INT:
            return number and isinstance(value, int)
        case Atom.FLOAT:
            return number
        case Atom.STRING:
            return isinstance(value, str)


def fits(given: Type, taken: Type) -> bool:
    """Whether a value of `given` may be one of `taken` as far as its list levels tell: a list where a list goes, one
    value where one goes. A none is the run's to judge, and a type nothing judges, `Unknown`, fits any."""
    if isinstance(given, Union):
        return all(fits(member, taken) for member in given.members)
    if isinstance(taken, Union):
        members = [member for member in taken.members if member is not Atom.NULL]
        return not members or any(fits(given, member) for member in members)
    if Atom.NULL in (given, taken) or _unjudged(given) or _unjudged(taken):
        return True
    if isinstance(given, (List, Bag)) and isinstance(taken, (List, Bag)):
        return fits(given.items, taken.items)
    return isinstance(given, (List, Bag)) == isinstance(taken, (List, Bag))


def unchecked(given: Type, taken: Type) -> bool:
    """Whether a value of `given` may reach `taken` with nothing to check it by, which cwltool checks at run time:
    `given` holds a type nothing judges, `Unknown`, at some level, and `taken` states each of its own."""
    return _holds_unjudged(given) and not _holds_unjudged(taken)


def _holds_unjudged(type_: Type) -> bool:
    match type_:
        case Union(members=members):
            return any(_holds_unjudged(member) for member in members)
        case List(items=items) | Bag(items=items) | Map(items=items):
            return _holds_unjudged(items)
        case Record(fields=fields):
            return any(_holds_unjudged(field) for _, field in fields)
    return _unjudged(type_)


def _unjudged(type_: Type) -> bool:
    return isinstance(type_, Unknown)
