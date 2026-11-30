"""A port's type is a neutral `Type`, which `assignable` judges; the CWL door reads its own spelling into one, keeps the
spelling to write back, and spells a type it did not read in CWL's widest names."""
from typing import Any

import pytest
from hypothesis import given

from sophios.cwl.backdoor.spelling import crosses_width, port_type, written_type
from sophios.cwl.importer.ports import port_declaration
from sophios.cwl.types import Enum as CwlEnum, Name, Other, Record as CwlRecord, Unread, cwl_of, of_cwl, \
    read_type, read_typed, spell
from sophios.ir.declarations import boundary_declaration
from sophios.ir.types import AuthoredName, Direction, Namespace, Port, PortId, StepId
from sophios.lang.types import (
    Atom, Bag, Directory, Enum, File, List, Map, Merge, Pick, Record, Type, Union, Unknown, Verdict, assignable,
    delivered, layered, nullable, subformat,
)

from .strategies import cwl_types, formats, neutral_types

#: A written type and the canonical spelling it means: shorthand expanded at every depth, `null` first, no member
#: twice, a stream a `File`, and what is not judged left as written, key order included.
_CANONICAL: tuple[tuple[Any, Any], ...] = (
    ('string?', ['null', 'string']), ('string?[]', {'type': 'array', 'items': ['null', 'string']}),
    ('string[]?', ['null', {'type': 'array', 'items': 'string'}]),
    (['string', 'null', 'string?'], ['null', 'string']), ([['null', 'int'], 'File'], ['null', 'int', 'File']),
    (['stderr', 'File'], ['File']), ({'type': 'array', 'items': 'stdout'}, {'type': 'array', 'items': 'File'}),
    ({'type': 'array', 'items': None}, {'type': 'array', 'items': None}),
    ({'items': 'int[]', 'type': 'array', 'doc': 'd'},
     {'items': {'type': 'array', 'items': 'int'}, 'type': 'array', 'doc': 'd'}),
    ({'type': 'record', 'name': 'r',
      'fields': [{'name': 'a', 'type': 'int?', 'doc': 'd'}, {'name': 'b', 'type': 'File'}]},
     {'type': 'record', 'name': 'r', 'fields': [{'name': 'a', 'type': ['null', 'int'], 'doc': 'd'},
                                                {'name': 'b', 'type': 'File'}]}),
    ({'type': 'record', 'fields': {'a': 'string[]'}},
     {'type': 'record', 'fields': [{'name': 'a', 'type': {'type': 'array', 'items': 'string'}}]}),
    ({'type': 'record', 'fields': 3}, {'type': 'record', 'fields': 3}),
    ({'type': 'enum', 'symbols': ['a', 'b'], 'name': 'e'}, {'type': 'enum', 'symbols': ['a', 'b'], 'name': 'e'}),
    # a union's member keeps what it wrote beyond its type when the union puts `null` first
    (['string', {'type': 'array', 'items': 'string', 'inputBinding': {'prefix': '-a'}}, 'null'],
     ['null', 'string', {'type': 'array', 'items': 'string', 'inputBinding': {'prefix': '-a'}}]),
    ('example.org#Thing', 'example.org#Thing'), (None, None),
)


@pytest.mark.fast
@pytest.mark.parametrize(('written', 'canonical'), _CANONICAL)
def test_a_written_cwl_type_means_its_canonical_spelling(written: Any, canonical: Any) -> None:
    """`spell` of what the CWL door reads is the canonical spelling, and it is read back as itself."""
    type_, unread = read_typed(written)
    assert spell(type_, unread) == canonical
    assert read_typed(canonical) == (type_, unread)
    assert unread or spell(type_) == canonical


@pytest.mark.fast
@given(cwl_types('string', 'File', 'int', 'long', 'null', 'Any', 'stdin', 'example.org#Thing', None,
                 {'type': 'array'}))
