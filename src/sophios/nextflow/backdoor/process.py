"""One tool step as one DSL2 process: the body's command line, streams, outputs, staging and environment as the
`Command` piece, and the process text `assemble` writes from a step's pieces.

The command line is built as CWL builds it: the base command, then each argument and each bound input in order of
position, an argument before an input at one position, inputs by name; a value is its words, each one shell word
unless `shellQuote: false` under `ShellCommandRequirement` leaves it as written.
"""
import re
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from typing import Final, Literal

from ...ir.backdoor import Pieces, Refusals
from ...lang.diagnostics import Diagnostic, Severity
from ...lang.error_codes import SophiosErrorCode
from ...lang.tools import (
    Arg, Collect, Computed, Dirent, Generated, NeedKind, Part, Placement, Reference, Staged, Staging, Stream, Text,
    ToolBody, ToolInput, ToolOutput, Variables, Word,
)
from ...lang.types import Array, Atom, Type, Union, without_null
from . import groovy
from .names import clashes, identifier
from .pieces import Command, Gpus, Image, Output, Piece, Resources, Taken

#: What runs a process's containers.
Engine = Literal['docker', 'singularity']

_PATHS: Final = frozenset({Atom.FILE, Atom.DIRECTORY})
_SHELL_NAME: Final = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
#: The input that holds a task's index among its step's tasks.
INDEX: Final = 'sophios_index'
_WORDS: Final = 'sophios_words'
_COMMAND: Final = 'sophios_command'
_ENTRYPOINT_FILE: Final = '.sophios_entrypoint'
#: The task reads its image's ENTRYPOINT words, which `beforeScript` wrote NUL-separated, and runs the command
#: after them, as CWL gives the command to the container as its arguments.
_ENTRYPOINT_READ: Final = (f"sophios_entrypoint=(); while IFS= read -r -d '' word; do "
                           f'sophios_entrypoint+=("$word"); done < {_ENTRYPOINT_FILE}')
#: Under Singularity, the image's runscript, which execs its ENTRYPOINT and then the command's words unevaluated.
_RUNSCRIPT_READ: Final = ('export SINGULARITY_NO_EVAL=1; sophios_entrypoint=(); if [ -x /.singularity.d/runscript ]; '
                          'then sophios_entrypoint=(/.singularity.d/runscript); fi')
_ENTRYPOINT_WORDS: Final = '${sophios_entrypoint[@]+"${sophios_entrypoint[@]}"} '
#: Under Singularity a task's HOME is its directory, as CWL makes it: the user's own is not in the container.
_TASK_HOME: Final = 'export HOME="$PWD"'


def _is_path(type_: Type) -> bool:
    return isinstance(type_, Atom) and type_ in _PATHS


def _is_paths(type_: Type) -> bool:
    return isinstance(type_, Array) and type_.items is not None and _is_path(without_null(type_.items)[0])


