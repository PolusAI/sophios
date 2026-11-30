"""One tool step as one DSL2 process: the body's command line, streams, outputs, staging and environment as the
`Command` piece, and the process text `assemble` writes from a step's pieces.

The command line is built as CWL builds it: the base command, then each argument and each bound input in order of
position, an argument before an input at one position, inputs by name; a value is its words, each one shell word
unless `shellQuote: false` under `ShellCommandRequirement` leaves it as written.
"""
import posixpath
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
from ...lang.types import (
    Atom, Bag, Directory, Enum, File, List, Record, Type, Union, Unknown, type_name, without_null,
)
from . import groovy
from .names import clashes, identifier
from .pieces import Command, Gpus, Image, Output, Piece, Resources, Taken

#: What runs a process's containers.
Engine = Literal['docker', 'singularity']

#: What a value of an input is, inside text, as CWL writes it there too.
_IN_TEXT: Final = frozenset({Atom.STRING, Atom.BOOL, Atom.INT, Atom.FLOAT})
#: What a bound scalar or each item of a bound list is, as one command-line word, besides a File or Directory.
_WORD: Final = frozenset({Atom.STRING, Atom.INT, Atom.FLOAT})
#: What the names of the pipeline's own files in a task directory start with: each input's stage folder and the
#: entrypoint file.
_OWN_PREFIX: Final = '.sophios'
_SHELL_NAME: Final = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
#: The input that holds a task's index among its step's tasks.
INDEX: Final = 'sophios_index'
_WORDS: Final = 'sophios_words'
_COMMAND: Final = 'sophios_command'
_ENTRYPOINT_FILE: Final = '.sophios-entrypoint'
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
    return isinstance(type_, (File, Directory))


def _is_paths(type_: Type) -> bool:
    return isinstance(type_, (List, Bag)) and _is_path(without_null(type_.items)[0])


def _is_word(type_: Type) -> bool:
    """Whether a value of `type_` is one command-line word."""
    return type_ in _WORD or _is_path(type_)


