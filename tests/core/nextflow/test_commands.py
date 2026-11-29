"""The Nextflow back door lowers a tool's command line, streams, staging and values only where its task runs as cwltool
runs the tool; any other shape it refuses at compile time with a code: `nf-s061` where cwltool refuses it too,
`nf-s060` where the target does not lower it, `nf-s015` and `nf-s017` for a value it would write otherwise."""
import math
from typing import Any

import pytest
from hypothesis import assume, given, strategies as st

from sophios.compiler import resolved_view
from sophios.ir.backdoor import AppliedView, apply
from sophios.ir.refusals import NotLowered
from sophios.ir.resolved import bind
from sophios.lang.values import read_value
from sophios.nextflow.backdoor import NEXTFLOW
from sophios.nextflow.backdoor.pieces import Gpus, Resources

from ..budgets import COMPILED
from .testkit import compiled_case

_FILE = {'class': 'File', 'path': '/data/in.txt'}
_DIRECTORY = {'class': 'Directory', 'path': '/data/folder'}
#: A value of each input type the cases draw.
_VALUES: dict[str, Any] = {
    'string': 'a', 'int': 1, 'long': 2, 'boolean': True, 'float': 0.5, 'double': 1.5, 'string[]': ['a'],
    'int[]': [1], 'File': _FILE, 'Directory': _DIRECTORY, 'File[]': [_FILE]}
#: Where a tool takes text: an argument, a stream, a glob, a variable, an entry's name and an entry's text.
_PLACES = st.sampled_from(['argument', 'stdout', 'stderr', 'glob', 'variable', 'entry name', 'entry'])


def _codes(tool: dict[str, Any], values: dict[str, Any]) -> set[str]:
    """The codes the Nextflow back door refuses the one-step case of `tool` by, each with a fix; none when it lowers."""
    view = bind(resolved_view(compiled_case({'tool': tool, 'out': [], 'job': values})), values=read_value(values))
    applied = apply(view, NEXTFLOW)
    if not isinstance(applied, NotLowered):
        return set()
    assert all(diagnostic.fix for diagnostic in applied.diagnostics)
    return {str(diagnostic.code) for diagnostic in applied.diagnostics}


def _placed(place: str, text: str, inputs: dict[str, Any]) -> dict[str, Any]:
    """A tool with `inputs` and a File input `f`, and `text` where `place` takes it."""
    tool: dict[str, Any] = {'id': 'T', 'inputs': {'f': {'type': 'File'}, **inputs}, 'outputs': {}}
    match place:
        case 'argument':
            tool['arguments'] = [text]
        case 'stdout' | 'stderr':
            tool[place] = text
        case 'glob':
            tool['outputs'] = {'o': {'type': 'File', 'outputBinding': {'glob': text}}}
        case 'variable':
            tool['requirements'] = {'EnvVarRequirement': {'envDef': {'X': text}}}
        case 'entry name':
            tool['requirements'] = {'InitialWorkDirRequirement': {'listing': [
                {'entry': '$(inputs.f)', 'entryname': text}]}}
        case 'entry':
            tool['requirements'] = {'InitialWorkDirRequirement': {'listing': [{'entryname': 'x.txt', 'entry': text}]}}
    return tool


@pytest.mark.fast
@COMPILED
@given(_PLACES, st.sampled_from(['string', 'int', 'boolean', 'float', 'string[]', 'int[]']),
       st.sampled_from(['path', 'basename']), st.sampled_from(['', '.txt']))
def test_the_path_or_basename_of_a_value_that_is_no_file_is_refused(place: str, kind: str, part: str,
                                                                    suffix: str) -> None:
    """Wherever a tool takes text, `.path` or `.basename` of an input that is no File or Directory is refused, as
    cwltool refuses it."""
    tool = _placed(place, f'$(inputs.v.{part}){suffix}', {'v': {'type': kind}})
    assert _codes(tool, {'f': _FILE, 'v': _VALUES[kind]}) == {'nf-s061'}


@pytest.mark.fast
@COMPILED
@given(st.sampled_from(['stdout', 'stderr', 'glob', 'variable', 'entry name']),
       st.sampled_from(['int', 'long', 'boolean', 'float', 'double']))
def test_a_number_or_boolean_where_cwl_takes_a_string_is_refused(place: str, kind: str) -> None:
    """A stream, a glob, an entry name or a variable that is a whole reference to a number or a boolean is refused, as
    cwltool refuses it."""
    tool = _placed(place, '$(inputs.n)', {'n': {'type': kind}})
    assert _codes(tool, {'f': _FILE, 'n': _VALUES[kind]}) == {'nf-s061'}