@dataclass(slots=True)
class _Body:
    """A body being lowered: the Groovy value of each input, and what it refuses so far."""

    body: ToolBody
    values: dict[str, str] = field(default_factory=dict)
    refused: list[Diagnostic] = field(default_factory=list)

    def refuse(self, code: SophiosErrorCode, message: str) -> None:
        self.refused.append(Diagnostic(Severity.ERROR, code, message, fix=code.explanation.fix))

    def port(self, name: str) -> ToolInput | None:
        return next((each for each in self.body.inputs if each.name == name), None)

    def text(self, text: Text, where: str) -> str:
        """`text` as a Groovy string expression; an expression or a name no input has is refused."""
        if isinstance(text, Computed):
            self.refuse(SophiosErrorCode.NF_FOREIGN_EXPRESSION, f'{where}: `{text.text}` is an expression')
            return "''"
        whole = _whole(text) is not None
        parts: list[str] = []
        for part in text.parts:
            if isinstance(part, str):
                parts.append(groovy.string(part))
            else:
                parts.append(self.reference(part, whole, where))
        return '(' + ' + '.join(parts) + ')' if parts else "''"

    def gstring(self, text: Text, where: str) -> str:
        """`text` as the inside of a GString, its literal parts glob-escaped for a brace, which a CWL glob does not
        expand."""
        if isinstance(text, Computed):
            self.refuse(SophiosErrorCode.NF_FOREIGN_EXPRESSION, f'{where}: `{text.text}` is an expression')
            return ''
        whole = _whole(text) is not None
        parts: list[str] = []
        for part in text.parts:
            if isinstance(part, str):
                parts.append(groovy.fragment(part.replace('{', '\\{').replace('}', '\\}')))
            else:
                parts.append('${' + self.reference(part, whole, where) + '}')
        return ''.join(parts)

    def reference(self, reference: Reference, whole: bool, where: str) -> str:
        """A reference as Groovy text. An input with no value is `null` inside other text, as CWL writes it; as the
        whole text, or as its path or basename, it stops the task, as CWL fails the job."""
        port = self.port(reference.name)
        if port is None:
            self.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{where}: no input is named {reference.name}')
            return "''"
        value = self.values[port.name]
        inner, optional = without_null(port.type)
        if optional and not isinstance(inner, Array):
            if reference.part is Part.VALUE and not whole:
                return f'sophiosText({value})'
            value = f'sophiosGiven({value}, {groovy.string(port.name)})'
        if reference.part is Part.BASENAME:
            return f'sophiosBasename({value})'
        return f'{value}.toString()'


def _whole(text: Text | None) -> Reference | None:
    """The reference `text` is, whole."""
    if not isinstance(text, Word):
        return None
    parts = [part for part in text.parts if part != '']
    if len(parts) == 1 and isinstance(parts[0], Reference):
        return parts[0]
    return None


def command(body: ToolBody) -> Pieces[Piece] | Refusals:
    """The process of a tool body, or what it refuses of it."""
    lowering = _Body(body)
    for group in clashes(port.name for port in body.inputs):
        lowering.refuse(SophiosErrorCode.NF_PORT_NAMES, f'inputs {", ".join(group)} become one identifier')
    for group in clashes(port.name for port in body.outputs):
        lowering.refuse(SophiosErrorCode.NF_PORT_NAMES, f'outputs {", ".join(group)} become one identifier')
    if lowering.refused:
        return Refusals(tuple(lowering.refused))
    if body.need(NeedKind.CONTAINER) is not None and not _always_words(body):
        lowering.refuse(SophiosErrorCode.NF_EMPTY_COMMAND, "the command can be empty, which runs the image's CMD")
    entries = _entries(lowering)
    declarations = _inputs(lowering, entries)
    setup = (*_staged(lowering, entries), *_environment(lowering))
    groovy_lines = (f'def {_WORDS} = []', *_command_line(lowering),
                    f'def {_COMMAND} = {_launched(body)}')
    line = '${' + _COMMAND + '}' + _redirects(lowering)
    outputs = tuple(_output(lowering, port) for port in body.outputs)
    defaults = tuple(_default(lowering, port) for port in body.inputs)
    if lowering.refused:
        return Refusals(tuple(lowering.refused))
    ports = tuple(port.name for port in body.inputs)
    return (Command(ports, declarations, defaults, outputs, groovy_lines, setup, line, _folders(body, entries)),)


def _always_words(body: ToolBody) -> bool:
    """Whether the command line has a word whatever the inputs: a base command, an argument, or a required single
    value bound."""
    if body.base or body.arguments:
        return True
    for port in body.inputs:
        inner, optional = without_null(port.type)
        if port.placement is not None and not optional and isinstance(inner, Atom) and inner is not Atom.BOOLEAN:
            return True
    return False