@dataclass(slots=True)
class _Body:
    """A body being lowered: the Groovy value of each input, and what it refuses so far."""

    body: ToolBody
    values: dict[str, str] = field(default_factory=dict)
    refused: list[Diagnostic] = field(default_factory=list)
    #: The inputs staged under a name of their own, which no text may read: cwltool reads the input's own name in
    #: the listing, which it evaluates before it stages, and the staged one elsewhere.
    renamed: dict[str, Text] = field(default_factory=dict)

    def refuse(self, code: SophiosErrorCode, message: str) -> None:
        """Refuse what `message` names, once however often it is met."""
        diagnostic = Diagnostic(Severity.ERROR, code, message, fix=code.explanation.fix)
        if diagnostic not in self.refused:
            self.refused.append(diagnostic)

    def port(self, name: str) -> ToolInput | None:
        return next((each for each in self.body.inputs if each.name == name), None)

    def value(self, name: str, where: str) -> str:
        """The Groovy value of input `name`; one staged under a name of its own is refused."""
        if name in self.renamed:
            self.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                        f'{where} reads input {name}, which is staged as {_spelled(self.renamed[name])}: name the entry '
                        'by its entryname')
        return self.values[name]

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
        """`text` as the inside of a GString, a glob that matches what CWL's matches: each part, a value at run time
        among them, with a backslash and a brace escaped, which a CWL glob takes as they are, and `**` as one `*`,
        which a CWL glob does not take across folders."""
        if isinstance(text, Computed):
            self.refuse(SophiosErrorCode.NF_FOREIGN_EXPRESSION, f'{where}: `{text.text}` is an expression')
            return ''
        whole = _whole(text) is not None
        parts: list[str] = []
        for part in text.parts:
            if isinstance(part, str):
                parts.append(groovy.fragment(groovy.glob(part)))
            else:
                parts.append('${sophiosGlob(' + self.reference(part, whole, where) + ')}')
        return ''.join(parts)

    def reference(self, reference: Reference, whole: bool, where: str) -> str:
        """A reference as Groovy text. An input with no value is `null` inside other text, as CWL writes it; as the
        whole text, or as its path or basename, it stops the task, as CWL fails the job."""
        port = self.port(reference.name)
        if port is None:
            self.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{where}: no input is named {reference.name}')
            return "''"
        inner, optional = without_null(port.type)
        if reference.part is not Part.VALUE and not _is_path(inner):
            described = type_name(inner)
            self.refuse(SophiosErrorCode.NF_TOOL_TEXT,
                        f'{where}: input {port.name} is of type {described}, which has no {reference.part.value}')
            return "''"
        if reference.part is Part.VALUE and not (inner in _IN_TEXT or isinstance(inner, Enum)):
            self.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                        f'{where}: input {port.name} is of type {type_name(inner)}, which CWL writes in text as JSON')
            return "''"
        value = self.value(port.name, where)
        if optional:
            if reference.part is Part.VALUE and not whole:
                return f'sophiosText({value})'
            value = f'sophiosGiven({value}, {groovy.string(port.name)})'
        if reference.part is Part.BASENAME:
            return f'sophiosBasename({value})'
        return f'{value}.toString()'

    def require_string(self, text: Text, where: str) -> None:
        """Refuse `text` where CWL takes a string, as a stream's, a glob's, an entry's or a variable's, when it is a
        whole reference to a number or a boolean, as cwltool refuses it."""
        reference = _whole(text)
        port = self.port(reference.name) if reference is not None and reference.part is Part.VALUE else None
        if port is None:
            return
        inner = without_null(port.type)[0]
        if inner in _IN_TEXT and inner is not Atom.STRING:
            self.refuse(SophiosErrorCode.NF_TOOL_TEXT,
                        f'{where}: input {port.name} is of type {type_name(inner)}, not a string')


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
    container = body.need(NeedKind.CONTAINER)
    shell = body.need(NeedKind.SHELL)
    if container is not None and not _always_words(lowering):
        lowering.refuse(SophiosErrorCode.NF_EMPTY_COMMAND, "the command can be empty, which runs the image's CMD")
    if container is not None and shell is not None:
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{shell.name} beside {container.name}: cwltool gives the '
                        "image's ENTRYPOINT the command's shell text, which it quotes otherwise than the pipeline")
    entries = _entries(lowering)
    _refuse_linked_streams(lowering, entries)
    declarations = _inputs(lowering, entries)
    setup = (*_staged(lowering, entries), *_environment(lowering))
    groovy_lines = (f'def {_WORDS} = []', *_command_line(lowering),
                    f'def {_COMMAND} = {_launched(body)}')
    line = '${' + _COMMAND + '}' + _redirects(lowering, entries)
    outputs = tuple(_output(lowering, port) for port in body.outputs)
    defaults = tuple(_default(lowering, port) for port in body.inputs)
    if lowering.refused:
        return Refusals(tuple(lowering.refused))
    ports = tuple(port.name for port in body.inputs)
    return (Command(ports, declarations, defaults, outputs, groovy_lines, setup, line, _folders(body, entries)),)


def _always_words(lowering: _Body) -> bool:
    """Whether the command line has a word whatever the inputs: a base command, or an argument or a bound input that
    always gives one."""
    body = lowering.body
    if body.base:
        return True
    for argument in body.arguments:
        text = argument.value_from if isinstance(argument, Placement) else argument
        if text is not None and _always_word(lowering, text):
            return True
    for port in body.inputs:
        placement = port.placement
        if placement is None or not _one_word(port):
            continue
        if placement.value_from is None or _always_word(lowering, placement.value_from):
            return True
    return False


def _always_word(lowering: _Body, text: Text) -> bool:
    """Whether a value gives a word whatever the inputs: text that is not one reference whole, or one to a required
    input of one word."""
    reference = _whole(text)
    if reference is None:
        return True
    port = lowering.port(reference.name)
    return port is not None and _one_word(port)


def _one_word(port: ToolInput) -> bool:
    """Whether a value of `port` is always one word: it is required and neither a flag nor a list."""
    inner, optional = without_null(port.type)
    if optional or inner is Atom.BOOL:
        return False
    return isinstance(inner, (Atom, Unknown)) or _is_path(inner)


