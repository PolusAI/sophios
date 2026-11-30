"""Generators for Sophios source text, shared so parser, renderer and schema properties quantify over one language; each
alphabet was widened after a finding, so narrowing one narrows every property downstream."""
import json
from calendar import monthrange
from collections.abc import Callable
from functools import cache, reduce
from typing import Any, Final

import yaml
from hypothesis import example, strategies as st
from hypothesis.strategies import SearchStrategy

from sophios.ir.policy import RunPolicy
from sophios.ir.resolved import (
    Condition, Entry, InputRef, ResolvedStep, ResolvedWorkflow, Scatter, StepInput, WorkflowInput, WorkflowOutput,
)
from sophios.lang import Grammar
from sophios.lang.needs import Inherited
from sophios.lang.tools import ToolNode
from sophios.lang.types import (
    Atom, Bag, Directory, Enum, File, List, Map, PortDeclaration, Record, ScatterMethod, Type, Union, Unknown, optional,
)
from sophios.lang.sealed import ForeignItem, ForeignKind, Sealed
from sophios.wic_types import Tool


def pinned(*examples: Any) -> Callable[[Any], Any]:
    """Each of `examples` as an `@example` of the property it decorates: a table too long for a decorator a case."""
    return lambda test: reduce(lambda done, case: example(case)(done), examples, test)


identifiers = st.text('abcdefghijklmnopqrstuvwxyz_', min_size=1, max_size=8)
#: Scalar payloads as YAML source text, including what a [a-z_] alphabet never produces: ambiguous quoted strings,
#: exponent floats, specials, null, dates; four round-trip defects traced to that blind spot.
scalar_payload_texts = st.sampled_from([
    'x', '0', '-3', '1.5', '1.0e+300', '.inf', '.nan',
    'true', 'false', 'null', 'on', '2020-01-01',
    "'0'", "'true'", "'null'", "'on'", "''", "'a b'",
    # Spellings YAML normalises away: only they tell transcribing the source text from reconstructing the value.
    '0777', '1.50', 'yes', '0x1f', '1:30', '+5', '00',
])

#: Construct leaves allowed inside an `!ii` payload; an edge definition is legal on an `out:` entry only (wic019
#: elsewhere), so neither spelling is here.
construct_payload_texts = st.sampled_from(['!* e', '!cwl a/b', '{wic_alias: n}'])

#: Recursive payload text over the closed Value union: scalars, nested constructs, flow collections of both.
_payload_collections = st.recursive(
    st.one_of(scalar_payload_texts, construct_payload_texts),
    lambda children: st.one_of(
        st.lists(children, min_size=0, max_size=3).map(lambda xs: '[' + ', '.join(xs) + ']'),
        st.lists(children, min_size=1, max_size=3).map(
            lambda xs: '{' + ', '.join(f'k{i}: {x}' for i, x in enumerate(xs)) + '}'),
    ),
    max_leaves=6,
).filter(lambda s: s.startswith(('[', '{')))

#: A tagged `!ii` payload: a scalar or a collection, never a bare construct (two tags on one node is not YAML).
opaque_payload_texts = st.one_of(scalar_payload_texts, _payload_collections)

#: Desugared payloads can also carry a construct directly: `{wic_inline_input: !* e}` is well-formed.
desugared_payload_texts = st.one_of(opaque_payload_texts, construct_payload_texts)


@st.composite
def input_lines(draw: st.DrawFn, name: str | None = None, indent: str = '      ') -> str:
    """One `in:` binding in any admitted form, tagged as people write it and desugared as tooling emits it."""
    name = draw(identifiers) if name is None else name
    # No 'anchor' form: `!&` is legal only on an `out:` entry, where `_out_lines` generates both spellings.
    form = draw(st.sampled_from(['ii', 'alias', 'cwl', 'bare',
                                 'ii_desugared', 'alias_desugared', 'cwl_desugared']))
    match form:
        case 'ii':
            return f'{indent}{name}: !ii {draw(opaque_payload_texts)}'
        case 'alias':
            return f'{indent}{name}: !* {draw(identifiers)}'
        case 'cwl':
            return f'{indent}{name}: !cwl {draw(identifiers)}/{draw(identifiers)}'
        case 'ii_desugared':
            return f'{indent}{name}: {{wic_inline_input: {draw(desugared_payload_texts)}}}'
        case 'alias_desugared':
            return f'{indent}{name}: {{wic_alias: {draw(identifiers)}}}'
        case 'cwl_desugared':
            return f'{indent}{name}: {{wic_raw_cwl: {draw(identifiers)}/{draw(identifiers)}}}'
        case _:
            return f'{indent}{name}: {draw(identifiers)}'