def _default(lowering: _Body, port: ToolInput) -> str:
    """The value a process input takes when no edge feeds it: its default, else none, `[]`. A default that is not
    a JSON value, such as a File, is refused."""
    if port.default is None:
        return '[]'
    if not _plain(port.default):
        lowering.refuse(SophiosErrorCode.NF_DEFAULT, f'input {port.name}: its default is not a JSON value')
        return '[]'
    return groovy.literal(port.default)


def _plain(value: object) -> bool:
    """Whether `value` is JSON: a scalar, or a list or mapping of them."""
    match value:
        case None | bool() | int() | float() | str():
            return True
        case list():
            return all(_plain(item) for item in value)
        case dict():
            return all(isinstance(key, str) and _plain(item) for key, item in value.items())
    return False


@dataclass(frozen=True, slots=True)
class _Entry:
    """An input staged under a name of its own, or as itself, writable or not."""

    name: Text | None
    writable: bool


def _entries(lowering: _Body) -> dict[str, _Entry]:
    """The staged entries that are inputs, by input."""
    need = lowering.body.need(NeedKind.STAGING)
    if need is None or not isinstance(need.body, Staging) or need.body.entries is None:
        return {}
    found: dict[str, _Entry] = {}
    for entry in need.body.entries:
        port = _staged_input(lowering, entry)
        if port is None:
            continue
        if isinstance(entry, Dirent):
            found[port.name] = _Entry(entry.entryname, bool(entry.writable))
        else:
            found[port.name] = _Entry(None, False)
    return found


def _staged_input(lowering: _Body, entry: Staged) -> ToolInput | None:
    """The File or Directory input a staged entry stages, when it is a whole reference to its value; any other
    entry is text, its `.path` or `.basename` among it."""
    reference = _whole(_held(entry))
    if reference is None or reference.part is not Part.VALUE:
        return None
    port = lowering.port(reference.name)
    if port is None or not _is_path(port.type):
        return None
    return port


def _held(entry: Staged) -> Text | None:
    """What a staged entry stages: a Dirent's entry, or a bare text."""
    if isinstance(entry, Dirent):
        return entry.entry
    if isinstance(entry, (Word, Computed)):
        return entry
    return None


def _inputs(lowering: _Body, entries: dict[str, _Entry]) -> tuple[str, ...]:
    """Each input's declaration, a File or Directory staged in a folder of its own, apart from the files the command
    writes, as CWL stages it; each input's Groovy value is set on `lowering`. In a container a Directory is the
    folder the task's link names, which Nextflow mounts, as CWL mounts the folder: a link is not a folder to a
    command that does not follow it."""
    contained = lowering.body.need(NeedKind.CONTAINER) is not None
    declarations: list[str] = []
    for port in lowering.body.inputs:
        name = identifier(port.name)
        inner, optional = without_null(port.type)
        if _is_path(inner) and not optional:
            declarations.append(f"path {name}, stageAs: '.sophios_{name}/*'")
        elif _is_path(inner):
            declarations.append(f"path {name}, arity: '0..*', stageAs: '.sophios_{name}/*'")
        elif _is_paths(inner):
            declarations.append(f"path {name}, arity: '0..*', stageAs: '.sophios_{name}_*/*'")
        else:
            declarations.append(f'val {name}')
        lowering.values[port.name] = name
        if _is_path(inner) and optional and port.name not in entries:
            lowering.values[port.name] = f'sophiosOne({name}, {groovy.string(f"input {port.name}")})'
        if contained and _of_directories(inner):
            lowering.values[port.name] = f'sophiosTarget({lowering.values[port.name]})'
    for port_name, entry in entries.items():
        if entry.name is not None:
            lowering.values[port_name] = lowering.text(entry.name, f'the entry name of {port_name}')
        else:
            lowering.values[port_name] = f'sophiosBasename({identifier(port_name)})'
    return tuple(declarations)