def _default(lowering: _Body, port: ToolInput) -> str:
    """The value a process input takes when no edge feeds it: its default, else none, `[]`. A default that is not
    a JSON value the pipeline writes as cwltool does, such as a File, is refused."""
    if port.default is None:
        return '[]'
    if not _plain(port.default):
        lowering.refuse(SophiosErrorCode.NF_DEFAULT,
                        f'input {port.name}: its default is not a JSON value the pipeline writes as cwltool does')
        return '[]'
    return groovy.literal(port.default)


def _plain(value: object) -> bool:
    """Whether `value` is JSON the pipeline writes as cwltool does: a scalar, each float in the text both write, or a
    list or mapping of them."""
    match value:
        case None | bool() | int() | str():
            return True
        case float():
            return groovy.written_alike(value)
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
        if port.name in found:
            lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{need.name} stages input {port.name} twice')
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


def _path_key(text: Text) -> str | None:
    """`text` as a normalised path, each reference a mark no literal holds; None for an expression."""
    if not isinstance(text, Word):
        return None
    spelled = []
    for part in text.parts:
        if isinstance(part, str):
            spelled.append(part)
        else:
            spelled.append(f'\x00{part.name}\x00{part.part}\x00')
    return posixpath.normpath(''.join(spelled))


def _refuse_linked_streams(lowering: _Body, entries: dict[str, _Entry]) -> None:
    """Refuse a stdout or stderr at or inside the name an entry links its input under: the task would write
    through the link into what the input names."""
    for stream in Stream:
        written = _stream_file(lowering.body, stream)
        path = _path_key(written) if written is not None else None
        if path is None:
            continue
        for port_name, entry in entries.items():
            if entry.writable:
                continue
            name = entry.name if entry.name is not None else Word((Reference(port_name, Part.BASENAME),))
            linked = _path_key(name)
            if linked is not None and (path == linked or path.startswith(f'{linked}/')):
                lowering.refuse(SophiosErrorCode.NF_WRITE_THROUGH_STAGED,
                                f'{stream.value} writes through the link input {port_name} is staged under')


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
            declarations.append(f"path {name}, arity: '0..*', stageAs: '.sophios_{name}-*/*'")
        else:
            unstaged = _unstaged(inner)
            if unstaged is not None:
                lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'input {port.name} {unstaged}')
            declarations.append(f'val {name}')
        lowering.values[port.name] = name
        if _is_path(inner) and optional and port.name not in entries:
            lowering.values[port.name] = f'sophiosOne({name}, {groovy.string(f"input {port.name}")})'
        if contained and _of_directories(inner):
            lowering.values[port.name] = f'sophiosTarget({lowering.values[port.name]})'
    renamed = {port_name: entry.name for port_name, entry in entries.items()
               if entry.name is not None and _whole(entry.name) != Reference(port_name, Part.BASENAME)}
    for port_name, entry in entries.items():
        lowering.renamed = {name: text for name, text in renamed.items() if name != port_name}
        if entry.name is not None:
            lowering.values[port_name] = _task_name(lowering, entry.name, f'the entry name of {port_name}')
        else:
            lowering.values[port_name] = f'sophiosBasename({identifier(port_name)})'
    lowering.renamed = renamed
    return tuple(declarations)


def _of_directories(type_: Type) -> bool:
    """Whether `type_` is a Directory or a list of them."""
    if isinstance(type_, (List, Bag)):
        return isinstance(without_null(type_.items)[0], Directory)
    return isinstance(type_, Directory)


def _unstaged(type_: Type) -> str | None:
    """Why a task given a value of `type_` as it is would not run as under CWL; None when it would."""
    match type_:
        case File() | Directory():
            return 'holds a File or Directory where the task would not have it staged'
        case Record():
            return 'is a record, whose fields the target does not bind or stage'
        case List(items=items) | Bag(items=items):
            return _unstaged(items)
        case Union(members=members):
            return next((reason for reason in map(_unstaged, members) if reason is not None), None)
        case Atom() | Enum():
            return None
    return f'is of type {type_name(type_)}, which may be a File the task would not have staged'