#: Output names as source text, including the empty one: `out: ['']` parses, so a schema rejecting it went unnoticed.
output_name_texts = st.one_of(identifiers, st.just("''"))


@st.composite
def _out_lines(draw: st.DrawFn, indent: str) -> list[str]:
    """An `out:` block: bare names and `!&`-bound names, in both spellings."""
    lines = [f'{indent}out:']
    for _ in range(draw(st.integers(min_value=1, max_value=2))):
        name = draw(output_name_texts)
        match draw(st.sampled_from(['bare', 'edge', 'edge_desugared'])):
            case 'bare':
                lines.append(f'{indent}- {name}')
            case 'edge':
                lines.append(f'{indent}- {name}: !& {draw(identifiers)}')
            case _:
                lines.append(f'{indent}- {name}: {{wic_anchor: {draw(identifiers)}}}')
    return lines


@st.composite
def documents(draw: st.DrawFn) -> str:
    """A syntactically well-formed document: both step forms, every input spelling, `out:` blocks and nested sidecars,
    since a generator without one leaves it invisible to every property it feeds."""
    lines = ['steps:']
    sequence_form = draw(st.booleans())
    names = draw(st.lists(identifiers, min_size=1, max_size=4, unique=True))
    for step in names:
        if sequence_form:
            lines.append(f'- id: {step}')
            body_indent = '  '
        else:
            lines.append(f'  {step}:')
            body_indent = '    '
        lines.append(f'{body_indent}in:')
        # Unique: binding an input twice is wic010.
        for name in draw(st.lists(identifiers, min_size=1, max_size=3, unique=True)):
            lines.append(draw(input_lines(name, indent=body_indent + '  ')))
        if draw(st.booleans()):
            lines.extend(draw(_out_lines(body_indent)))
    if draw(st.booleans()):
        # Quoted: a label is a string, and `null`, `no` or `on` would load as something else.
        lines += ['wic:', '  graphviz:', f"    label: '{draw(identifiers)}'"]
        if draw(st.booleans()):
            # A nested sidecar: the (index, name) key wraps a wic: block.
            lines += ['  steps:', f'    (1, {names[0]}):', '      wic:',
                      '        steps:', f'          (1, {draw(identifiers)}):',
                      '            graphviz:', f"              label: '{draw(identifiers)}'"]
    return '\n'.join(lines) + '\n'


@st.composite
def tools(draw: st.DrawFn) -> str:
    """A well-formed tool: a command as a line or as a list, or a script; inputs as types or as CWL ports, named as
    CWL names them; an output as a stream, a pattern or a port; a container, what it needs, and CWL kept beside."""
    names = draw(st.lists(st.sampled_from(['v', 'in-file', 'in.file', '1st', 'x_1']), min_size=1, max_size=3,
                          unique=True))
    words = [draw(identifiers), *(word for name in names for word in (
        *draw(st.sampled_from([[], ['-n'], ["'-v'"], ["'a b'"], ['{{x}}']])), f'{{{name}}}'))]
    script = draw(st.booleans()) and all(name.isidentifier() for name in names)
    lines = ['script: |', '  echo "$v" {x} | wc', '  cat'] if script else [
        'command: ' + (str([word.strip("'") for word in words if word != "'-v'"]) if draw(st.booleans())
                       else ' '.join(words)), 'arguments: [last]']
    lines.append('inputs:')
    for index, name in enumerate(names):  # the first names the output `named`, which an array cannot
        kind = draw(st.sampled_from(['string', '{type: array, items: string}'])) if index else 'string'
        lines += [f'  {name}: string' if kind == 'string' else f'  {name}: {{type: {kind}}}'] if (
            script or draw(st.booleans())) else [f'  {name}:', f'    type: {kind}', '    doc: d']
    out = draw(st.sampled_from(['stdout', '"*.txt"', '{type: File, outputBinding: {glob: x}}']))
    lines += ['outputs:', f'  out: {out}', f'  named: {{from: "{{{names[0]}}}.txt", doc: d}}']
    lines += draw(st.sampled_from([[], ['docker: debian:bookworm-slim'], ['needs: {cores: 2, ram: 4G}', 'label: x'],
                                   ['wic: {lang_version: 0.2.0}']]))
    return '\n'.join(lines) + '\n'