def test_a_cwl_spelling_holds_plain_values_and_reads_back(written: Any) -> None:
    """A `Name` member would print as `<Name.INT: 'int'>` and cannot be dumped to YAML; the short form a port writes
    reads as what it shortens."""
    def plain(value: Any) -> bool:
        match value:
            case dict():
                return all(plain(item) for item in value.values())
            case list():
                return all(map(plain, value))
        return not isinstance(value, Name)

    spelled = spell(*read_typed(written))
    assert plain(spelled) and spell(*read_typed(spelled)) == spelled
    assert read_typed(written_type(*read_typed(written))) == read_typed(written)


@pytest.mark.fast
def test_cwl_widths_and_names_mean_one_neutral_type() -> None:
    """`int` and `long` are one `int`, `float` and `double` one `float`; `Any` and what CWL does not resolve here are
    `Unknown`; a union of what is then one type is that type."""
    assert read_type('long') == read_type('int') == Atom.INT
    assert read_type('double?') == read_type(['null', 'float']) == Union((Atom.NULL, Atom.FLOAT))
    assert read_type(['int', 'long']) == Atom.INT
    assert read_type('Any') == read_type('example.org#Thing') == read_type({'type': 'array'}) == Unknown()
    assert read_type('stdout[]') == List(File())


def _erased(type_: Type) -> Type:
    """What CWL keeps of a neutral type: a bag is an array, a map `Any`; a union of what is then alike is one
    member."""
    match type_:
        case List(items=items) | Bag(items=items):
            return List(_erased(items))
        case Map():
            return Unknown()
        case Record(fields=fields):
            return Record(tuple((name, _erased(field)) for name, field in fields))
        case Union(members=members):
            erased: list[Type] = []
            for member in map(_erased, members):
                if member not in erased:
                    erased.append(member)
            return erased[0] if len(erased) == 1 else Union(tuple(erased))
    return type_


def _written(type_: Type) -> bool:
    """Whether CWL has a type for every part of `type_`: no File's format, encoding or companions, no Directory's
    format or files, no open record."""
    match type_:
        case File(format=None, encoding=None, companions=()) | Directory(format=None, of=None):
            return True
        case File() | Directory():
            return False
        case Map():
            return True
        case List(items=items) | Bag(items=items):
            return _written(items)
        case Record(fields=fields, open=open_):
            return not open_ and all(_written(field) for _, field in fields)
        case Union(members=members):
            return all(map(_written, members))
    return True


@pytest.mark.fast
@given(neutral_types)
def test_a_neutral_type_spelled_on_cwl_reads_back_as_itself_bar_what_cwl_erases(type_: Type) -> None:
    """A type no port spelled is written in CWL's names and read back as itself, bar a bag and a map; one holding
    what CWL has no type of is not written at all."""
    if not _written(type_):
        with pytest.raises(ValueError):
            cwl_of(type_)
        return
    assert read_type(spell(cwl_of(type_))) == _erased(type_)


@pytest.mark.fast
@given(neutral_types.filter(lambda type_: 'Unknown' not in repr(type_)))
def test_a_type_is_assignable_to_itself(type_: Type) -> None:
    """Every type a value is proved against takes a value of itself."""
    assert assignable(type_, type_) is Verdict.YES


@pytest.mark.fast
@given(neutral_types)
def test_unknown_proves_nothing(type_: Type) -> None:
    """A value of `Unknown`, or one going where `Unknown` is declared, is neither proved to fit nor not to."""
    assert assignable(Unknown(), type_) is Verdict.UNKNOWN
    assert assignable(type_, Unknown()) is Verdict.UNKNOWN