@pytest.mark.fast
@COMPILED
@given(_PLACES, st.sampled_from(['File', 'Directory', 'string[]', 'int[]', 'File[]']))
def test_a_value_cwl_writes_as_json_inside_text_is_refused(place: str, kind: str) -> None:
    """Inside text, a File, a Directory or a list, which CWL writes as its JSON, is refused."""
    tool = _placed(place, 'x=$(inputs.v)', {'v': {'type': kind}})
    assert _codes(tool, {'f': _FILE, 'v': _VALUES[kind]}) == {'nf-s060'}


#: Names a task makes, and the code each is refused by: outside the task directory or absolute, `nf-s061`; in a
#: folder or among the pipeline's own names, `nf-s060`; none for a name the task makes as cwltool does.
_NAMES = [('/data/x.txt', 'nf-s061'), ('../x.txt', 'nf-s061'), ('a/../../x.txt', 'nf-s061'), ('.', 'nf-s061'),
          ('$(inputs.f.path)', 'nf-s061'), ('$(inputs.f.path).log', 'nf-s061'), ('a/x.txt', 'nf-s060'),
          ('./a/x.txt', 'nf-s060'), ('.sophios_f', 'nf-s060'), ('.sophios-entrypoint', 'nf-s060'),
          ('x.txt', None), ('./x.txt', None), ('$(inputs.f.basename).log', None)]


@pytest.mark.fast
@COMPILED
@given(st.sampled_from(['stdout', 'stderr', 'entry name', 'written entry']), st.sampled_from(_NAMES))
def test_a_name_the_task_makes_is_one_of_its_own_in_its_directory(place: str, named: tuple[str, str | None]) -> None:
    """A stream or an entry named outside the task directory, by an input's path, in a folder, or as the pipeline
    names its own files, is refused by the code its kind states; any other is lowered."""
    name, code = named
    if place == 'written entry':
        listing = [{'entryname': name, 'entry': 'hi'}]
        tool: dict[str, Any] = {'id': 'T', 'inputs': {'f': {'type': 'File'}}, 'outputs': {},
                                'requirements': {'InitialWorkDirRequirement': {'listing': listing}}}
    else:
        tool = _placed(place, name, {})
    assert _codes(tool, {'f': _FILE}) == ({code} if code else set())


_MAYBE_BOOLEANS = {'type': 'array', 'items': ['null', 'boolean']}
_STRING_LISTS = {'type': 'array', 'items': {'type': 'array', 'items': 'string'}}
_FILE_LISTS = {'type': 'array', 'items': {'type': 'array', 'items': 'File'}}
#: Inputs, and arguments, that a command line would take otherwise than cwltool, with the code each is refused by.
_BOUND = [
    ({'v': {'type': 'boolean[]', 'inputBinding': {'prefix': '-x'}}}, [], {'v': [True]}, 'nf-s060'),
    ({'v': {'type': _MAYBE_BOOLEANS, 'inputBinding': {}}}, [], {'v': [True]}, 'nf-s060'),
    ({'v': {'type': _STRING_LISTS, 'inputBinding': {}}}, [], {'v': [['a']]}, 'nf-s060'),
    ({'v': {'type': _FILE_LISTS}}, [], {'v': [[]]}, 'nf-s060'),
    ({'v': {'type': 'Any', 'inputBinding': {}}}, [], {'v': 'a'}, 'nf-s060'),
    ({'v': {'type': {'type': 'record', 'fields': {'a': {'type': 'string', 'inputBinding': {'position': 1}}}}}},
     [], {'v': {'a': 'x'}}, 'nf-s060'),
    ({'v': {'type': 'string[]?', 'inputBinding': {'valueFrom': 'lit'}}}, [], {'v': ['a']}, 'nf-s060'),
    ({'v': {'type': 'string', 'inputBinding': {'separate': False}}}, [], {'v': 'a'}, 'nf-s061'),
    ({}, [{'valueFrom': 'a', 'separate': False}], {}, 'nf-s061'),
]


