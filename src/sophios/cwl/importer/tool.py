"""The CWL reader at the front door: a CWL process document becomes the neutral tool node.

Everything a target needs the meaning of is read here, once, by the standard's own loader: the interface at once, and
the body (what runs, what it needs) when a target asks. A field the node holds no value of is a foreign item of the
node's `Sealed`, for a target that cannot run it to refuse by name; the document itself stays, opaque, as the source of
the tool's, which only the CWL target reads.
"""
from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
import re
from typing import Any, Final, TypeAlias, TypeVar

from cwl_utils.parser import cwl_v1_2 as standard

from ...lang.diagnostics import SophiosError
from ...lang.needs import FEATURES, Inherited
from ...lang.nodes import Value
from ...lang.ports import named_entries, port_declaration
from ...lang.subset import EXPRESSION
from ...lang.tools import (
    Accelerator, BodyKind, Capture, Collect, Computed, Container, Dirent, Generated, Need, NeedKind, Network,
    Other, Part, Placement, Reference, Resources, Staged, Staging, Stream, Text, ToolBody, ToolInput, ToolNode,
    ToolOutput, ToolPort, Variable, Variables, Word,
)
from ...lang.sealed import ForeignItem, ForeignKind, Sealed
from ...lang.types import read_type
from ...lang.values import read_value
from .fields import CWL, invalid_section, refused_class, refused_port, sealed, unread
from .loader import (
    Process, Written, separate_read_as_false, canonical, fields_set, inherited as loaded_inherited, load_process,
    loader_refusal, ports_named,
)

#: The vendor's accelerator class, which no field of the standard says.
CUDA: Final = 'cwltool:CUDARequirement'

_KINDS: Final = {
    'DockerRequirement': NeedKind.CONTAINER, 'EnvVarRequirement': NeedKind.ENVIRONMENT,
    'InitialWorkDirRequirement': NeedKind.STAGING, 'ResourceRequirement': NeedKind.RESOURCES,
    'NetworkAccess': NeedKind.NETWORK, 'ShellCommandRequirement': NeedKind.SHELL,
}
_STREAMS: Final = {stream.value: stream for stream in Stream}

#: Foreign items, in the order they are written.
Items: TypeAlias = tuple[ForeignItem, ...]
T = TypeVar('T')


@dataclass(frozen=True, slots=True)
class BodyItems:
    """The foreign items of a tool body, its needs' apart, by where they are written."""

    process: Items = ()
    inputs: Items = ()
    arguments: Items = ()
    outputs: Items = ()

    @property
    def items(self) -> Items:
        """Every item, in the order a back door is asked about them."""
        return (*self.process, *self.inputs, *self.arguments, *self.outputs)


_INPUT_EXPRESSION: Final = re.compile(
    r'\$\(\s*inputs\.(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:\.(?P<suffix>path|basename))?\s*\)')
#: One token of a string CWL interpolates: an escape it rewrites (a backslash before `$(`, `${` or a backslash), or a
#: reference.
_INTERPOLATION: Final = re.compile(rf'\\(?P<escaped>\$[({{]|\\)|{_INPUT_EXPRESSION.pattern}')
_PARTS: Final = {None: Part.VALUE, 'path': Part.PATH, 'basename': Part.BASENAME}
#: What an output file is made into, by the text that says it.
_COLLECTS: Final = {'$(self[0])': Collect.FIRST, '$(self[0].contents)': Collect.TEXT}


def read_word(text: Value, strip: bool = True) -> Word | None:
    """The word a CWL string says: literal text, and references to inputs (`$(inputs.x)`, `$(inputs.x.path)` and
    `$(inputs.x.basename)`); None for any other text, which holds no word: one with a NUL byte, which no program
    takes, and one with an expression CWL would evaluate. cwltool interpolates only text that holds an expression,
    unescaping what the text escapes, and stripping it unless `strip` is false, as for an entry's text."""
    if not isinstance(text, str) or '\x00' in text:
        return None
    written = text
    interpolated = EXPRESSION.search(text)
    if interpolated and strip:
        text = text.strip()
    parts: list[str | Reference] = []
    offset = 0
    for match in _INTERPOLATION.finditer(text) if interpolated else ():
        parts.append(text[offset:match.start()])
        parts.append(match['escaped'] or Reference(match['name'], _PARTS[match['suffix']]))
        offset = match.end()
    parts.append(text[offset:])
    # A `$` not followed by `(` or `{` is plain text, as in CWL. A space stands in for each token, so the text on its
    # two sides cannot join into an expression's start: `{$$(inputs.x){$` is `{$`, a reference and `{$`.
    if interpolated and EXPRESSION.search(_INTERPOLATION.sub(' ', text)):
        return None
    return Word(tuple(parts), written)