@st.composite
def scalar_spellings(draw: st.DrawFn) -> tuple[str, str | None]:
    """A scalar as YAML text, and the tag YAML resolves it to but cannot construct (None where YAML reads it): integers
    in each 1.1 base, floats, booleans, nulls, dates with month 0-14 and day 0-40, `0x_`, `0b_`. Quoted, it is text."""
    n, year, month, day = (draw(st.integers(-2**70, 2**70)), draw(st.integers(1, 9999)), draw(st.integers(0, 14)),
                           draw(st.integers(0, 40)))
    text, tag = draw(st.sampled_from([
        (str(n), None), (f'{n:+_}', None), (hex(n), None), (bin(n), None), (f'0{abs(n):o}', None),
        (f'{abs(n) // 60}:{abs(n) % 60:02}', None), (repr(draw(st.floats())), None), (draw(scalar_payload_texts), None),
        (draw(st.sampled_from(['Yes', 'NO', 'Off', '~', 'Null', '.NaN', '-.Inf', '1.', '1e3'])), None),
        (f'{year:04}-{month:02}-{day:02}', None if 0 < month < 13 and 0 < day <= monthrange(year, month)[1]
         else 'timestamp'), (draw(st.sampled_from(['0x_', '0b_'])), 'int')]))
    quote = draw(st.sampled_from(['', "'", '"']))
    return {'': (text, tag), "'": ("'" + text.replace("'", "''") + "'", None), '"': (json.dumps(text), None)}[quote]


#: A well-formed value for every `wic:` key, as flow YAML. Keyed by the
#: declaration, so a key added there without a row here fails the lookup.
WIC_VALUES: Final = {
    'graphviz': '{label: x, style: dashed, ranksame: ["(1, s)"]}', 'implementations': '{}',
    'driver': 'slurm', 'inlineable': 'true', 'scatterMethod': 'dotproduct', 'in': '{}',
    'scatter': '[x]', 'inference': '{}', 'implementation': 'x', 'default_implementation': 'x',
    'version': 'x', 'lang_version': 'x', 'namespace': 'x',
}

#: What `shapes()` writes where the language reads a name: strings only.
_SHAPE_NAMES = st.sampled_from(['s', 'in', 'out', 'id', '', 'a.wic', 'x y'])
_SHAPE_SCALARS = st.one_of(st.none(), st.booleans(), st.integers(-1, 2), st.sampled_from(['', 'x', '(1, s)', 'slurm']))
#: Any tag-free value. No key is `id` or `out`, so a value drawn where steps go holds no name of another type.
_ANY = st.recursive(_SHAPE_SCALARS, lambda inner: st.lists(inner, max_size=2) | st.dictionaries(
    st.sampled_from(['s', 'in', '', 'a.wic', 'x y']), inner, max_size=2), max_leaves=4)


def _or_any(shape: SearchStrategy[Any]) -> SearchStrategy[Any]:
    """The shape the language gives a place, or, a third of the time, any value."""
    return st.one_of(shape, shape, _ANY)