def _task_name(lowering: _Body, text: Text, where: str) -> str:
    """`text` as the name of a file the task makes in its directory, a stream's or an entry's, as a Groovy
    expression. A name outside the directory or holding an input's path, which is absolute, is refused, as cwltool
    refuses it; so is one in a folder, which the task does not make, or among the pipeline's own names. A name that
    holds an input's value is judged so at run time, when the task stops on it."""
    if isinstance(text, Word):
        paths = _paths(text)
        spelled = _marked(text)
        segments = spelled.split('/')
        named = [segment for segment in segments if segment not in ('', '.')]
        if paths:
            lowering.refuse(SophiosErrorCode.NF_TOOL_TEXT,
                            f'{where} holds the path of input {paths[0]}, which is absolute')
        elif spelled.startswith('/') or '..' in segments or not named:
            lowering.refuse(SophiosErrorCode.NF_TOOL_TEXT,
                            f'{where} {_spelled(text)} is no name inside the task directory')
        elif len(named) > 1:
            lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{where} {_spelled(text)} is in a folder')
        elif named[0].startswith(_OWN_PREFIX):
            lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                            f'{where} {_spelled(text)} starts with {_OWN_PREFIX}, as the pipeline\'s own names do')
    lowering.require_string(text, where)
    name = lowering.text(text, where)
    if isinstance(text, Word) and text.names:
        return f'sophiosTaskName({name}, {groovy.string(where)})'
    return name


def _paths(text: Text) -> list[str]:
    """The inputs whose path `text` holds."""
    if not isinstance(text, Word):
        return []
    return [part.name for part in text.parts if isinstance(part, Reference) and part.part is Part.PATH]


def _staged(lowering: _Body, entries: dict[str, _Entry]) -> Iterator[str]:
    """The task's lines that make each staged entry: an input linked, or copied where it is writable, under its
    entry's name; a file written from its text."""
    need = lowering.body.need(NeedKind.STAGING)
    if need is None or not isinstance(need.body, Staging):
        return
    if need.body.entries is None:
        lowering.refuse(SophiosErrorCode.NF_FOREIGN_EXPRESSION, f'{need.name} listing is an expression')
        return
    names: set[str] = set()
    for entry in need.body.entries:
        match entry:
            case Generated(name=name, text=text):
                _refuse_nul(lowering, name, f'{need.name} entry name')
                _refuse_nul(lowering, text, f'{need.name} entry {name}')
                _refuse_named_twice(lowering, names, Word.literal(name), need.name)
                target = _task_name(lowering, Word.literal(name), f'{need.name} entry name')
                yield _unless_taken(target)
                yield _written(target, groovy.string(text))
            case Dirent() | Word() if (port := _staged_input(lowering, entry)) is not None:
                if isinstance(entry, Dirent) and entry.entryname is not None:
                    _refuse_named_twice(lowering, names, entry.entryname, need.name)
                operator = 'cp -RL' if entries[port.name].writable else 'ln -s'
                source = identifier(port.name)
                target = lowering.values[port.name]
                yield _unless_taken(target)
                yield f'{operator} ${{sophiosQuote({source})}} ${{sophiosQuote({target})}}'
            case Dirent(entry=held) if _of_files(lowering, held):
                lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                                f'{need.name} entry {_spelled(held)} is an optional input or a list of files')
            case Dirent(entry=held) if _of_optional(lowering, held):
                lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                                f'{need.name} entry {_spelled(held)} is an optional input, whose none cwltool leaves '
                                'out and the task stops at')
            case Dirent(entry=held, entryname=None):
                lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{need.name} entry {_spelled(held)} has no name')
            case Dirent(entry=held, entryname=named):
                assert named is not None
                _refuse_named_twice(lowering, names, named, need.name)
                where = f'{need.name} entry {_spelled(named)}'
                _refuse_relative_paths(lowering, held, where)
                target = _task_name(lowering, named, f'{need.name} entry name')
                yield _unless_taken(target)
                yield _written(target, lowering.text(held, where))
            case Computed():
                lowering.text(entry, f'{need.name} entry')
            case _:
                lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{need.name} entry {_spelled(entry)} is no file')