@pytest.mark.fast
@given(formats, formats)
def test_a_file_goes_where_its_format_or_a_wider_one_is_declared(narrow: str, wide: str) -> None:
    """A format narrows another whose every segment it starts with; a file goes where its format or one it narrows
    is declared, and any file where none is."""
    assert subformat(narrow, wide) is (narrow == wide or narrow.startswith(f'{wide}/'))
    expected = Verdict.YES if subformat(narrow, wide) else Verdict.NO
    assert assignable(File(narrow), File(wide)) is expected
    assert assignable(Directory(of=File(narrow)), Directory(of=File(wide))) is expected
    assert assignable(File(narrow), File()) is Verdict.YES
    assert assignable(File(), File(wide)) is Verdict.UNKNOWN


@pytest.mark.fast
def test_assignable_tells_widths_lists_bags_and_encodings_apart_as_the_plan_says() -> None:
    """One `int` whatever CWL wrote, no widening into `float`, a list never a bag, an encoding apart from the format,
    a record by the fields its sink reads; a union fits where one of its members does."""
    assert assignable(read_type('int'), read_type('long')) is Verdict.YES
    assert assignable(Atom.INT, Atom.FLOAT) is Verdict.NO
    assert assignable(List(Atom.INT), Bag(Atom.INT)) is Verdict.NO
    assert assignable(File('text', 'gzip'), File('text', 'zstd')) is Verdict.NO
    assert assignable(File('text', 'gzip'), File('text')) is Verdict.YES
    assert assignable(File(companions=('.bai',)), File(companions=('.bai', '.csi'))) is Verdict.NO
    assert assignable(Union((Atom.NULL, Atom.STRING)), Atom.STRING) is Verdict.YES
    assert assignable(Union((Atom.INT, Atom.BOOL)), Atom.STRING) is Verdict.NO
    assert assignable(Record((('a', Atom.INT),)), Record((('a', Atom.INT), ('b', Atom.INT)))) is Verdict.NO
    assert assignable(Record((('a', Atom.INT),), open=True), Record((('b', Atom.INT),))) is Verdict.UNKNOWN
    assert assignable(Record((('a', Atom.INT),)), Record((('a', Atom.INT), ('b', nullable(Atom.INT))))) is Verdict.YES
    assert assignable(Record((('a', Atom.INT), ('b', Atom.INT))), Record((('a', Atom.INT),))) is Verdict.YES
    assert assignable(Enum(('a',)), Enum(('a', 'b'))) is Verdict.YES


@pytest.mark.fast
def test_a_bag_never_holds_null_and_a_directory_says_one_thing() -> None:
    """A bag of an optional type, and a Directory both of a format and holding files, are no types."""
    with pytest.raises(ValueError):
        Bag(Union((Atom.NULL, Atom.INT)))
    with pytest.raises(ValueError):
        Directory('image', File())


@pytest.mark.fast
def test_layers_wrap_the_type() -> None:
    """A promoted port is its type inside as many list layers as it is scattered over, none or several."""
    assert layered(read_type('File?'), 0) == read_type('File?')
    assert layered(read_type('File?'), 2) == List(List(Union((Atom.NULL, File()))))


@pytest.mark.fast
def test_a_record_delivers_what_its_merge_and_pick_make_of_its_sources() -> None:
    """A merged list stays flat, one source is not wrapped, a pick takes one element, none of a non-list is
    `Unknown`."""
    files = List(File())
    one = File()
    assert delivered(one, sources=1, merge=None, pick=None) == one
    assert delivered(one, sources=2, merge=Merge.NESTED, pick=None) == files
    assert delivered(files, sources=2, merge=Merge.FLATTENED, pick=None) == files
    assert delivered(files, sources=2, merge=Merge.NESTED, pick=None) == List(files)
    assert delivered(one, sources=2, merge=Merge.NESTED, pick=Pick.FIRST) == one
    assert delivered(one, sources=1, merge=None, pick=Pick.ONLY) == Unknown()
    assert delivered(one, sources=2, merge=Merge.NESTED, pick=Pick.ALL) == files
    assert delivered(Union((Atom.NULL, Atom.INT)), sources=1, merge=None, pick=None) == Union((Atom.NULL, Atom.INT))