#: A port of a tool, as a CWL port that is of its shape or is not, and as a type, a line or another value.
_PORT = st.sampled_from([{'type': 'int'}, {'from': 'x'}, {'from': 3}, {'type': 'int', 'inputBinding': 3}])
_PORTS = _PORT | st.sampled_from(['string', ['File'], 'stdout']) | _SHAPE_SCALARS
#: A tool's own keys, each with its shape or another; an inline `run:` body draws them too.
_KEYS = st.fixed_dictionaries({}, optional={
    'command': _or_any(st.sampled_from(['echo', ['echo', 'x'], 'echo {a} | {'])), 'script': _or_any(st.just('echo')),
    'inputs': st.dictionaries(_SHAPE_NAMES, _PORTS, max_size=2) | _SHAPE_SCALARS,
    'outputs': st.dictionaries(_SHAPE_NAMES, _PORTS, max_size=2) | _SHAPE_SCALARS,
    'docker': _or_any(st.sampled_from(['a:1', 'a:1\n', 'a b'])), 'baseCommand': _ANY,
    'needs': _or_any(st.fixed_dictionaries({}, optional={
        'cores': _ANY | st.sampled_from([2, 0, '$(1)']), 'ram': _ANY | st.sampled_from(['4G', '0G', '064G', '4G\n']),
        'gpus': _ANY}))})
#: Its ports in CWL's list form, each named by an `id:` or not, are drawn where the mapping says what runs: in a
#: workflow the schema leaves a list of ports open, and the parser reports an entry of one that has no name.
_LISTED = st.lists(_PORTS | st.builds(lambda name, port: {'id': name, **port},
                                      _SHAPE_NAMES | st.sampled_from(['f#', 3]), _PORT), max_size=2)
_TOOL = _KEYS | st.builds(lambda tool, inputs, outputs: {'command': 'echo', **tool, 'inputs': inputs,
                                                         'outputs': outputs}, _KEYS, _LISTED, _LISTED)

#: A step body: `in:` values are any value or a construct, and an `out:` entry a name, a list or one `!&`.
_BODY = st.fixed_dictionaries({}, optional={
    'in': _or_any(st.dictionaries(_SHAPE_NAMES, _ANY | st.sampled_from(sorted(Grammar.DESUGARED_KEYS)).map(
        lambda key: {key: 'x'}) | st.just({'wic_raw_cwl': {'source': 'x'}}), max_size=2)),
    'out': _SHAPE_SCALARS | st.dictionaries(_SHAPE_NAMES, _ANY, max_size=1) | st.lists(
        _SHAPE_NAMES | st.lists(_SHAPE_NAMES, max_size=1) | st.dictionaries(
            _SHAPE_NAMES, st.just({'wic_anchor': 'e'}), max_size=1), max_size=2),
    'run': _ANY | _TOOL, 'label': _ANY})
_IDS = _SHAPE_NAMES | st.lists(_SHAPE_NAMES, max_size=1) | st.dictionaries(_SHAPE_NAMES, _ANY, max_size=1)
_STEPS = _or_any(st.dictionaries(_SHAPE_NAMES, _or_any(_BODY), max_size=2) | st.lists(
    st.builds(lambda name, body: {'id': name, **body}, _IDS, _BODY)
    | st.dictionaries(_SHAPE_NAMES.filter(lambda name: name != 'id'), _or_any(_BODY), min_size=1, max_size=1),
    max_size=2))


def _wic(depth: int) -> SearchStrategy[Any]:
    """A `wic:` block: each key with its well-formed value or any other, and `steps:` entries `depth` deep."""
    entries = {key: st.just(yaml.safe_load(text)) | _ANY for key, text in WIC_VALUES.items()} | {'nonsense': _ANY}
    if depth:
        entry = _wic(depth - 1)
        entries['steps'] = _or_any(st.dictionaries(st.sampled_from(['(1, s)', 's', 'not a key']), entry | st.builds(
            lambda wic, rest: {'wic': wic, **rest}, entry, st.fixed_dictionaries({}, optional={'in': _ANY})),
            max_size=2))
    return _or_any(st.fixed_dictionaries({}, optional=entries))