def read_text(text: Value, strip: bool = True) -> Text:
    """The word `text` says, stripped as `read_word` says, else the text as written: an expression a target would
    have to evaluate, or text no target can take as it is."""
    return read_word(text, strip) or Computed(str(text), bool(isinstance(text, str) and EXPRESSION.search(text)))


def _amount(value: Any) -> Any:
    """A number a requirement asks for as it is written; text is not a number, and is held as it was written."""
    return Computed(value, bool(EXPRESSION.search(value))) if isinstance(value, str) else value


def _position(value: Any) -> Any:
    """A command line position as written: a whole number, the text of one as that number, or any other text as
    written."""
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return Computed(value, bool(EXPRESSION.search(value)))
    return value


def _unread(value: Any, owner: str) -> Items:
    """The fields `value` writes that earn a refusal, those of a CWL `owner` that no node of Sophios holds."""
    return unread(owner, fields_set(value))


def _placement(binding: Any) -> tuple[Placement, Items]:
    """A binding, a `CommandLineBinding` or the `InputBinding` of a process that is no tool, which writes only its
    `loadContents`; and its foreign items."""
    written = getattr(binding, 'valueFrom', None)
    placement = Placement(
        _position(getattr(binding, 'position', None)), getattr(binding, 'prefix', None),
        getattr(binding, 'separate', None), getattr(binding, 'itemSeparator', None),
        getattr(binding, 'shellQuote', None), None if written is None else read_text(written))
    return placement, _unread(binding, 'CommandLineBinding')


def _members(written: Any) -> list[Any]:
    """The members of a union, or the one type."""
    return written if isinstance(written, list) else [written]


def _input(name: str, port: Any) -> tuple[ToolInput, Items, Items]:
    """An input, the foreign items of its port and of its array schemas, and those of its binding."""
    binding = getattr(port, 'inputBinding', None)
    placement: Placement | None = None
    placed: Items = ()
    if binding is not None:
        placement, placed = _placement(binding)
    schemas = (item for member in _members(port.type_)
               if isinstance(member, (standard.CommandInputArraySchema, standard.CommandOutputArraySchema))
               for item in _unread(member, 'CommandInputArraySchema'))
    found = ToolInput(name, read_type(canonical(port.type_)), read_value(port.default), placement,
                      stdin='stdin' in _members(canonical(port.type_)))
    return found, (*_unread(port, 'CommandInputParameter'), *schemas), placed


def _output(name: str, port: Any) -> tuple[ToolOutput, Items, Items]:
    """An output, the foreign items of its port, and those of its binding."""
    written = canonical(port.type_)
    stream = _STREAMS.get(written) if isinstance(written, str) else None
    binding = getattr(port, 'outputBinding', None)
    capture = None
    captured: Items = ()
    if binding is not None or stream is not None:
        glob = getattr(binding, 'glob', None)
        collect = getattr(binding, 'outputEval', None)
        text = read_text(glob) if isinstance(glob, str) and glob else None
        collected = _COLLECTS.get(collect.strip()) if isinstance(collect, str) else None
        capture = Capture(stream, text, getattr(binding, 'loadContents', None), collected,
                          unread_glob=glob if text is None else None,
                          unread_eval=collect if collected is None else None)
    if binding is not None:
        captured = _unread(binding, 'CommandOutputBinding')
    return ToolOutput(name, read_type(written), capture), _unread(port, 'CommandOutputParameter'), captured