def _of_directories(type_: Type) -> bool:
    """Whether `type_` is a Directory or a list of them."""
    if isinstance(type_, Array) and type_.items is not None:
        return without_null(type_.items)[0] is Atom.DIRECTORY
    return type_ is Atom.DIRECTORY


def _staged(lowering: _Body, entries: dict[str, _Entry]) -> Iterator[str]:
    """The task's lines that make each staged entry: an input linked, or copied where it is writable, under its
    entry's name; a file written from its text."""
    need = lowering.body.need(NeedKind.STAGING)
    if need is None or not isinstance(need.body, Staging):
        return
    if need.body.entries is None:
        lowering.refuse(SophiosErrorCode.NF_FOREIGN_EXPRESSION, f'{need.name} listing is an expression')
        return
    for entry in need.body.entries:
        match entry:
            case Generated(name=name, text=text):
                yield _unless_taken(groovy.string(name))
                yield _written(groovy.string(name), groovy.string(text))
            case Dirent() | Word() if (port := _staged_input(lowering, entry)) is not None:
                operator = 'cp -RL' if entries[port.name].writable else 'ln -s'
                source = identifier(port.name)
                target = lowering.values[port.name]
                yield _unless_taken(target)
                yield f'{operator} ${{sophiosQuote({source})}} ${{sophiosQuote({target})}}'
            case Dirent(entry=held) if _of_files(lowering, held):
                lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                                f'{need.name} entry {_spelled(held)} is an optional input or a list of files')
            case Dirent(entry=held, entryname=None):
                lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{need.name} entry {_spelled(held)} has no name')
            case Dirent(entry=held, entryname=named):
                assert named is not None
                where = f'{need.name} entry {_spelled(named)}'
                target = lowering.text(named, where)
                yield _unless_taken(target)
                yield _written(target, lowering.text(held, where))
            case Computed():
                lowering.text(entry, f'{need.name} entry')
            case _:
                lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{need.name} entry {_spelled(entry)} is no file')


def _of_files(lowering: _Body, text: Text) -> bool:
    """Whether `text` is a whole reference to an input of files that is not one File or Directory."""
    reference = _whole(text)
    port = lowering.port(reference.name) if reference is not None else None
    return port is not None and not _is_path(port.type) and (
        _is_path(without_null(port.type)[0]) or _is_paths(without_null(port.type)[0]))


def _spelled(text: object) -> str:
    """`text` as its author wrote it, in backticks, for a message."""
    if isinstance(text, Word):
        return f'`{text.written or text.text}`'
    if isinstance(text, Computed):
        return f'`{text.text}`'
    return 'of no kind Sophios reads'


def _unless_taken(name: str) -> str:
    """The task's line that stops it when the entry `name`, a Groovy expression, is in its directory already: an
    entry staged twice, or under the name of another."""
    quoted = f'${{sophiosQuote({name})}}'
    return (f'if [ -e {quoted} ] || [ -L {quoted} ]; then echo \'Sophios: an entry already exists in the task '
            f'directory:\' {quoted} >&2; exit 1; fi')


def _written(name: str, text: str) -> str:
    """The task's line that writes `text`, exactly, to the file `name`, each a Groovy expression."""
    return f"printf '%s' ${{sophiosQuote({text})}} > ${{sophiosQuote({name})}}"


def _environment(lowering: _Body) -> Iterator[str]:
    """The task's line that exports each variable the tool sets."""
    need = lowering.body.need(NeedKind.ENVIRONMENT)
    if need is None or not isinstance(need.body, Variables):
        return
    for variable in need.body.entries:
        if not _SHELL_NAME.fullmatch(variable.name):
            lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{need.name} names `{variable.name}`, no shell name')
            continue
        value = lowering.text(variable.value, f'{need.name} {variable.name}')
        yield f'export {variable.name}=${{sophiosQuote({value})}}'


#: Where an argument and an input sort on the command line: position, then arguments first, by index, then inputs,
#: by name.
_Order = tuple[int, int, int | str]