def shapes() -> SearchStrategy[dict[str, Any]]:
    """A tag-free document over the parser's own keys, as YAML loads it: each place holds its shape or another, so most
    are malformed; a workflow, or with `command:` or `script:` a tool. Not drawn, where the two readers disagree (each
    pinned where tested): a name YAML types, as `1`; an `out:` entry binding anything but an edge definition, a
    construct around a collection, `out:` under `wic: steps:`."""
    return st.builds(lambda document, tool: document | tool, st.fixed_dictionaries({}, optional={
        'steps': _STEPS, 'wic': _wic(2), 'label': _ANY}), st.just({}) | _TOOL)


def cwl_types(*atoms: Any) -> SearchStrategy[Any]:
    """A CWL v1.2 type over `atoms` as a document may write it (the Type DSL): an atom; a str atom with the
    shorthand `?` or `[]`; and, recursively, a union list of 1 to 3 types and `{type: array, items: T}`."""
    atom = st.sampled_from(atoms)
    named = st.sampled_from([each for each in atoms if isinstance(each, str)])
    return st.recursive(
        atom | named.map(lambda each: f'{each}?') | named.map(lambda each: f'{each}[]'),
        lambda inner: (st.lists(inner, min_size=1, max_size=3)
                       | inner.map(lambda items: {'type': 'array', 'items': items})),
        max_leaves=5)


#: Slash paths of a few segments, so one is often a prefix of another.
formats = st.lists(st.sampled_from(['image', 'tiff', 'ome']), min_size=1, max_size=3).map('/'.join)


def _union(members: list[Type]) -> Type:
    """The union of distinct `members`, `null` first and none itself a union; one member alone is itself."""
    flat: list[Type] = []
    for member in members:
        for each in member.members if isinstance(member, Union) else (member,):
            if each not in flat:
                flat.append(each)
    if len(flat) == 1:
        return flat[0]
    return Union((*[Atom.NULL] * (Atom.NULL in flat), *(each for each in flat if each is not Atom.NULL)))


def _composite(inner: SearchStrategy[Type]) -> SearchStrategy[Type]:
    """The types built of `inner`: collections, unions, records, and a Directory of one."""
    return (st.builds(List, inner) | st.builds(Bag, inner.filter(lambda each: not optional(each) and each != Atom.NULL))
            | st.builds(Map, inner) | st.lists(inner, min_size=2, max_size=3).map(_union)
            | st.builds(Record, st.lists(st.tuples(identifiers, inner), max_size=2,
                                         unique_by=lambda field: field[0]).map(tuple), st.booleans())
            | st.builds(Directory, of=inner))


#: A neutral type: every node, each File with or without a format, an encoding and companions, each Directory with
#: or without a format, and Unknown.
neutral_types: Final = st.recursive(
    st.sampled_from(Atom)
    | st.builds(File, st.none() | formats, st.none() | st.just('gzip'), st.just(()) | st.just(('.bai',)))
    | st.builds(Directory, st.none() | formats)
    | st.builds(Enum, st.lists(identifiers, min_size=1, max_size=2, unique=True).map(tuple)) | st.just(Unknown()),
    _composite, max_leaves=4)


#: Names as an author writes a port, step or workflow: both cases (a and A meet where case does not count), digits,
#: _ . -, each character Sophios or a file system refuses in a name, and a letter outside ASCII; and the names Python
#: treats apart: keywords, a leading _, dunders, a port collection's attributes.
#: No `'` (the step-id property writes each name inside single-quoted YAML) and no brace.
author_names = st.text('aAzZ09_.-~@/\\ #?%:*"<>|\xe9', min_size=1, max_size=6) | st.sampled_from([
    'class', 'in', 'lambda', '_', '_x', '_store', '_items', 'items', 'keys', 'to_dict', '__x__', '__deepcopy__',
    'input-file', '\xe9', 'A', 'a'])