@pytest.mark.fast
@pytest.mark.parametrize('inputs, arguments, values, code', _BOUND)
def test_a_binding_cwltool_writes_otherwise_is_refused(inputs: dict[str, Any], arguments: list[Any],
                                                       values: dict[str, Any], code: str) -> None:
    """A list of booleans, lists or optional items, an `Any` or a record input, a valueFrom of an optional list, and
    `separate: false` with no prefix are each refused by their code."""
    assert _codes({'id': 'T', 'inputs': inputs, 'arguments': arguments, 'outputs': {}}, values) == {code}


_WRITABLE = {'entry': '$(inputs.f)', 'writable': True}


@pytest.mark.fast
@pytest.mark.parametrize('stdin, staged, code', [
    ('$(inputs.f.path)', None, None), ('$(inputs.f.path)', '$(inputs.f)', None), ('$(inputs.f)', None, 'nf-s061'),
    ('$(inputs.f.basename)', '$(inputs.f)', 'nf-s061'), ('in.txt', '$(inputs.f)', 'nf-s061'),
    ('$(inputs.f.path).gz', None, 'nf-s061'), ('$(inputs.f.path)', _WRITABLE, 'nf-s060')])
def test_stdin_is_the_path_of_a_file_input(stdin: str, staged: Any, code: str | None) -> None:
    """`stdin` is the path of a File input, staged as an entry or not; one staged writable is refused, as cwltool gives
    the command the input and the pipeline its copy, and so is other text."""
    tool: dict[str, Any] = {'id': 'T', 'inputs': {'f': {'type': 'File'}}, 'outputs': {}, 'stdin': stdin}
    if staged is not None:
        tool['requirements'] = {'InitialWorkDirRequirement': {'listing': [staged]}}
    assert _codes(tool, {'f': _FILE}) == ({code} if code else set())


@pytest.mark.fast
@COMPILED
@given(st.sampled_from(['argument', 'bound', 'stdin', 'stdout', 'stderr', 'glob', 'variable', 'entry name', 'entry']))
def test_an_input_staged_under_a_name_of_its_own_is_read_nowhere(place: str) -> None:
    """Text, or a binding, that reads an input an entry stages under a name of its own is refused: cwltool reads the
    input's own name in the listing, which it evaluates before it stages, and the staged one elsewhere."""
    text = '$(inputs.f.path)' if place in ('argument', 'stdin') else '$(inputs.f.basename)'
    listing: list[Any] = [{'entry': '$(inputs.f)', 'entryname': 'renamed.txt'}]
    tool = _placed(place, text, {})
    match place:
        case 'bound':
            tool['inputs']['f']['inputBinding'] = {}
        case 'stdin':
            tool['stdin'] = text
        case 'entry name':
            listing.append({'entryname': text, 'entry': 'hi'})
        case 'entry':
            listing.append({'entryname': 'x.txt', 'entry': text})
    tool['requirements'] = {**tool.get('requirements', {}), 'InitialWorkDirRequirement': {'listing': listing}}
    assert _codes(tool, {'f': _FILE}) == {'nf-s060'}


@pytest.mark.fast
@pytest.mark.parametrize('place', ['variable', 'entry'])
def test_text_holding_an_inputs_path_is_refused(place: str) -> None:
    """A variable or an entry's text holding a File input's path is refused: the pipeline gives it relative to the
    task directory, and cwltool absolute."""
    assert _codes(_placed(place, 'at $(inputs.f.path)', {}), {'f': _FILE}) == {'nf-s060'}


_SAME = {'class': 'File', 'basename': 'same.txt', 'contents': 'x'}


@pytest.mark.fast
@pytest.mark.parametrize('listing, code', [
    ([{'entry': '$(inputs.f)', 'entryname': 'one.txt'}, {'entry': '$(inputs.f)', 'entryname': 'two.txt'}], 'nf-s060'),
    ([_SAME, _SAME], 'nf-s061'),
    ([{'entry': '$(inputs.f)', 'entryname': 'same.txt'}, {'entry': '$(inputs.g)', 'entryname': './same.txt'}],
     'nf-s061')])
def test_entries_cwltool_stages_otherwise_are_refused(listing: list[Any], code: str) -> None:
    """One input staged under two names is refused, as cwltool stages only the first; two entries under one literal
    name are refused, as cwltool refuses them."""
    tool = {'id': 'T', 'inputs': {'f': {'type': 'File'}, 'g': {'type': 'File'}}, 'outputs': {},
            'requirements': {'InitialWorkDirRequirement': {'listing': listing}}}
    assert _codes(tool, {'f': _FILE, 'g': _FILE}) == {code}