def _command_line(lowering: _Body) -> Iterator[str]:
    """The Groovy that appends each word of the command line to the words, in order."""
    body = lowering.body
    shell = body.need(NeedKind.SHELL) is not None
    base = (body.base,) if isinstance(body.base, str) else body.base or ()
    for word in base:
        yield f'{_WORDS} << sophiosQuote({groovy.string(word)})'
    placed: list[tuple[_Order, list[str]]] = []
    for index, argument in enumerate(body.arguments):
        placed.append(_argument(lowering, index, argument, shell))
    for port in body.inputs:
        if port.placement is not None:
            placed.append(_bound(lowering, port, port.placement, shell))
    for _, lines in sorted(placed, key=lambda item: item[0]):
        yield from lines


def _position(lowering: _Body, placement: Placement, where: str) -> int:
    if isinstance(placement.position, Computed):
        lowering.text(placement.position, f'{where} position')
        return 0
    return placement.position or 0


def _argument(lowering: _Body, index: int, argument: Arg, shell: bool) -> tuple[_Order, list[str]]:
    where = f'argument {index + 1}'
    if not isinstance(argument, Placement):
        return (0, 0, index), _value_from(lowering, Placement(), argument, shell, where)
    order: _Order = (_position(lowering, argument, where), 0, index)
    if argument.value_from is None:
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{where} has no value')
        return order, []
    return order, _value_from(lowering, argument, argument.value_from, shell, where)


def _bound(lowering: _Body, port: ToolInput, placement: Placement, shell: bool) -> tuple[_Order, list[str]]:
    """An input's binding: nothing when it has no value, else its words."""
    where = f'input {port.name}'
    order: _Order = (_position(lowering, placement, where), 1, port.name)
    value = lowering.values[port.name]
    if placement.value_from is None:
        words = _words(lowering, value, port.type, placement, shell, where)
    else:
        words = _value_from(lowering, placement, placement.value_from, shell, where)
    if not words:
        return order, []
    return order, [f'if( {value} != [] && {value} != null ) {{', *(f'    {line}' for line in words), '}']


def _value_from(lowering: _Body, placement: Placement, text: Text, shell: bool, where: str) -> list[str]:
    """The words of a `valueFrom`: a whole reference is the input's value, of its type; other text is one string."""
    reference = _whole(text)
    port = lowering.port(reference.name) if reference is not None and reference.part is Part.VALUE else None
    if port is not None:
        value = lowering.values[port.name]
        words = _words(lowering, value, port.type, placement, shell, where)
        return [f'if( {value} != [] && {value} != null ) {{', *(f'    {line}' for line in words), '}'] if words else []
    return _words(lowering, lowering.text(text, where), Atom.STRING, placement, shell, where)


def _words(lowering: _Body, value: str, type_: Type, placement: Placement, shell: bool, where: str) -> list[str]:
    """The Groovy that appends the words of `value`, of `type_`, as `placement` binds it."""
    inner = without_null(type_)[0]
    quoted = not (shell and placement.shell_quote is False)
    prefix = placement.prefix
    if inner is Atom.BOOLEAN:
        if prefix is None:
            return []
        return [f'if( {value} == true ) {_append(groovy.string(prefix), quoted)}']
    if isinstance(inner, Array):
        lines = [f'if( {value} ) {{']
        if prefix is not None:
            lines.append(f'    {_append(groovy.string(prefix), quoted)}')
        lines.append(f'    {value}.each {{ sophiosItem -> {_append("sophiosItem.toString()", quoted)} }}')
        return [*lines, '}']
    if isinstance(inner, Union) or not isinstance(inner, Atom):
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{where}: a value of this type is not a command-line word')
        return []
    return _scalar(f'{value}.toString()', placement, quoted)