def _refuse_named_twice(lowering: _Body, names: set[str], name: Text, listing: str) -> None:
    """Refuse an entry named as one before it, when both names are literal, as cwltool refuses it; `names` holds
    each literal name met so far."""
    if not isinstance(name, Word) or name.names:
        return
    key = posixpath.normpath(_marked(name))
    if key in names:
        lowering.refuse(SophiosErrorCode.NF_TOOL_TEXT, f'{listing} lists two entries named {_spelled(name)}')
    names.add(key)


def _of_files(lowering: _Body, text: Text) -> bool:
    """Whether `text` is a whole reference to an input of files that is not one File or Directory."""
    reference = _whole(text)
    port = lowering.port(reference.name) if reference is not None else None
    return port is not None and not _is_path(port.type) and (
        _is_path(without_null(port.type)[0]) or _is_paths(without_null(port.type)[0]))


def _of_optional(lowering: _Body, text: Text) -> bool:
    """Whether `text` is a whole reference to the value of an optional input."""
    reference = _whole(text)
    if reference is None or reference.part is not Part.VALUE:
        return False
    port = lowering.port(reference.name)
    return port is not None and without_null(port.type)[1]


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


def _refuse_relative_paths(lowering: _Body, text: Text, where: str) -> None:
    """Refuse text that holds the path of a File or Directory input, which the pipeline gives relative to the task
    directory and cwltool absolute."""
    for name in _paths(text):
        port = lowering.port(name)
        if port is not None and _is_path(without_null(port.type)[0]):
            lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{where} holds the path of input {name}, which the '
                            'pipeline gives relative to the task directory and cwltool absolute')


def _environment(lowering: _Body) -> Iterator[str]:
    """The task's line that exports each variable the tool sets."""
    need = lowering.body.need(NeedKind.ENVIRONMENT)
    if need is None or not isinstance(need.body, Variables):
        return
    for variable in need.body.entries:
        if not _SHELL_NAME.fullmatch(variable.name):
            lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{need.name} names `{variable.name}`, no shell name')
            continue
        where = f'{need.name} {variable.name}'
        lowering.require_string(variable.value, where)
        _refuse_relative_paths(lowering, variable.value, where)
        value = lowering.text(variable.value, where)
        yield f'export {variable.name}=${{sophiosQuote({value})}}'


#: Where an argument and an input sort on the command line: position, then arguments first, by index, then inputs,
#: by name.
_Order = tuple[int, int, int | str]


def _command_line(lowering: _Body) -> Iterator[str]:
    """The Groovy that appends each word of the command line to the words, in order."""
    body = lowering.body
    shell = body.need(NeedKind.SHELL) is not None
    base = (body.base,) if isinstance(body.base, str) else body.base or ()
    if base and base[0] == '':
        lowering.refuse(SophiosErrorCode.NF_TOOL_TEXT, 'baseCommand is empty')
    for word in base:
        _refuse_nul(lowering, word, 'baseCommand')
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
    _refuse_separate_alone(lowering, argument, where)
    if argument.value_from is None:
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{where} has no value')
        return order, []
    return order, _value_from(lowering, argument, argument.value_from, shell, where)


def _bound(lowering: _Body, port: ToolInput, placement: Placement, shell: bool) -> tuple[_Order, list[str]]:
    """An input's binding: nothing when it has no value, else its words."""
    where = f'input {port.name}'
    order: _Order = (_position(lowering, placement, where), 1, port.name)
    _refuse_separate_alone(lowering, placement, where)
    value = lowering.value(port.name, where)
    given = f'{value} != [] && {value} != null'
    if placement.value_from is None:
        words = _words(lowering, value, port.type, placement, shell, where)
    elif isinstance(without_null(port.type)[0], (List, Bag)):
        _refuse_optional_list(lowering, port, where)
        given = f'{value} != null'
        words = _value_from(lowering, placement, placement.value_from, shell, where)
    else:
        words = _value_from(lowering, placement, placement.value_from, shell, where)
    if not words:
        return order, []
    return order, [f'if( {given} ) {{', *(f'    {line}' for line in words), '}']