@pytest.mark.fast
@pytest.mark.parametrize('part, code', [
    ({'baseCommand': ['printf', 'x\x00y']}, 'nf-s060'),
    ({'inputs': {'s': {'type': 'string', 'inputBinding': {'prefix': '-p\x00q'}}}}, 'nf-s060'),
    ({'requirements': {'InitialWorkDirRequirement': {'listing': [{**_SAME, 'contents': 'a\x00b'}]}}}, 'nf-s060'),
    ({'requirements': {'InitialWorkDirRequirement': {'listing': [{**_SAME, 'basename': 'a\x00b.txt'}]}}}, 'nf-s060'),
    ({'baseCommand': ''}, 'nf-s061')])
def test_literal_text_the_task_cannot_run_as_written_is_refused(part: dict[str, Any], code: str) -> None:
    """A NUL byte in a base command, a prefix or a written file's name or text, which the task's script cannot hold,
    and an empty base command, which cwltool refuses, are refused."""
    tool = {'id': 'T', 'inputs': {}, 'outputs': {}, **part}
    assert _codes(tool, {'s': 'S'} if 'inputs' in part else {}) == {code}


@pytest.mark.fast
@COMPILED
@given(st.floats(allow_nan=False, allow_infinity=False), st.booleans())
def test_a_float_is_refused_unless_the_pipeline_writes_it_as_cwltool_does(value: float, default: bool) -> None:
    """A float bound on the command line, as a workflow input's value or a tool input's default, is lowered when its
    Python text has no exponent; otherwise it is refused, as cwltool writes it with none."""
    port: dict[str, Any] = {'type': 'double', 'inputBinding': {'position': 1}}
    if default:
        port = {**port, 'type': 'double?', 'default': value}
    tool = {'id': 'T', 'inputs': {'x': port}, 'outputs': {}}
    refused = {'nf-s017' if default else 'nf-s015'} if 'e' in repr(value) else set()
    assert _codes(tool, {} if default else {'x': value}) == refused


_GLOBBED = {'name': {'type': 'string?'}}
#: Parts of a tool the pipeline would run otherwise than cwltool, each with the code it is refused by.
_PARTS = [
    ({'requirements': {'NetworkAccess': {'networkAccess': False}}}, 'nf-s060'),
    ({'requirements': {'DockerRequirement': {'dockerPull': 'debian', 'dockerImageId': 'ubuntu'}}}, 'nf-s060'),
    ({'inputs': _GLOBBED, 'outputs': {'o': {'type': 'File?', 'outputBinding': {'glob': '$(inputs.name)'}}}}, 'nf-s060'),
    ({'outputs': {'o': {'type': 'Directory', 'outputBinding': {'glob': './'}}}}, 'nf-s060'),
    ({'outputs': {'o': {'type': 'File', 'outputBinding': {'glob': 'o.txt', 'loadContents': True}}}}, 'nf-s060'),
    ({'outputs': {'o': {'type': 'File', 'outputBinding': {'glob': 'o.txt', 'loadContents': True,
                                                          'outputEval': '$(self[0])'}}}}, 'nf-s060'),
    ({'outputs': {'o': {'type': 'File[]?', 'outputBinding': {'glob': '*.txt'}}}}, 'nf-s060'),
    ({'requirements': {'ShellCommandRequirement': {}, 'DockerRequirement': {'dockerPull': 'debian'}},
      'baseCommand': 'echo'}, 'nf-s060'),
]


@pytest.mark.fast
@pytest.mark.parametrize('part, code', _PARTS)
def test_a_tool_part_the_pipeline_runs_otherwise_is_refused(part: dict[str, Any], code: str) -> None:
    """A denied network, an image named two ways, a glob of the task directory or of an optional input whole,
    `loadContents` on a File output, an optional list output, whose none cwltool gives as null, and a shell command
    in a container, whose ENTRYPOINT cwltool gives it quoted otherwise, are each refused by their code."""
    assert _codes({'id': 'T', 'inputs': {}, 'outputs': {}, **part}, {}) == {code}


#: How an output takes files of its glob: as they are, a list of them, the first, or the first one's text.
_TAKES: dict[str, dict[str, Any]] = {
    'one': {'type': 'File'}, 'list': {'type': 'File[]'}, 'first': {'type': 'File', 'outputEval': '$(self[0])'},
    'text': {'type': 'string', 'loadContents': True, 'outputEval': '$(self[0].contents)'}}