def _scalar(value: str, placement: Placement, quoted: bool) -> list[str]:
    prefix = placement.prefix
    if prefix is None:
        return [_append(value, quoted)]
    if placement.separate is False:
        return [_append(f'{groovy.string(prefix)} + {value}', quoted)]
    return [_append(groovy.string(prefix), quoted), _append(value, quoted)]


def _append(value: str, quoted: bool) -> str:
    return f'{_WORDS} << sophiosQuote({value})' if quoted else f'{_WORDS} << {value}'


def _launched(body: ToolBody) -> str:
    """The text the task's shell runs: the words, or, under `ShellCommandRequirement`, `/bin/sh -c` of them as CWL
    runs them."""
    joined = f"{_WORDS}.join(' ')"
    if body.need(NeedKind.SHELL) is not None:
        return f"'/bin/sh -c ' + sophiosQuote({joined})"
    return joined


def _stream_file(body: ToolBody, stream: Stream) -> Text | None:
    """The file a stream is written to: the one the tool names, else `<stream>.txt` when an output is the stream."""
    named = body.stdout if stream is Stream.STDOUT else body.stderr
    if named is None and any(each.capture is not None and each.capture.stream is stream for each in body.outputs):
        return Word.literal(f'{stream.value}.txt')
    return named


def _redirects(lowering: _Body) -> str:
    """The command's redirects, as task script text."""
    body = lowering.body
    stdin = body.stdin
    read = next((port for port in body.inputs if port.stdin), None)
    if stdin is None and read is not None:
        stdin = Word((Reference(read.name, Part.PATH),))
    redirects = ''
    for operator, text in (('<', stdin), ('>', _stream_file(body, Stream.STDOUT)),
                           ('2>', _stream_file(body, Stream.STDERR))):
        if text is not None:
            redirects += f' {operator} ${{sophiosQuote({lowering.text(text, operator)})}}'
    return redirects


def _output(lowering: _Body, port: ToolOutput) -> Output:
    """A process output: the files its glob or stream matches, made the value its type says."""
    where = f'output {port.name}'
    name = identifier(port.name)
    capture = port.capture
    pattern: Text | None = None
    if capture is not None and capture.stream is not None:
        pattern = _stream_file(lowering.body, capture.stream)
    elif capture is not None:
        pattern = capture.glob
    if capture is None or pattern is None:
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{where} has no glob or stream')
        return Output(port.name, '', '', name)
    if capture.unread_eval is not None:
        lowering.refuse(SophiosErrorCode.NF_FOREIGN_EXPRESSION, f'{where}: outputEval `{capture.unread_eval}`')
    glob = '"' + lowering.gstring(pattern, where) + '"'
    inner, optional = without_null(port.type)
    if capture.output_eval is Collect.TEXT and inner is Atom.STRING and capture.load_contents:
        if optional:
            return Output(port.name, glob, '0..*', name, Taken.TEXT_OR_NONE)
        return Output(port.name, glob, '1', name, Taken.TEXT)
    if capture.output_eval is Collect.FIRST and _is_path(inner):
        if optional:
            return Output(port.name, glob, '0..*', name, Taken.FIRST_OR_NONE)
        return Output(port.name, glob, '1..*', name, Taken.FIRST)
    if capture.output_eval is None and _is_path(inner):
        if optional:
            return Output(port.name, glob, '0..*', name, Taken.ONE)
        return Output(port.name, glob, '1', name)
    if capture.output_eval is None and _is_paths(inner):
        return Output(port.name, glob, '0..*', name)
    lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{where}: a {inner!s} output is not what its glob collects')
    return Output(port.name, '', '', name)


def _folders(body: ToolBody, entries: dict[str, _Entry]) -> frozenset[str]:
    """The inputs that are output folders: a Directory staged writable whose name a Directory output's glob holds."""
    globbed = {name for port in body.outputs if without_null(port.type)[0] is Atom.DIRECTORY
               and port.capture is not None and isinstance(port.capture.glob, Word) for name in port.capture.glob.names}
    return frozenset(port.name for port in body.inputs if port.name in globbed and port.type is Atom.DIRECTORY
                     and port.name in entries and entries[port.name].writable)