def _refuse_separate_alone(lowering: _Body, placement: Placement, where: str) -> None:
    """Refuse `separate: false` with no prefix, as cwltool refuses it, and a prefix with a NUL byte."""
    if placement.separate is False and placement.prefix is None:
        lowering.refuse(SophiosErrorCode.NF_TOOL_TEXT, f'{where}: separate is false and there is no prefix')
    if placement.prefix is not None:
        _refuse_nul(lowering, placement.prefix, f'{where}: its prefix')


def _refuse_nul(lowering: _Body, text: str, where: str) -> None:
    """Refuse literal text with a NUL byte, which the task's script cannot hold."""
    if '\x00' in text:
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{where} holds a NUL byte')


def _refuse_optional_list(lowering: _Body, port: ToolInput, where: str) -> None:
    """Refuse an optional list a valueFrom reads, which CWL tells from an empty one and the pipeline does not."""
    if without_null(port.type)[1]:
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                        f'{where}: a valueFrom reads the optional list {port.name}, whose none is an empty list here')


def _value_from(lowering: _Body, placement: Placement, text: Text, shell: bool, where: str) -> list[str]:
    """The words of a `valueFrom`: a whole reference is the input's value, of its type; other text is one string."""
    reference = _whole(text)
    port = lowering.port(reference.name) if reference is not None and reference.part is Part.VALUE else None
    if port is not None and isinstance(without_null(port.type)[0], (List, Bag)):
        return _listed(lowering, port, placement, shell, where)
    if port is not None:
        value = lowering.value(port.name, where)
        words = _words(lowering, value, port.type, placement, shell, where)
        return [f'if( {value} != [] && {value} != null ) {{', *(f'    {line}' for line in words), '}'] if words else []
    return _words(lowering, lowering.text(text, where), Atom.STRING, placement, shell, where)


def _listed(lowering: _Body, port: ToolInput, placement: Placement, shell: bool, where: str) -> list[str]:
    """The words of a valueFrom that is a whole list, as cwltool writes them: the prefix, even before an empty list,
    then each item."""
    _refuse_optional_list(lowering, port, where)
    inner = without_null(port.type)[0]
    if not isinstance(inner, (List, Bag)) or not _is_word(inner.items):
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                        f'{where}: a list of {_items(inner)} is not a list of command-line words')
        return []
    quoted = not (shell and placement.shell_quote is False)
    lines = [_append(groovy.string(placement.prefix), quoted)] if placement.prefix else []
    item = _append('sophiosItem.toString()', quoted)
    return [*lines, f'{lowering.values[port.name]}.each {{ sophiosItem -> {item} }}']


def _items(type_: Type) -> str:
    """What a list of `type_` holds, named in a message."""
    if isinstance(type_, (List, Bag)):
        return type_name(type_.items)
    return 'no type'


def _words(lowering: _Body, value: str, type_: Type, placement: Placement, shell: bool, where: str) -> list[str]:
    """The Groovy that appends the words of `value`, of `type_`, as `placement` binds it."""
    inner = without_null(type_)[0]
    quoted = not (shell and placement.shell_quote is False)
    prefix = placement.prefix
    if inner is Atom.BOOL:
        if not prefix:
            return []
        return [f'if( {value} == true ) {_append(groovy.string(prefix), quoted)}']
    if isinstance(inner, (List, Bag)) and _is_word(inner.items) and not quoted:
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                        f'{where}: shellQuote is false on a list, whose items cwltool quotes and the pipeline would not')
        return []
    if isinstance(inner, (List, Bag)) and _is_word(inner.items):
        lines = [f'if( {value} ) {{']
        if prefix:
            lines.append(f'    {_append(groovy.string(prefix), quoted)}')
        lines.append(f'    {value}.each {{ sophiosItem -> {_append("sophiosItem.toString()", quoted)} }}')
        return [*lines, '}']
    if isinstance(inner, (List, Bag)):
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                        f'{where}: a list of {_items(inner)} is not a list of command-line words')
        return []
    if not _is_word(inner):
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                        f'{where}: a value of type {type_name(inner)} is not a command-line word')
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