_FEATURE = {'type': 'string', 'inputBinding': {'loadContents': True}}
_EXTENDED = {'ex:x': 1}
_DOCKER = {'dockerPull': 'debian', 'dockerOutputDirectory': '/out'}
#: What a tool written in CWL adds to a plain command line, and the constructs that adds beside `command`: a
#: `tool_feature` at each place of a body, two at one input's binding each; a requirement and a hint each hold one.
_TOOL_ADDS: Final[dict[str, tuple[dict[str, Any], tuple[str, ...]]]] = {
    'command': ({}, ()),
    'container': ({'requirements': {'DockerRequirement': {'dockerPull': 'debian'}}}, ('container',)),
    'environment': ({'requirements': {'EnvVarRequirement': {'envDef': {'A': 'b'}}}}, ('environment',)),
    'staging': ({'requirements': {'InitialWorkDirRequirement': {'listing': []}}}, ('staging',)),
    'resources': ({'requirements': {'ResourceRequirement': {'coresMin': 1}}}, ('resources',)),
    'accelerator': ({'requirements': {'cwltool:CUDARequirement': {'cudaVersionMin': '11.0'}}}, ('accelerator',)),
    'network': ({'requirements': {'NetworkAccess': {'networkAccess': True}}}, ('network',)),
    'shell': ({'requirements': {'ShellCommandRequirement': {}}}, ('shell',)),
    'unknown hint': ({'hints': {'Unknown': {'a': 1}}}, ('inert',)),
    'expression': ({'requirements': {'InlineJavascriptRequirement': {'expressionLib': ['x']}}}, ('expression',)),
    'tool_feature': ({'successCodes': [0]}, ('tool_feature',)),
    'inputs': ({'inputs': {'a': {'type': 'File', 'secondaryFiles': ['.bai']}, 'b': _FEATURE, 'c': _FEATURE,
                           'd': {'type': {'type': 'array', 'items': 'string', 'name': 'x'}}}},
               ('tool_feature',) * 4),
    'outputs': ({'arguments': [{'valueFrom': 'x', 'itemSeparator': ','}],
                 'outputs': {'o': {'type': 'File', 'secondaryFiles': ['.bai'],
                                   'outputBinding': {'glob': 'x', 'loadListing': 'deep_listing'}}}},
                ('tool_feature',) * 3),
    'needs': ({'$namespaces': {'ex': 'https://example.org/'}, 'requirements': {
        'SchemaDefRequirement': {'types': []},
        'EnvVarRequirement': {'envDef': [{'envName': 'A', 'envValue': 'b', **_EXTENDED}]},
        'InitialWorkDirRequirement': {'listing': [{'entry': 'x', 'entryname': 'y', **_EXTENDED}]}}},
        ('environment', 'staging', 'tool_feature', 'tool_feature', 'tool_feature')),
    'twice': ({'requirements': {'DockerRequirement': _DOCKER}, 'hints': {'DockerRequirement': _DOCKER}},
              ('container', 'tool_feature', 'tool_feature')),
    'listed': ({'$namespaces': {'ex': 'https://example.org/'},
                'requirements': [{'class': 'EnvVarRequirement', 'envDef': {'A': 'b'}, **_EXTENDED}],
                'hints': [{'class': 'ResourceRequirement', 'coresMin': 1, **_EXTENDED}]},
               ('environment', 'resources', 'tool_feature', 'tool_feature')),
}


@cache
def _tool(name: str) -> tuple[ToolNode, tuple[str, ...]]:
    """The tool `name` draws, and every construct it holds; `process` is an ExpressionTool."""
    if name == 'process':
        written = {'class': 'ExpressionTool', 'cwlVersion': 'v1.2', 'expression': '$({})', 'inputs': {}, 'outputs': {}}
        return Tool('process.cwl', written).node, ('process',)
    adds, constructs = _TOOL_ADDS[name]
    written = {'class': 'CommandLineTool', 'cwlVersion': 'v1.2', 'baseCommand': 'echo', 'inputs': {}, 'outputs': {},
               **adds}
    return Tool(f'{name}.cwl', written).node, ('command', *constructs)


#: Foreign items as the front door leaves them on a workflow, a step, an edge or a port declaration, of every kind.
_FOREIGN_ITEM = st.builds(ForeignItem, st.sampled_from(ForeignKind), identifiers, st.just('Owner'), st.just('unread'))
_FOREIGN = st.lists(_FOREIGN_ITEM, max_size=2, unique_by=lambda item: item.name)