@pytest.mark.fast
def test_an_api_type_with_an_empty_union_inside_a_union_is_judged_as_the_compiler_does() -> None:
    """The eager API reads a type as the compiler does, where a union that holds nothing adds nothing: `[[], 'File']`
    is `File`, which cannot go where `string` is declared."""
    from sophios.api.python.workflow import _python_api_types_match
    assert not _python_api_types_match('string', [[], 'File'])
    assert not _python_api_types_match('string', ['File'])
    assert assignable(read_type([[], 'File']), Atom.STRING) is Verdict.NO


@pytest.mark.fast
def test_an_api_stream_type_is_the_file_the_compiler_reads_it_as() -> None:
    """`stdout` is a `File` to the eager API as to the compiler, so it is not a `Directory`."""
    from sophios.api.python.workflow import _python_api_types_match
    assert not _python_api_types_match('Directory', 'stdout')
    assert _python_api_types_match('File', 'stdout')


@pytest.mark.fast
def test_a_cwl_record_and_enum_are_nodes_and_what_they_wrote_beyond_is_unread() -> None:
    """A record holds its fields in the order declared, an enum its symbols; a key of either, a field's other keys and
    a shape no node holds are unread items at the place they were written."""
    record, unread = read_typed({'type': 'record', 'name': 'r', 'fields': [{'name': 'a', 'type': 'int', 'doc': 'd'}]})
    assert record == CwlRecord((('a', Name.INT),))
    assert of_cwl(record) == Record((('a', Atom.INT),))
    assert [(item.path, item.key, item.value) for item in unread] == [((), 'name', 'r'), (('fields', 'a'), 'doc', 'd')]
    assert read_typed({'type': 'enum', 'symbols': ['a', 'b']}) == (CwlEnum(('a', 'b')), ())
    assert read_typed({'type': 'map'}) == (Other(), (Unread((), None, {'type': 'map'}),))
    assert read_typed(None) == (Other(), ())
    assert read_typed('example.org#Thing') == (Other('example.org#Thing'), ())


@pytest.mark.fast
@pytest.mark.parametrize(('written', 'scattered'), [
    ('int', 'int[]'), ('long', 'long[]'), ('double', 'double[]'), ('boolean', 'boolean[]'),
    ('int?', {'type': 'array', 'items': ['null', 'int']}),
    ('long[]', {'type': 'array', 'items': {'type': 'array', 'items': 'long'}}),
])
def test_a_cwl_port_writes_back_the_width_it_was_read_with(written: str, scattered: Any) -> None:
    """A port read as CWL writes its own spelling back, its width included, inside the layers a scatter adds."""
    declaration = port_declaration({'type': written}, output=False, promoted=True)
    identity = PortId(StepId(Namespace(), 1, 's'), Direction.INPUT, AuthoredName('p'))
    port = Port(identity, declaration.type, declaration)
    assert port_type(declaration) == written
    assert port_type(boundary_declaration(port, 1)) == scattered


@pytest.mark.fast
@pytest.mark.parametrize(('given', 'taken', 'crossed'), [
    ('int', 'long', True), ('double?', 'float', True), ('int', 'long?', True), ('int', 'long[]', True),
    ('int[]', 'long[]', True), ('int?', 'long?', True), (['int', 'string'], 'long', True), ('int', 'string', True),
    ('int', ['int', 'float'], False), (['int', 'string'], ['long', 'string'], False), ('int', 'int', False),
    ('float[]?', 'Any[]', False), ('null', 'long?', False),
])
def test_an_edge_crosses_widths_only_where_no_member_meets_one_of_its_own(given: Any, taken: Any,
                                                                          crossed: bool) -> None:
    """cwltool connects a union where a member of the source but `null` meets a member of the sink, so only an edge
    with no such pair crosses widths, at any depth a scatter adds."""
    def declared(written: Any) -> Any:
        return port_declaration({'type': written}, output=False, promoted=True)

    assert crosses_width(declared(given), declared(taken)) is crossed