#: Globs, and the code each is refused by where an output takes several files or the first: through a `.` or `..`
#: segment or a trailing `/`, a folder that is a pattern, a pattern in a folder with a hidden part, or among the task
#: directory's own files, which a glob starting with a dot or a value may match, `nf-s060`; absolute, for any output,
#: `nf-s061`.
_COLLECTED = [('./*.txt', 'nf-s060'), ('sub/../*.txt', 'nf-s060'), ('*/', 'nf-s060'), ('.*', 'nf-s060'),
              ('.c*', 'nf-s060'), ('.[ce]*', 'nf-s060'), ('.s?', 'nf-s060'), ('.command.s*', 'nf-s060'),
              ('.command.sh', 'nf-s060'), ('$(inputs.p)*', 'nf-s060'), ('$(inputs.p).txt', 'nf-s060'),
              ('**/*.txt', 'nf-s060'), ('*/x.txt', 'nf-s060'), ('$(inputs.p)/x.txt', 'nf-s060'),
              ('sub/.h*', 'nf-s060'), ('.d/*', 'nf-s060'), ('sub/$(inputs.p)', 'nf-s060'),
              ('/etc/host*', 'nf-s061'), ('/etc/hosts', 'nf-s061'), ('.h*', None), ('*.txt', None),
              ('sub/*.txt', None), ('.d/x.txt', None), ('.cfg', None), ('x_$(inputs.p)', None)]


@pytest.mark.fast
@COMPILED
@given(st.sampled_from(sorted(_TAKES)), st.sampled_from(_COLLECTED))
def test_a_glob_that_would_collect_other_files_than_cwltools_is_refused(take: str,
                                                                        globbed: tuple[str, str | None]) -> None:
    """An absolute glob is refused, as cwltool refuses it; one an output takes several files or the first of that
    the pipeline would match otherwise than cwltool is refused; any other is lowered."""
    glob, code = globbed
    port = {key: value for key, value in _TAKES[take].items() if key == 'type'}
    binding = {key: value for key, value in _TAKES[take].items() if key != 'type'}
    tool = {'id': 'T', 'inputs': {'p': {'type': 'string'}}, 'outputs': {
        'o': {**port, 'outputBinding': {'glob': glob, **binding}}}}
    if take == 'one' and code != 'nf-s061':
        code = None
    assert _codes(tool, {'p': 'v'}) == ({code} if code else set())


_COUNTS = st.none() | st.integers(1, 4) | st.sampled_from([0.5, 2.5, '$(inputs.n)'])


@pytest.mark.fast
@COMPILED
@given(st.sampled_from(['ResourceRequirement', 'cwltool:CUDARequirement']), _COUNTS, _COUNTS)
def test_a_resource_is_its_minimum_else_its_maximum(name: str, minimum: Any, maximum: Any) -> None:
    """Cores and GPUs are the minimum asked for, else the maximum, rounded up; an expression in either is refused,
    and a minimum above the maximum, as cwltool refuses it."""
    field = 'cores'
    written: dict[str, Any] = {}
    if name == 'cwltool:CUDARequirement':
        assume(not isinstance(minimum, float) and not isinstance(maximum, float))  # a device count is whole
        field = 'cudaDeviceCount'
        written = {'cudaVersionMin': '11.0', 'cudaComputeCapability': '7.0'}
    written |= {f'{field}{end}': value for end, value in (('Min', minimum), ('Max', maximum)) if value is not None}
    tool = {'id': 'T', 'inputs': {'n': {'type': 'int'}}, 'outputs': {}, 'requirements': {name: written}}
    values = {'n': 1}
    if isinstance(minimum, str) or isinstance(maximum, str):
        assert _codes(tool, values) == {'nf-s056'}
        return
    if minimum is not None and maximum is not None and minimum > maximum:
        assert _codes(tool, values) == {'nf-s060'}
        return
    view = bind(resolved_view(compiled_case({'tool': tool, 'out': [], 'job': values})), values=read_value(values))
    applied = apply(view, NEXTFLOW)
    assert isinstance(applied, AppliedView), applied
    pieces = [piece for found in applied.pieces.values() for piece in found if isinstance(piece, (Resources, Gpus))]
    taken = minimum if minimum is not None else maximum
    if isinstance(pieces[0], Gpus):
        assert pieces[0].count == (1 if taken is None else math.ceil(taken))
    else:
        assert pieces[0].cpus == (None if taken is None else math.ceil(taken))