def _staged(item: Any) -> tuple[Staged, Items]:
    match item:
        case str():
            return read_text(item), ()
        case standard.Dirent():
            entryname = None if item.entryname is None else read_text(item.entryname)
            return Dirent(read_text(item.entry, strip=False), entryname, item.writable), _unread(item, 'Dirent')
        case standard.File() if (isinstance(item.basename, str) and isinstance(item.contents, str)
                                 and set(fields_set(item)) <= {'class', 'basename', 'contents'}):
            return Generated(item.basename, item.contents), ()
    return Other(), ()


def _body_of(each: Any) -> tuple[Any, Items]:
    """What a requirement of the standard holds, by its class, and the foreign items of its entries."""
    match each:
        case standard.DockerRequirement():
            return Container(each.dockerPull, each.dockerImageId), ()
        case standard.EnvVarRequirement():
            variables = Variables(tuple(Variable(entry.envName, read_text(entry.envValue)) for entry in each.envDef))
            return variables, tuple(item for entry in each.envDef for item in _unread(entry, 'EnvironmentDef'))
        case standard.InitialWorkDirRequirement():
            if not isinstance(each.listing, list):
                return Staging(None), ()
            staged = [_staged(item) for item in each.listing]
            return Staging(tuple(entry for entry, _ in staged)), tuple(item for _, items in staged for item in items)
        case standard.ResourceRequirement():
            return Resources(*map(_amount, (each.coresMin, each.coresMax, each.ramMin, each.ramMax))), ()
        case standard.NetworkAccess():
            return Network(each.networkAccess), ()

    return None, ()


def _class_items(own: Items, name: str) -> Items:
    """The foreign items of a need's own fields, then its class's where a target cannot run that class at all."""
    refused = refused_class(name)
    if refused is None:
        return own
    return (*own, refused)


def _need(place: str, hint: bool, each: Any) -> Need:
    """The need one requirement or hint of the loader is, `place` being where it is written."""
    if not isinstance(each, standard.ProcessRequirement):
        name = str(each.get('class') if isinstance(each, dict) else each)
        ignored = ForeignItem(ForeignKind.INERT, name, 'CommandLineTool',
                              f'{name} is a hint no class of the standard reads')
        return Need(place, name, hint, NeedKind.OTHER, False, sealed=sealed((ignored,)))
    name = type(each).__name__
    body, entries = _body_of(each)
    items = (*_class_items(_unread(each, name), name), *entries)
    return Need(place, name, hint, _KINDS.get(name, NeedKind.OTHER), True, body, sealed(items))


def _accelerator(fields: Mapping[str, Any]) -> Accelerator:
    """The accelerator the vendor's fields say."""
    return Accelerator(_amount(fields.get('cudaDeviceCountMin')), _amount(fields.get('cudaDeviceCountMax')),
                       tuple((name, fields[name]) for name in ('cudaVersionMin', 'cudaComputeCapability')
                             if name in fields))


def _vendor(place: str, hint: bool, name: str, fields: Mapping[str, Any]) -> Need:
    """The need a vendor's requirement or hint is: no class of the standard holds it."""
    return Need(place, name, hint, NeedKind.ACCELERATOR if name == CUDA else NeedKind.OTHER, True,
                _accelerator(fields) if name == CUDA else None, sealed(_class_items(unread(name, fields), name)))


def _needs(process: Process, written: Written) -> tuple[Need, ...]:
    """Each requirement and hint of a process in the order written, requirements first: the loader's, with the
    vendor's among them where they were written."""
    found: list[Need] = []
    for section in ('requirements', 'hints'):
        typed = iter(getattr(process, section) or ())
        for place, extension in written[section].items():
            if extension:  # the vendor's: no class of the standard holds it
                found.append(_vendor(place, section == 'hints', *extension))
            else:
                found.append(_need(place, section == 'hints', next(typed)))
    return tuple(found)


def _argument(argument: Any) -> tuple[Text | Placement, Items]:
    """An argument of the command line, and the foreign items of its binding."""
    if isinstance(argument, standard.CommandLineBinding):
        return _placement(argument)
    return read_text(argument), ()