def _redirects(lowering: _Body, entries: dict[str, _Entry]) -> str:
    """The command's redirects, as task script text."""
    body = lowering.body
    redirects = ''
    stdin = _stdin(lowering, entries)
    if stdin is not None:
        redirects += f' < ${{sophiosQuote({stdin})}}'
    for operator, stream in (('>', Stream.STDOUT), ('2>', Stream.STDERR)):
        text = _stream_file(body, stream)
        if text is not None:
            redirects += f' {operator} ${{sophiosQuote({_task_name(lowering, text, stream.value)})}}'
    return redirects


def _stdin(lowering: _Body, entries: dict[str, _Entry]) -> str | None:
    """The file the command reads on stdin, as a Groovy expression: the path of a File input, which CWL stages; any
    other text is refused, as cwltool finds no staged file of it, and so is an input staged writable, as cwltool
    gives the command the input and the pipeline its copy."""
    body = lowering.body
    text = body.stdin
    read = next((port for port in body.inputs if port.stdin), None)
    if text is None and read is not None:
        text = Word((Reference(read.name, Part.PATH),))
    if text is None:
        return None
    if isinstance(text, Computed):
        return lowering.text(text, 'stdin')
    reference = _whole(text)
    port = lowering.port(reference.name) if reference is not None and reference.part is Part.PATH else None
    if port is None or not isinstance(without_null(port.type)[0], File):
        lowering.refuse(SophiosErrorCode.NF_TOOL_TEXT, f'stdin {_spelled(text)} is not the path of a File input')
        return "''"
    if port.name in entries and entries[port.name].writable:
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                        f'stdin {_spelled(text)} reads input {port.name}, which is staged writable')
    return lowering.text(text, 'stdin')


def _output(lowering: _Body, port: ToolOutput) -> Output:
    """A process output: the files its glob or stream matches, made the value its type says."""
    where = f'output {port.name}'
    name = identifier(port.name)
    capture = port.capture
    pattern: Text | None = None
    if capture is not None and capture.stream is not None:
        pattern = _stream_file(lowering.body, capture.stream)
    elif capture is not None and capture.glob is not None:
        pattern = capture.glob
        _refuse_absolute_glob(lowering, pattern, where)
        _refuse_unmatched_glob(lowering, pattern, where)
        lowering.require_string(pattern, where)
    if capture is None or pattern is None:
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{where} has no glob or stream')
        return Output(port.name, '', '', name)
    if capture.unread_eval is not None:
        lowering.refuse(SophiosErrorCode.NF_FOREIGN_EXPRESSION, f'{where}: outputEval `{capture.unread_eval}`')
    glob = '"' + lowering.gstring(pattern, where) + '"'
    inner, optional = without_null(port.type)
    if capture.output_eval is Collect.TEXT and inner is Atom.STRING and capture.load_contents:
        _refuse_collecting_glob(lowering, pattern, where)
        return Output(port.name, glob, '1..*', name, Taken.TEXT)
    if capture.load_contents:
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                        f'{where}: loadContents gives a File its contents, which the pipeline does not')
        return Output(port.name, '', '', name)
    directory = isinstance(inner, Directory) or (isinstance(inner, (List, Bag)) and isinstance(inner.items, Directory))
    if capture.output_eval is Collect.FIRST and _is_path(inner):
        _refuse_collecting_glob(lowering, pattern, where)
        return Output(port.name, glob, '1..*', name, Taken.FIRST, directory)
    if capture.output_eval is None and _is_path(inner):
        if optional:
            return Output(port.name, glob, '0..*', name, Taken.ONE, directory)
        return Output(port.name, glob, '1', name, directory=directory)
    if capture.output_eval is None and _is_paths(inner):
        if optional:
            lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{where}: an optional list of files, which cwltool gives as '
                            'null where its glob matches nothing, and the pipeline as an empty list')
        _refuse_collecting_glob(lowering, pattern, where)
        return Output(port.name, glob, '0..*', name, directory=directory)
    lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                    f'{where}: a {type_name(port.type)} output is not what its glob collects')
    return Output(port.name, '', '', name)