def _foreign(draw: st.DrawFn, step: str | None, held: list[tuple[str, str | None]]) -> Sealed:
    """Foreign CWL of a node of `step`, each of its items appended to `held` as the construct its kind is."""
    items = tuple(draw(_FOREIGN))
    held += [(item.kind.value.replace(' ', '_'), step) for item in items]
    return Sealed('cwl', (), items)


def _declaration(draw: st.DrawFn, step: str | None, held: list[tuple[str, str | None]]) -> PortDeclaration:
    return PortDeclaration(Atom.STRING, sealed=_foreign(draw, step, held), spelling=_foreign(draw, step, held))


@st.composite
def _workflow(draw: st.DrawFn, owner: str | None, policy: RunPolicy,
              held: list[tuple[str, str | None]]) -> ResolvedWorkflow:
    """A workflow whose steps are named under `owner`, appending to `held` each construct it holds and its step."""
    inputs = tuple(WorkflowInput(name, _declaration(draw, owner, held))
                   for name in draw(st.lists(identifiers, max_size=2, unique=True)))
    outputs = tuple(WorkflowOutput(name, _declaration(draw, owner, held), None, Unknown(), None)
                    for name in draw(st.lists(identifiers, max_size=2, unique=True)))
    if owner is None:
        held += [('workflow_input', owner)] * len(inputs) + [('workflow_output', owner)] * len(outputs)
    needs = (Inherited('EnvVarRequirement', {}, False, sealed=_foreign(draw, owner, held)),)
    sealed = _foreign(draw, owner, held)
    steps = tuple(draw(_step(owner, f's{index}', policy, held)) for index in range(draw(st.integers(1, 3))))
    return ResolvedWorkflow(owner or 'root', inputs, outputs, steps, (), needs, sealed, policy, True, None)


@st.composite
def _step(draw: st.DrawFn, owner: str | None, local: str, policy: RunPolicy,
          held: list[tuple[str, str | None]]) -> ResolvedStep:
    """A step `local` of the workflow `owner`: a tool step, or at the root a call one deep."""
    name = local if owner is None else f'{owner}~{local}'
    ports = draw(st.lists(identifiers, max_size=2, unique=True))
    edges = tuple(StepInput(port, None, Entry((InputRef('x'),), sealed=_foreign(draw, name, held)), Atom.STRING,
                            (Atom.STRING,), None) for port in ports)
    held += [('edge', name)] * len(edges)
    method = draw(st.none() | st.sampled_from(ScatterMethod))
    scatter = draw(st.none() | st.just(Scatter(tuple(ports), method)))
    condition = draw(st.none() | st.just(Condition(None, None, 'unread')))
    if scatter is not None:
        held.append(('scatter', name))
    if condition is not None:
        held.append(('when', name))
    needs = (Inherited('EnvVarRequirement', {}, True, sealed=_foreign(draw, name, held)),)
    sealed = _foreign(draw, name, held)
    run: ToolNode | ResolvedWorkflow
    if owner is None and draw(st.booleans()):
        held.append(('call', name))
        run = draw(_workflow(name, policy, held))
    else:
        run, constructs = _tool(draw(st.sampled_from([*_TOOL_ADDS, 'process'])))
        held += [(construct, name) for construct in ('tool_step', *constructs)]
        if policy.partial_failure:
            held.append(('tolerate', name))
    return ResolvedStep(local, name, run, edges, (), scatter, condition, (), None, needs, sealed)


@st.composite
def views(draw: st.DrawFn) -> tuple[ResolvedWorkflow, list[tuple[str, str | None]]]:
    """A resolved view of tool steps and calls one deep, foreign items at every node, and each construct it holds with
    its step (None for the root's own), as many times as it holds it."""
    held: list[tuple[str, str | None]] = []
    policy = RunPolicy(partial_failure=draw(st.booleans()))
    return draw(_workflow(None, policy, held)), held