def command(process: Process, written: Written) -> tuple[ToolBody, BodyItems]:
    """The body a loaded process says, and its foreign items. The ports it declares are its own, and a tool written in
    `.wic` that carries its CWL beside its lines loads it as one of no ports, which its lines then give."""
    read_inputs = [_input(name, port) for name, port in ports_named(process.inputs).items()]
    inputs = tuple(found for found, _, _ in read_inputs)
    input_items = tuple(item for _, own, placed in read_inputs for item in (*own, *placed))
    needs = _needs(process, written)
    if not isinstance(process, standard.CommandLineTool):
        whole = ForeignItem(ForeignKind.PROCESS, 'class', process.class_, f'a {process.class_} is not a command line')
        return (ToolBody(BodyKind.OTHER, None, (), None, None, None, inputs, (), needs),
                BodyItems((whole,), input_items))
    read_outputs = [_output(name, port) for name, port in ports_named(process.outputs).items()]
    outputs = tuple(found for found, _, _ in read_outputs)
    output_items = tuple(item for _, own, captured in read_outputs for item in (*own, *captured))
    stdin, stdout, stderr = (None if stream is None else read_text(stream)
                             for stream in (process.stdin, process.stdout, process.stderr))
    base = tuple(process.baseCommand) if isinstance(process.baseCommand, list) else process.baseCommand
    read_arguments = [_argument(argument) for argument in process.arguments or ()]
    arguments = tuple(argument for argument, _ in read_arguments)
    argument_items = tuple(item for _, items in read_arguments for item in items)
    body = ToolBody(BodyKind.COMMAND, base, arguments, stdin, stdout, stderr, inputs, outputs, needs)
    return body, BodyItems(_unread(process, 'CommandLineTool'), input_items, argument_items, output_items)


def laid(read: Placement | None, placed: Items, slot: Placement) -> tuple[Placement, Items]:
    """The binding the CWL beside the lines writes, with the place a line gives over it: the `position`, and what else
    the line says of it (a `prefix`, `separate`, an `item_separator`); and the binding's foreign items `placed`, with,
    as for any binding, a field the node holds but no target lowers (`itemSeparator`)."""
    given = {name: value for name in ('position', 'prefix', 'separate', 'item_separator')
             if (value := getattr(slot, name)) is not None}
    placement = replace(read or Placement(), **given)
    if slot.item_separator is not None and not any(item.name == 'itemSeparator' for item in placed):
        placed = (*placed, *unread('CommandLineBinding', ('itemSeparator',)))
    return placement, placed


def read_input(process: Process, name: str, fields: Mapping[str, Any]) -> tuple[ToolInput, Items, Items]:
    """The input `name` that writes `fields`, as the loader of `process` reads it; the foreign items of its port and
    array schemas, and those of its binding."""
    binding = fields.get('inputBinding')
    written = {**fields, 'inputBinding': separate_read_as_false(binding)} if binding is not None else dict(fields)
    try:
        loaded = standard.CommandInputParameter.fromDoc(
            {'id': name, **written}, str(process.id), process.loadingOptions)
    except standard.ValidationException as error:
        raise loader_refusal(error) from error
    return _input(name, loaded)


def read_output(process: Process, name: str, fields: Mapping[str, Any]) -> tuple[ToolOutput, Items, Items]:
    """The output `name` that writes `fields`, as the loader of `process` reads it; the foreign items of its port,
    and those of its binding."""
    try:
        loaded = standard.CommandOutputParameter.fromDoc(
            {'id': name, **fields}, str(process.id), process.loadingOptions)
    except standard.ValidationException as error:
        raise loader_refusal(error) from error
    return _output(name, loaded)


def read_inherited(name: str, written: Value, hint: bool) -> tuple[Need | None, SophiosError | None]:
    """The need a step's or a workflow's requirement or hint `name` is, read once where it is written; a body the
    standard's loader refuses is held as its refusal, with the loader's message, for a tool that inherits it to raise.
    """
    fields = written if isinstance(written, dict) else {}
    if ':' in name:
        return _vendor(name, hint, name, fields), None
    try:
        return _need(name, hint, loaded_inherited(name, fields)), None
    except SophiosError as refusal:
        return None, refusal