def _refuse_absolute_glob(lowering: _Body, glob: Text, where: str) -> None:
    """Refuse a glob that starts with `/` or holds an input's path, which is absolute, as cwltool refuses it."""
    if _paths(glob):
        lowering.refuse(SophiosErrorCode.NF_TOOL_TEXT, f'{where}: the glob holds an input\'s path, which is absolute')
    if isinstance(glob, Word) and _marked(glob).startswith('/'):
        lowering.refuse(SophiosErrorCode.NF_TOOL_TEXT, f'{where}: the glob {_spelled(glob)} is absolute')


def _marked(text: Word) -> str:
    """`text` as written, each reference a NUL byte, which no literal holds."""
    return ''.join(part if isinstance(part, str) else '\x00' for part in text.parts)


#: What the names of the files Nextflow and the pipeline keep in a task directory start with.
_TASK_FILES: Final = ('.command.', '.exitcode', _OWN_PREFIX)


def _refuse_collecting_glob(lowering: _Body, glob: Text, where: str) -> None:
    """Refuse the glob of an output that takes several files, or the first, where the pipeline would match other
    files than cwltool: through a `.` or `..` segment or a trailing `/`; through a folder that is a pattern, which
    matches hidden folders, the pipeline's own among them; a pattern in a folder whose glob has a hidden part, which
    the pipeline matches otherwise; or among the files Nextflow and the pipeline keep in the task directory, which a
    glob starting with a dot or an input's value may match."""
    if not isinstance(glob, Word):
        return
    marked = _marked(glob)
    if marked.startswith('/'):
        return
    segments = marked.split('/')
    if any(segment in ('', '.', '..') for segment in segments):
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                        f'{where}: the glob {_spelled(glob)} has a `.` or `..` segment or a trailing `/`')
        return
    if any(_wild(segment) for segment in segments[:-1]):
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                        f'{where}: a folder of the glob {_spelled(glob)} is a pattern, which may match hidden folders')
        return
    hidden = any(segment.startswith(('.', '\x00')) for segment in segments)
    if len(segments) > 1 and _wild(segments[-1]) and hidden:
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE,
                        f'{where}: the glob {_spelled(glob)} is a pattern in a folder with a hidden part')
        return
    head = re.split(r'[*?[\x00]', segments[0])[0]
    if segments[0].startswith('\x00') or (head.startswith('.') and any(
            name.startswith(head) or head.startswith(name) for name in _TASK_FILES)):
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f"{where}: the glob {_spelled(glob)} may match the files "
                        "Nextflow and the pipeline keep in the task directory")


def _wild(segment: str) -> bool:
    """Whether a segment of a glob, as `_marked` spells it, is a pattern: a wildcard, or an input's value, which may
    hold one."""
    return re.search(r'[*?[\x00]', segment) is not None


def _refuse_unmatched_glob(lowering: _Body, glob: Text, where: str) -> None:
    """Refuse a glob the pipeline would not match as cwltool does: the task directory itself, which holds the
    pipeline's own files, or an optional input with no default whole, whose none cwltool matches no file by and the
    task stops at."""
    if _path_key(glob) == '.':
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{where}: the glob is the task directory')
    reference = _whole(glob)
    port = lowering.port(reference.name) if reference is not None else None
    if port is not None and port.default is None and without_null(port.type)[1]:
        lowering.refuse(SophiosErrorCode.NF_TOOL_SHAPE, f'{where}: the glob is the optional input {port.name}')


def _folders(body: ToolBody, entries: dict[str, _Entry]) -> frozenset[str]:
    """The inputs that are output folders: a Directory staged writable whose name a Directory output's glob holds."""
    globbed = {name for port in body.outputs if isinstance(without_null(port.type)[0], Directory)
               and port.capture is not None and isinstance(port.capture.glob, Word) for name in port.capture.glob.names}
    return frozenset(port.name for port in body.inputs if port.name in globbed and isinstance(port.type, Directory)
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