def tolerated(lowered: Command, codes: tuple[int, ...]) -> Command:
    """`lowered` under partial failure, as CWL runs a tool given `codes` as its success codes: an exit with one of
    them is a success, and each output the task wrote none of its files for is none."""
    outputs = tuple(output.tolerant() for output in lowered.outputs)
    return replace(lowered, outputs=outputs, tolerated=tuple(code for code in codes if code != 0))


def _tolerating(line: str, codes: tuple[int, ...]) -> str:
    """The task's line that runs `line`, then ends it as a success when it exits with one of `codes`."""
    if not codes:
        return line
    cases = '|'.join(str(code) for code in codes)
    status = groovy.fragment(f'sophios_status=$?; case $sophios_status in {cases}) ;; *) exit $sophios_status ;; esac')
    return f'{line} || {{ {status}; }}'


def render(name: str, lowered: Command, image: Image | None, resources: Resources | None, gpus: Gpus | None,
           engine: Engine) -> str:
    """The process `name` of a tool step's pieces, for `engine` to run its container. Its first input is the index of
    its task among the step's, and each output emits it beside what the task made, for a scatter to gather in
    order."""
    sections = [[f'    {directive}' for directive in _directives(image, resources, gpus, engine)]]
    sections.append(['    input:', f'    val {INDEX}', *(f'    {declaration}' for declaration in lowered.declarations)])
    if lowered.outputs:
        emitted = [f"    tuple val({INDEX}), path({output.glob}, arity: '{output.arity}'), emit: {output.emit}"
                   for output in lowered.outputs]
        sections.append(['    output:', *emitted])
    script = list(lowered.setup)
    command_line = lowered.line
    if image is not None:
        if engine == 'singularity':
            script.insert(0, groovy.fragment(_TASK_HOME))
        script.append(groovy.fragment(_RUNSCRIPT_READ if engine == 'singularity' else _ENTRYPOINT_READ))
        command_line = groovy.fragment(_ENTRYPOINT_WORDS) + command_line
    script.append(_tolerating(command_line, lowered.tolerated))
    sections.append(['    script:', *(f'    {line}' for line in lowered.groovy), '    """', *script, '    """'])
    body = '\n\n'.join('\n'.join(section) for section in sections if section)
    return f'process {name} {{\n{body}\n}}'


def _directives(image: Image | None, resources: Resources | None, gpus: Gpus | None, engine: Engine) -> list[str]:
    directives: list[str] = []
    if image is not None:
        directives.append(f'container {groovy.string(image.name)}')
        if engine == 'docker':
            directives.extend(_docker_entrypoint(image.name))
        elif gpus is not None:
            directives.append("containerOptions '--nv'")
    if resources is not None and resources.cpus is not None:
        directives.append(f'cpus {resources.cpus}')
    if resources is not None and resources.memory_mb is not None:
        directives.append(f"memory '{resources.memory_mb} MB'")
    if gpus is not None:
        directives.append(f'accelerator {gpus.count}')
    return directives


def _docker_entrypoint(image: str) -> list[str]:
    """The directives that clear the image's ENTRYPOINT for the task's script, and, on the host before the task,
    write its words for the script to run the command after."""
    quoted = "'" + image.replace("'", "'\"'\"'") + "'"
    template = "'{{range .Config.Entrypoint}}{{.}}{{\"\\x00\"}}{{end}}'"
    before = (f'docker image inspect {quoted} > /dev/null 2>&1 || docker pull -q {quoted} > /dev/null; '
              f'docker image inspect --format {template} {quoted} > {_ENTRYPOINT_FILE}')
    return ['containerOptions "--entrypoint \'\'"', f'beforeScript {groovy.string(before)}']