def split(passthrough: 'tuple[tuple[str, Value], ...]', owner: str) -> tuple[tuple[Inherited, ...], Sealed]:
    """The requirements then the hints a step or a workflow (`owner`) writes as a mapping, in the order written; and
    the refusal of every other key, a `requirements` or `hints` of another shape among them."""
    found: list[Inherited] = []
    other: list[str] = []
    for key, value in passthrough:
        if key in ('requirements', 'hints') and isinstance(value, dict):
            found.extend(Inherited(str(name), body, key == 'hints', *read_inherited(str(name), body, key == 'hints'),
                                   sealed=sealed(unread(str(name), body))
                                   if str(name) in FEATURES and isinstance(body, dict) else None)
                         for name, body in value.items())
        else:
            other.append(key)
    return (tuple(sorted(found, key=lambda each: each.hint)),
            sealed((*unread(owner, other), *(invalid_section(owner, section) for section in ('requirements', 'hints')
                                             if section in other))))


def beside(keys: Iterable[tuple[str, Value]], run_path: str) -> tuple[Process, Written]:
    """The CWL a `.wic` tool carries beside its lines (its requirements, hints, arguments, streams and the rest of what
    CommandLineTool says), read as a process of no ports, which its lines give.

    Raises:
        SophiosError: `api004` with the loader's own message, for a key the standard's loader refuses.
    """
    head: dict[str, Value] = {'class': standard.CommandLineTool.__name__, 'inputs': [], 'outputs': []}
    return load_process(head | {key: value for key, value in keys if key not in head and value is not None},
                        run_path)


def tool_port(name: str, declaration: Value, *, output: bool) -> ToolPort:
    """The port `name` that writes `declaration`, a type or CWL's port of fields."""
    return ToolPort(name, refused_port(port_declaration(declaration, output=output), output=output))


def ports(raw: Value, *, output: bool) -> tuple[ToolPort, ...]:
    """The ports a process declares under its `inputs:` or its `outputs:`, in CWL's map or list form."""
    return tuple(tool_port(name, declaration, output=output) for name, declaration in named_entries(raw))


def namespaces(raw: Value) -> tuple[tuple[str, Value], ...]:
    """The prefixes a process declares in its `$namespaces`."""
    return tuple((str(prefix), uri) for prefix, uri in raw.items()) if isinstance(raw, dict) else ()


def held(body: Callable[[], T]) -> tuple[T | None, SophiosError | None]:
    """The body `body` reads, or the standard's loader's refusal (`api004`): a compile that never needs the body is
    not stopped by it, as it was not when the body was read on asking."""
    try:
        return body(), None
    except SophiosError as refusal:
        return None, refusal


def sealed_node(source: 'tuple[tuple[str, Value], ...]', body: Callable[[], tuple[ToolBody, BodyItems]]
                ) -> tuple[Sealed, ToolBody | None, SophiosError | None]:
    """The tool's sealed CWL (`source`, and the foreign items of the body `body` reads), the body, and the standard's
    loader's refusal of it, as `held` holds it; a refused body has no items."""
    read, refused = held(body)
    if read is None:
        return Sealed(CWL, source), None, refused
    own, items = read
    return Sealed(CWL, source, items.items), own, refused


def node(cwl: dict[str, Any], run_path: str, load: Callable[[], tuple[Process, Written]]) -> ToolNode:
    """The tool the CWL process `cwl` says, whose body is read through `load` (the standard's loader, once, shared by
    every reader of the tool) and a body the standard's loader refuses held as its refusal, with the loader's message,
    for a target that needs the body to raise; held as it was read, for the CWL target to write back."""
    source = tuple((key, deepcopy(value)) for key, value in cwl.items())
    return ToolNode(
        run_path, ports(cwl.get('inputs', {}), output=False), ports(cwl.get('outputs', {}), output=True),
        cwl.get('class') == 'Workflow', namespaces(cwl.get('$namespaces')), None,
        *sealed_node(source, lambda: command(*load())))
