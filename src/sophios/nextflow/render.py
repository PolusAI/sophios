"""Deterministic serializers for the supported Nextflow DSL2 subset."""

from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
import re
import shlex
from string import Formatter
from typing import Any, Final

from ..lang.subset import references, source_text
from .expr import (
    CONTROL_ESCAPES, GROOVY_IDENTIFIER, GROOVY_LITERAL, NF_EXPRESSION_FUNCTIONS, groovy_literal, render_groovy,
)
from .model import (
    NF_FLOAT_TEXT_HELPER,
    NF_INPUT_HELPER,
    NF_NEST_HELPER,
    NF_OUTPUT_HELPER,
    NF_OUTPUTS_NAME,
    NF_STEP_INPUT_HELPER,
    ExecutableNextflowWorkflow,
    NF_LOAD_CONTENTS_HELPER,
    NF_LOAD_CONTENTS_LIMIT,
    NF_ENTRY_STAGING_PREFIX,
    NF_ENTRYPOINT_FILE,
    NF_FILE_NAME,
    NF_SCATTER_INDEX_NAME,
    NF_SHELL_QUOTE_HELPER,
    NfArrayBinding,
    NfBasenameReference,
    NfFlag,
    NfIncomingConnection,
    NfInputReference,
    NfLiteral,
    NfOptionalBinding,
    NfPort,
    NfProcess,
    NfProcessConnection,
    NfShellLiteral,
    NfStepInputConnection,
    NfTemplate,
    NfWorkflowInputConnection,
    NfWorkflowOutputConnection,
    edges,
    incoming_connections,
    inputs_read,
    param_channel,
    scatter_edges,
    template_segments,
)


NEXTFLOW_JSON = "nextflow_workflow.json"
NEXTFLOW_SCRIPT = "workflow.nf"
NEXTFLOW_CONFIG = "nextflow.config"
NEXTFLOW_PARAMS = "nextflow_params.json"
# The arity an array-typed path input declares: any number of files, none
# included, always delivered to the script as a list.
NF_ARRAY_PATH_ARITY = "0..*"
NF_STUB_MESSAGE = "Sophios-generated Nextflow does not support dry runs (-stub-run)"
# Every process ends with this stub block, so -stub-run stops at its first task
# instead of running the real command, which a process with no stub would do.
NF_STUB_LINES = (
    "stub:",
    '"""',
    f"echo '{NF_STUB_MESSAGE}' >&2",
    "exit 1",
    '"""',
)
NF_PARSER_MESSAGE = "Sophios-generated Nextflow needs the v2 script parser: unset NXF_SYNTAX_PARSER or set it to v2"
# The entry workflow's first statement. The v1 script parser converts a
# command-line value itself, so '--name 010' arrives as the Integer 10 and the
# entry check cannot tell it from a number; the pipeline stops before any task.
NF_PARSER_CHECK = f"    if( !nextflow.NF.isSyntaxParserV2() )\n        error '{NF_PARSER_MESSAGE}'\n"
NF_SHELL_QUOTE_FUNCTION = f'''def {NF_SHELL_QUOTE_HELPER}(value) {{
    return "'" + value.toString().replace("'", "'\\\"'\\\"'") + "'"
}}'''
# Checks one workflow input value against its declared type when the pipeline
# starts (design §6, Inputs and channels). A value of the declared type
# passes, and a float is finite; a command-line value is text, and text
# converts only when it is exact. A float is an integer or a double: Nextflow
# reads a params-file number with a point or an exponent as a BigDecimal,
# which converts to the nearest double, and a whole number outside the int
# range as a long, wrapped past the long range. A File or Directory is path
# text, or a mapping with a path and, if it has one, the declared class,
# naming an entry of that kind, and the check returns its path text; path
# text that names no entry of that kind stops the run, naming the path. []
# stands for an absent optional value; no path has a lowering of one.
# Anything else stops the run, naming the parameter.
NF_INPUT_FUNCTION = f'''def {NF_INPUT_HELPER}(String name, value, String type) {{
    def item = type.replace('[]', '').replace('?', '')
    if( type.contains('[]') ) {{
        if( value instanceof List )
            return value.collect {{ element -> {NF_INPUT_HELPER}(name, element, item) }}
    }}
    else {{
        def text = value instanceof String
        def path = value instanceof Map && value.getOrDefault('class', item) == item ? value.path : value
        if( type.endsWith('?') && value == [] && !(item in ['File', 'Directory']) )
            return value
        if( item == 'boolean' && value instanceof Boolean || item == 'int' && value instanceof Integer ||
            item == 'float' && (value instanceof Integer || value instanceof Long ||
                value instanceof Double && Double.isFinite(value)) ||
            item == 'string' && text )
            return value
        if( item == 'boolean' && value in ['true', 'false'] )
            return value == 'true'
        if( item == 'int' && text && value ==~ /[+-]?[0-9]+/ &&
            value.toBigInteger() == value.toBigInteger().intValue() )
            return value.toInteger()
        if( item == 'float' && (text && value ==~ /[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]+)?/ ||
            value instanceof BigDecimal) && Double.isFinite(value.toDouble()) )
            return value.toDouble()
        if( item in ['File', 'Directory'] && path instanceof String && path != '' ) {{
            if( item == 'File' ? file(path, glob: false).isFile() : file(path, glob: false).isDirectory() )
                return path
            throw new IllegalArgumentException("Sophios workflow input '" + name + "' must be " + type + "; no " +
                item + " exists at '" + path + "'")
        }}
    }}
    throw new IllegalArgumentException("Sophios workflow input '" + name + "' must be " + type + ", not " +
        value.inspect())
}}'''
# The text a float value reaches a command as: Python's str() (design §6,
# Inputs and channels), which cwltool's text of a job-file float is not. The
# digits are the shortest that read back as the double, nearest it, an even
# last digit on a tie, found from the double's exact binary value with
# BigDecimal, since the JDK's Double.toString is not shortest before JDK 19
# and writes another notation. They are written in decimal for an exponent
# from -4 to 15 and in scientific notation otherwise. An integer value is its
# own text.
NF_FLOAT_TEXT_FUNCTION = f'''def {NF_FLOAT_TEXT_HELPER}(value) {{
    if( !(value instanceof Double) )
        return value.toString()
    def exact = new BigDecimal(value)
    if( exact.signum() == 0 )
        return Math.copySign(1d, value) < 0 ? '-0.0' : '0.0'
    def shortest = (1..17).findResult {{ precision ->
        [java.math.RoundingMode.FLOOR, java.math.RoundingMode.CEILING]
            .collect {{ mode -> exact.round(new java.math.MathContext(precision, mode)) }}
            .findAll {{ digits -> Double.valueOf(digits.toString()).equals(value) }}
            .sort {{ a, b -> (a - exact).abs() <=> (b - exact).abs() ?:
                a.unscaledValue().testBit(0) <=> b.unscaledValue().testBit(0) }}[0]
    }}.stripTrailingZeros()
    def point = shortest.precision() - shortest.scale()
    if( point > -4 && point <= 16 ) {{
        def plain = shortest.toPlainString()
        return plain.contains('.') ? plain : plain + '.0'
    }}
    def digits = shortest.unscaledValue().abs().toString()
    def exponent = point - 1
    return (shortest.signum() < 0 ? '-' : '') + digits[0] + (digits.length() > 1 ? '.' + digits.substring(1) : '') +
        'e' + (exponent < 0 ? '-' : '+') + (Math.abs(exponent) < 10 ? '0' : '') + Math.abs(exponent)
}}'''
# The step-input idioms over one step input's values, in the order it names
# them (design §6, Topology, Step inputs): merge_flattened splices an array
# source's elements, pickValue picks from the joined list with [] as null,
# and a pick that finds no value, or the_only_non_null that finds several,
# stops the run naming the step input.
NF_STEP_INPUT_FUNCTION = f'''def {NF_STEP_INPUT_HELPER}(String name, List values, List arrays, String linkMerge,
    pickValue) {{
    def joined = linkMerge == 'merge_nested' ? values :
        [values, arrays].transpose().collectMany {{ pair -> pair[1] ? pair[0] : [pair[0]] }}
    def present = joined.findAll {{ value -> value != [] }}
    if( pickValue == null )
        return joined
    if( pickValue == 'all_non_null' )
        return present
    if( pickValue == 'first_non_null' && present || pickValue == 'the_only_non_null' && present.size() == 1 )
        return present[0]
    throw new IllegalStateException("Sophios step input " + name + ": " + pickValue + " finds " + present.size() +
        " values that are not null")
}}'''
# CWL v1.2 loadContents semantics, verbatim: read the whole file, fail above
# the byte limit, and decode UTF-8 strictly. CharsetDecoder.decode reports
# malformed input instead of substituting U+FFFD, and getText-style reads
# preserve a trailing newline where shell capture would strip it.
NF_LOAD_CONTENTS_FUNCTION = f'''def {NF_LOAD_CONTENTS_HELPER}(path) {{
    def bytes = path.readBytes()
    if( bytes.length > {NF_LOAD_CONTENTS_LIMIT} )
        throw new IllegalStateException("loadContents requires a UTF-8 text file of \
{NF_LOAD_CONTENTS_LIMIT} bytes or less; '" + path.getName() + "' is " + bytes.length + " bytes")
    try {{
        return java.nio.charset.StandardCharsets.UTF_8.newDecoder()
            .decode(java.nio.ByteBuffer.wrap(bytes)).toString()
    }}
    catch( java.nio.charset.CharacterCodingException e ) {{
        throw new IllegalStateException("loadContents requires a UTF-8 text file; '" \
+ path.getName() + "' is not valid UTF-8")
    }}
}}'''


_IDENTIFIER = GROOVY_IDENTIFIER.pattern
_LITERAL = GROOVY_LITERAL.pattern
# The text each named hole of an idiom holds; a hole of another name holds any text.
_HOLES: Final = {
    "name": _IDENTIFIER, "process": _IDENTIFIER, "emit": _IDENTIFIER, "output": _IDENTIFIER,
    "qualifier": "val|path", "count": "[1-9][0-9]*", "memory": "[0-9]+(?:[.][0-9]+)?",
    "file": NF_FILE_NAME.pattern, "literal": _LITERAL, "prefix": _LITERAL, "type": _LITERAL, "label": _LITERAL,
    "link_merge": _LITERAL,
    "pick_value": f"null|{_LITERAL}", "glob": f'{_LITERAL}|"(?:[^"\\\\]|\\\\.)*"', "operator": "ln -s|cp -RL",
}


class Idiom:
    """One form the renderer writes with holes in it: the renderer fills it and the reader matches it.

    The renderer and the reader encode one subset, so the forms with holes
    are one table both use (design §4.2): ``text`` is a format string, and
    a hole named in ``_HOLES`` holds the text it names. A hole named twice
    holds one value. Each hole is read once, in one atomic group with the
    text after it up to the next hole: it holds the longest text that this
    text follows, and matching never goes back into it, so it is linear in
    the length of the text matched.
    """

    __slots__ = ("text", "pattern")

    def __init__(self, text: str) -> None:
        self.text = text
        pattern = "(?>"
        for literal, hole, _spec, _conversion in Formatter().parse(text):
            pattern += re.escape(literal)
            if hole is not None:
                read = f"(?P={hole})" if f"(?P<{hole}>" in pattern else f"(?P<{hole}>{_HOLES.get(hole, '.*')})"
                pattern += f")(?>{read}"
        self.pattern = re.compile(pattern + ")")

    def fill(self, **holes: object) -> str:
        """The form with each hole filled."""
        return self.text.format(**holes)

    def match(self, text: str) -> dict[str, str] | None:
        """The text of each hole, when ``text`` is this form; None when it is not."""
        found = self.pattern.fullmatch(text)
        return None if found is None else found.groupdict()

    def find(self, text: str) -> list[dict[str, str]]:
        """The text of each hole, for each place in ``text`` that is this form."""
        return [found.groupdict() for found in self.pattern.finditer(text)]


_QUOTE = NF_SHELL_QUOTE_HELPER
_INDEX = NF_SCATTER_INDEX_NAME
#: The ``ext`` carriers (design §4.2), under their CWL names: each CUDA field with the ``NfResources`` field it
#: carries, the names of a process's Directory outputs, and the names of its step-only inputs.
NF_CUDA_CARRIERS: Final = (("cudaVersionMin", "cuda_version_min"), ("cudaComputeCapability", "cuda_compute_capability"))
NF_DIRECTORY_CARRIER: Final = "Directory"
NF_STEP_INPUT_CARRIER: Final = "WorkflowStepInput"


class Idioms:  # pylint: disable=too-few-public-methods
    """The idiom table: each form with holes the renderer writes, which the reader reads back."""

    PROCESS: Final = Idiom("process {name} {{")
    CONTAINER: Final = Idiom("container {literal}")
    CPUS: Final = Idiom("cpus {count}")
    MEMORY: Final = Idiom('memory "{memory} MB"')
    ACCELERATOR: Final = Idiom("accelerator {count}")
    EXT: Final = Idiom("ext {carriers}")
    #: A named argument: an `ext` carrier, or an option of a declaration.
    OPTION: Final = Idiom("{name}: {value}")
    INPUT: Final = Idiom("{qualifier} {name}{options}")
    ELEMENT: Final = Idiom("{qualifier}({name}{options})")
    TUPLE_INPUT: Final = Idiom(f"tuple val({_INDEX}), {{elements}}")
    OUTPUT: Final = Idiom("{declaration}, emit: {emit}")
    TUPLE_OUTPUT: Final = Idiom(f"tuple val({_INDEX}), {{declaration}}, emit: {{emit}}")
    PATH_OUTPUT: Final = Idiom("path {glob}{options}")
    PATH_ELEMENT: Final = Idiom("path({glob}{options})")
    TEXT_CAPTURE: Final = Idiom(f"val({NF_LOAD_CONTENTS_HELPER}(task.workDir.resolve({{literal}})))")
    ENTRY: Final = Idiom(f"{{operator}} -- ${{{{{_QUOTE}({{name}}.toString())}}}} ${{{{{_QUOTE}({{entry}})}}}}")
    EXPORT: Final = Idiom("export {name}={value}")
    #: A file of literal text the task writes: the text is one shell word, escaped for the script's string.
    FILE: Final = Idiom("printf '%s' > {file} {text}")
    TEMPLATE: Final = Idiom(f"${{{{{_QUOTE}({{expression}})}}}}")
    FLAG: Final = Idiom(f"${{{{{{name}} ? {_QUOTE}({{prefix}}) : ''}}}}")
    ARRAY: Final = Idiom("${{{name}.isEmpty() ? '' : {joined}}}")
    PREFIXED_ITEMS: Final = Idiom(f"([{_QUOTE}({{prefix}})] + {{items}}).join(' ')")
    OPTIONAL: Final = Idiom("${{{name} == [] ? '' : {words}}}")
    SEPARATE: Final = Idiom(f"{_QUOTE}({{prefix}}) + ' ' + {_QUOTE}({{value}})")
    JOINED: Final = Idiom(f"{_QUOTE}({{prefix}} + {{value}})")
    #: A reference's value: an input's staged file name, an entry's name, a float's text. The staged file name
    #: is the last part of the staged path: Nextflow's `.name` of a path staged under a directory, as an
    #: entry's input is, is the whole staged path.
    STAGED_NAME: Final = Idiom("{name}.toString().tokenize('/').last()")
    ENTRY_NAME: Final = Idiom("({name}.toString() - {literal})")
    FLOAT_TEXT: Final = Idiom(f"{NF_FLOAT_TEXT_HELPER}({{name}})")
    STRING: Final = Idiom("{value}.toString()")
    INTERPOLATION: Final = Idiom("${{{value}}}")
    WORKFLOW: Final = Idiom("workflow {name} {{")
    CALL: Final = Idiom("{process}({arguments})")
    EMIT: Final = Idiom("{output} = {expression}")
    PROCESS_OUTPUT: Final = Idiom("{process}.out.{emit}")
    CONDITIONAL_OUTPUT: Final = Idiom("ch_{process}_{emit}")
    GATHERED: Final = Idiom("{source}.toSortedList {{ it[0] }}.map {{ it.collect {{ row -> row[1] }} }}")
    BOXED: Final = Idiom("{source}.map {{ [it] }}")
    COMBINE: Final = Idiom("{channels}.combine({channel})")
    STEP_INPUT: Final = Idiom(
        f"{{channels}}.map {{{{ __values -> {NF_STEP_INPUT_HELPER}({{label}}, __values, [{{arrays}}], {{link_merge}}, "
        "{pick_value}) }}.first()"
    )
    SCATTER: Final = Idiom("ch_{process}_scatter = {sources}.flatMap {{ {parameters} ->")
    SHAPE: Final = Idiom("ch_{process}_shape = {sources}.map {{ {parameters} -> [[{sizes}]] }}")
    MERGE: Final = Idiom("ch_{process}_in = {first}.merge({second}) {{ __w0, __w1 -> tuple(__w0, __w1) }}")
    MERGE_NEXT: Final = Idiom(".merge({argument}) {{ __merged, {parameter} -> tuple({carried}, {parameter}) }}")
    BRANCH: Final = Idiom("ch_{process}_branch = {combined}.branch {{ {parameters} ->")
    RUN: Final = Idiom("run: {predicate}")
    #: ``channel`` is ``CONDITIONAL_OUTPUT`` as one hole: a name may hold an ``_``, so it splits more than one way.
    MIX: Final = Idiom("{channel} = {process}.out.{emit}.mix(ch_{process}_branch.skip.map {{ {skip} }})")
    CHECKED: Final = Idiom(f"{NF_INPUT_HELPER}('{{name}}', params.{{name}}, {{type}})")


def _write_text(path: Path, value: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")
    return path


_GSTRING_FRAGMENT_TABLE = {ord("\\"): "\\\\", ord('"'): '\\"', ord("$"): "\\$", **CONTROL_ESCAPES}


def _groovy_gstring_fragment(value: str) -> str:
    """Escape literal data embedded beside typed GString references."""
    return value.translate(_GSTRING_FRAGMENT_TABLE)


def _value(segment: NfInputReference | NfBasenameReference, entries: Mapping[str, str]) -> str:
    """The Groovy value a reference names: the input itself, its entry's name or its float's text where
    ``entries`` has one, or its staged file's name, which an entry under its own basename keeps."""
    if isinstance(segment, NfInputReference):
        return entries.get(segment.name, segment.name)
    return Idioms.STAGED_NAME.fill(name=segment.name)


def _segment_expression(segment: Any, entries: Mapping[str, str]) -> str:
    if isinstance(segment, NfLiteral):
        return groovy_literal(segment.value)
    value = _value(segment, entries)
    return value if isinstance(segment, NfInputReference) and segment.name in entries else Idioms.STRING.fill(
        value=value)


def _shell_quote(value: str) -> str:
    """Return the POSIX shell word produced by the generated Groovy helper."""
    return "'" + value.replace("'", "'\"'\"'") + "'"


def _render_template(template: Any, entries: Mapping[str, str]) -> str:
    """Render one typed token through the generated shell-quoting function."""
    return Idioms.TEMPLATE.fill(
        expression=" + ".join(_segment_expression(segment, entries) for segment in template.segments))


def _render_array_binding(token: NfArrayBinding, floats: frozenset[str]) -> str:
    """Render an array binding: nothing when empty, else prefix once plus each item."""
    item = Idioms.FLOAT_TEXT.fill(name="it") if token.name in floats else Idioms.STRING.fill(value="it")
    items_expression = f"{token.name}.collect{{ {NF_SHELL_QUOTE_HELPER}({item}) }}"
    if token.prefix is not None:
        joined = Idioms.PREFIXED_ITEMS.fill(prefix=groovy_literal(token.prefix), items=items_expression)
    else:
        joined = f"{items_expression}.join(' ')"
    return Idioms.ARRAY.fill(name=token.name, joined=joined)


def _render_optional_binding(token: NfOptionalBinding, entries: Mapping[str, str]) -> str:
    """Render an optional input's binding: nothing for the [] sentinel, else the prefix and the value."""
    value = entries.get(token.name, Idioms.STRING.fill(value=token.name))
    if token.prefix is None:
        words = f"{NF_SHELL_QUOTE_HELPER}({value})"
    elif token.separate:
        words = Idioms.SEPARATE.fill(prefix=groovy_literal(token.prefix), value=value)
    else:
        words = Idioms.JOINED.fill(prefix=groovy_literal(token.prefix), value=value)
    return Idioms.OPTIONAL.fill(name=token.name, words=words)


def _render_command_token(token: Any, entries: Mapping[str, str], floats: frozenset[str]) -> str:
    """Render one argv token; flags, array and optional bindings collapse away when false, empty or absent."""
    if isinstance(token, NfFlag):
        return Idioms.FLAG.fill(name=token.name, prefix=groovy_literal(token.prefix))
    if isinstance(token, NfArrayBinding):
        return _render_array_binding(token, floats)
    if isinstance(token, NfOptionalBinding):
        return _render_optional_binding(token, entries)
    if isinstance(token, NfShellLiteral):
        # A shellQuote:false literal is the author's text with no input reference: unquoted, only escaped for the GString.
        return _groovy_gstring_fragment(token.text)
    return _render_template(token, entries)


def _render_glob(template: Any, entries: Mapping[str, str]) -> str:
    if all(isinstance(segment, NfLiteral) for segment in template.segments):
        return groovy_literal("".join(segment.value for segment in template.segments))
    rendered = "".join(
        _groovy_gstring_fragment(segment.value) if isinstance(segment, NfLiteral)
        else Idioms.INTERPOLATION.fill(value=_value(segment, entries))
        for segment in template.segments
    )
    return f'"{rendered}"'


def render_number(value: int | float) -> str:
    """Render a validated JSON number without exponent notation; a float always has a point."""
    if isinstance(value, int):
        return str(value)
    text = format(Decimal(str(value)), "f")
    return text if "." in text else f"{text}.0"


# A CWL glob has no brace expansion, so a brace is escaped for Nextflow.
_BRACE_ESCAPES = str.maketrans({"{": "\\{", "}": "\\}"})


def _options(options: list[tuple[str, str]]) -> str:
    """A declaration's named arguments after its value, each with its leading comma."""
    return "".join(f", {Idioms.OPTION.fill(name=name, value=value)}" for name, value in options)


def _process_output(port: NfPort, entries: Mapping[str, str], *, tuple_element: bool = False) -> str:
    """An output's declaration, without its emit; ``tuple_element`` is its spelling in a scattered tuple."""
    # NfProcess guarantees every output has a typed glob, and the val
    # qualifier only for a text capture.
    assert port.glob is not None
    if port.capture == "text":
        # NfPort admits a capture marker only beside a single-literal glob, which renders as that literal.
        return Idioms.TEXT_CAPTURE.fill(literal=_render_glob(port.glob, entries))
    # A text capture returns above, so no option reaches a val declaration.
    options = [("glob", "false")] if port.literal_glob else []
    if port.one_file:
        # Nextflow refuses arity '0..1' and fails arity '1' on no match even
        # when optional; the workflow output checks at most one match.
        options.append(("arity", groovy_literal(NF_ARRAY_PATH_ARITY if port.optional else "1")))
    elif port.optional:
        options.append(("optional", "true"))
    glob = port.glob if port.literal_glob else NfTemplate(tuple(
        NfLiteral(segment.value.translate(_BRACE_ESCAPES)) if isinstance(segment, NfLiteral) else segment
        for segment in port.glob.segments
    ))
    # A multi-input-scattered process re-emits the hidden invocation index
    # alongside every output, one tuple line per output port (design §6,
    # Topology), so the output is a parenthesized tuple element there.
    idiom = Idioms.PATH_ELEMENT if tuple_element else Idioms.PATH_OUTPUT
    return idiom.fill(glob=_render_glob(glob, entries), options=_options(options))


def at_most_one_suffix(output: str) -> str:
    """The operator an optional output that must match at most one file reaches its workflow output by.

    Its port declares ``arity: '0..*'``, so each task emits a list: one file
    is the value, none is null as ``[]``, and more stop the run, as in CWL.
    """
    message = groovy_literal(f"Sophios workflow output '{output}' matched ")
    return (
        f".map {{ files -> files.size() > 1 ? error({message} + files.size() + ' files; it takes at most one')"
        " : files ? files[0] : [] }"
    )


def _entry_directory(port: NfPort) -> str:
    """The hidden directory Nextflow stages an entry's input in; the input keeps its own name there."""
    return f"{NF_ENTRY_STAGING_PREFIX}{port.name}"


def _entry_names(process: NfProcess) -> dict[str, str]:
    """The Groovy expression of each entry's name, by port: its literal, or the input's own basename."""
    return {
        port.name: groovy_literal(port.entry.name) if port.entry.name is not None
        else Idioms.ENTRY_NAME.fill(name=port.name, literal=groovy_literal(_entry_directory(port) + "/"))
        for port in process.inputs if port.entry is not None
    }


def _staged_under(directory: str | None) -> list[tuple[str, str]]:
    """The ``stageAs`` option staging a path input's files in ``directory``, each under its own name, which a
    basename reference reads as the last part of the staged path; none for a file staged as itself."""
    return [] if directory is None else [("stageAs", groovy_literal(f"{directory}/*"))]


def _path_input(port: NfPort, directory: str | None) -> str:
    """Declare a path input: an array's list arity, then the directory its files are staged in.

    Nextflow hands a path input holding exactly one file to the script as a
    bare Path, which has no list operations. Declaring the arity makes zero,
    one and many files all arrive as a list.
    """
    options = [("arity", groovy_literal(NF_ARRAY_PATH_ARITY))] if port.is_array else []
    return Idioms.INPUT.fill(qualifier="path", name=port.name, options=_options(options + _staged_under(directory)))


def _tuple_element_input(port: NfPort) -> str:
    directory = None if port.entry is None else _entry_directory(port)
    return Idioms.ELEMENT.fill(qualifier=port.qualifier, name=port.name, options=_options(_staged_under(directory)))


def _process_input(port: NfPort) -> str:
    # The files of an array, whether a workflow input, a gather or a step
    # input, may share a basename; each is staged in its own numbered
    # directory, as cwltool does, so the names cannot collide. Nextflow
    # numbers the directories per port, so the port name in the pattern keeps
    # two such ports apart.
    if port.is_array and port.qualifier == "path":
        return _path_input(port, f"gather_{port.name}_*")
    if port.qualifier == "path":
        return _path_input(port, None if port.entry is None else _entry_directory(port))
    return Idioms.INPUT.fill(qualifier=port.qualifier, name=port.name, options="")


# A task's script reads its image's ENTRYPOINT words, NUL-separated, and runs its command after them.
NF_ENTRYPOINT_READ = (
    f"__sophios_entrypoint=(); while IFS= read -r -d '' word; do __sophios_entrypoint+=(\"\\$word\"); "
    f"done < {NF_ENTRYPOINT_FILE}"
)
NF_ENTRYPOINT_WORDS = '\\${__sophios_entrypoint[@]+"\\${__sophios_entrypoint[@]}"}'
# Under Singularity a task's script runs its command after the image's runscript, as `singularity run --no-eval`, the
# CWL runners' way, does: with SINGULARITY_NO_EVAL set, the runscript Apptainer writes for an image execs the
# image's ENTRYPOINT words and the command's with no shell evaluation. With no runscript the command runs alone.
NF_RUNSCRIPT_READ = (
    "export SINGULARITY_NO_EVAL=1; __sophios_entrypoint=(); "
    "if [ -x /.singularity.d/runscript ]; then __sophios_entrypoint=(/.singularity.d/runscript); fi"
)
# Under Singularity a task's HOME is its task directory, as CWL makes it the designated output directory: Nextflow
# runs a container without the user's home, whose path the image holds read-only. A tool's own HOME is set after it.
NF_TASK_HOME = 'export HOME="\\$PWD"'


def container_directives(container: str) -> tuple[str, ...]:
    """The directives of a process that runs in ``container``.

    CWL runs the command as the container's arguments, after the image's
    ENTRYPOINT; Nextflow runs the task script as the container's command. So
    the entrypoint is cleared, and a ``beforeScript``, on the host where
    Nextflow starts the container, writes the image's ENTRYPOINT words for
    the script to run the command after.
    """
    image = _shell_quote(container)
    entrypoint = "'{{range .Config.Entrypoint}}{{.}}{{\"\\x00\"}}{{end}}'"
    return (
        Idioms.CONTAINER.fill(literal=groovy_literal(container)),
        "containerOptions \"--entrypoint ''\"",
        "beforeScript " + groovy_literal(
            f"docker image inspect {image} > /dev/null 2>&1 || docker pull -q {image} > /dev/null; "
            f"docker image inspect --format {entrypoint} {image} > {NF_ENTRYPOINT_FILE}"
        ),
    )


def _carriers(process: NfProcess) -> str:
    """The ``ext`` directive's entries: each fact the workflow needs that no directive acts on (design §4.2)."""
    def value(item: str | tuple[str, ...]) -> str:
        return groovy_literal(item) if isinstance(item, str) else f"[{', '.join(map(groovy_literal, item))}]"

    directories = tuple(port.name for port in process.outputs if port.path_kind == "directory")
    step_only = tuple(port.name for port in process.step_only_inputs)
    carried = (*((key, getattr(process.resources, field)) for key, field in NF_CUDA_CARRIERS),
               (NF_DIRECTORY_CARRIER, directories or None), (NF_STEP_INPUT_CARRIER, step_only or None))
    return ", ".join(Idioms.OPTION.fill(name=key, value=value(item)) for key, item in carried if item is not None)


def _render_process(
    process: NfProcess, multi_input_ports: tuple[str, ...], floats: frozenset[str], singularity: bool
) -> str:
    # The Groovy text a reference to an input renders as, where it is not the value's own: an entry's name,
    # or a float's text.
    entries = {**_entry_names(process), **{name: Idioms.FLOAT_TEXT.fill(name=name) for name in floats}}
    lines = [Idioms.PROCESS.fill(name=process.name)]
    if process.container is not None:
        # Singularity's `exec`, which runs a task under Singularity, runs no ENTRYPOINT, so nothing is cleared: the
        # script runs the image's runscript (NF_RUNSCRIPT_READ). A process that asks for GPUs has them bound.
        gpus = ("containerOptions '--nv'",) if process.resources.accelerator is not None else ()
        directives = ((Idioms.CONTAINER.fill(literal=groovy_literal(process.container)), *gpus) if singularity
                      else container_directives(process.container))
        lines.extend(f"    {directive}" for directive in directives)
    if process.resources.cpus is not None:
        lines.append(f"    {Idioms.CPUS.fill(count=process.resources.cpus)}")
    if process.resources.memory_mb is not None:
        lines.append(f"    {Idioms.MEMORY.fill(memory=render_number(process.resources.memory_mb))}")
    if process.resources.accelerator is not None:
        lines.append(f"    {Idioms.ACCELERATOR.fill(count=process.resources.accelerator)}")
    if carriers := _carriers(process):
        lines.append(f"    {Idioms.EXT.fill(carriers=carriers)}")

    if process.all_inputs:
        lines.extend(["", "    input:"])
        other = list(process.all_inputs)
        if multi_input_ports:
            scattered = [port for port in other if port.name in multi_input_ports]
            other = [port for port in other if port.name not in multi_input_ports]
            elements = ", ".join(_tuple_element_input(port) for port in scattered)
            lines.append(f"    {Idioms.TUPLE_INPUT.fill(elements=elements)}")
        lines.extend(f"    {_process_input(port)}" for port in other)
    if process.outputs:
        lines.extend(["", "    output:"])
        idiom = Idioms.TUPLE_OUTPUT if multi_input_ports else Idioms.OUTPUT
        for port in process.outputs:
            declaration = _process_output(port, entries, tuple_element=bool(multi_input_ports))
            lines.append(f"    {idiom.fill(declaration=declaration, emit=port.emit or port.name)}")

    command = " ".join(_render_command_token(token, entries, floats) for token in process.command.tokens)
    streams = (
        ("<", process.command.stdin),
        (">", process.command.stdout),
        ("2>", process.command.stderr),
    )
    redirects = "".join(
        f" {operator} {_render_template(stream, entries)}" for operator, stream in streams if stream is not None
    )
    # Nextflow strips the indentation every line of a task's script shares once the values are in it, a value's
    # own lines included, and rejoins each line it strips with a line feed; so the script's lines start at column 0.
    lines.extend(["", "    script:", '    \"\"\"'])
    # The task makes each entry before the command runs: a copy the command may change, or a symlink.
    # A name the task directory already holds stops the task, since cp and ln would make the entry inside it.
    for port in process.inputs:
        if port.entry is not None:
            name = f"${{{NF_SHELL_QUOTE_HELPER}({entries[port.name]})}}"
            lines.extend([
                f"if [ -e {name} ] || [ -L {name} ]; then "
                f"echo 'InitialWorkDirRequirement entry already exists in the task directory:' {name} >&2; "
                "exit 1; fi",
                Idioms.ENTRY.fill(
                    operator="cp -RL" if port.entry.copy else "ln -s", name=port.name, entry=entries[port.name]),
            ])
    # The task writes each file of literal text the tool stages, as the text is: no line feed is added to it.
    lines.extend(Idioms.FILE.fill(file=file.name, text=_groovy_gstring_fragment(shlex.quote(file.text)))
                 for file in process.files)
    if singularity:
        lines.append(NF_TASK_HOME)
    lines.extend(
        Idioms.EXPORT.fill(name=variable.name, value=_render_template(variable.value, entries))
        for variable in process.command.env
    )
    if process.container is not None:
        lines.append(NF_RUNSCRIPT_READ if singularity else NF_ENTRYPOINT_READ)
        command = f"{NF_ENTRYPOINT_WORDS} {command}"
    if not isinstance(process.command.tokens[0], NfTemplate) or any(
            isinstance(token, NfShellLiteral) for token in process.command.tokens):
        # A command whose first token can render nothing would start with a space; the `(` starts at column 0.
        # CWL redirects the whole command, not just the last one a shell literal starts; on separate lines, a
        # trailing `&` or `#` in the literal cannot swallow the `)`. Without redirects, the parentheses keep a
        # literal's own `>` from reading as one.
        lines.extend(["(", command, f"){redirects}"])
    else:
        lines.append(f"{command}{redirects}")
    lines.extend(['    \"\"\"', "", *(f"    {line}" for line in NF_STUB_LINES), "}"])
    return "\n".join(lines)


def _conditional_channel_name(process_name: str, port_name: str) -> str:
    return Idioms.CONDITIONAL_OUTPUT.fill(process=process_name, emit=port_name)


def _render_branch(
    process: NfProcess, combined: str, params: str, rename: Mapping[str, str], calls: list[str], skip: str
) -> list[str]:
    """Branch each invocation on the process's ``when``, call the process on the run branch, mix in the skip branch.

    Each item of ``combined`` binds the closure parameters ``params``, and
    ``rename`` names the parameter each input port is bound to. The predicate
    is wrapped so a non-finite subexpression fails via the finite helper. The
    process is called with one run-branch map per expression of ``calls``, and
    each output mixes in the skip branch mapped by ``{ skip }``, so every
    output carries one element per invocation.
    """
    assert process.condition is not None
    inputs_map = "[" + ", ".join(f"{name}: {rename[name]}" for name in sorted(references(process.condition))) + "]"
    predicate = render_groovy(
        process.condition,
        where=f"{process.name} when {source_text(process.condition)}",
        inputs=inputs_map if inputs_map != "[]" else "[:]",
        variables=rename,
    )
    branch = f"ch_{process.name}_branch"
    lines = [
        f"    {Idioms.BRANCH.fill(process=process.name, combined=combined, parameters=params)}",
        f"        {Idioms.RUN.fill(predicate=predicate)}",
        "        skip: true",
        "    }",
    ]
    call_args = ", ".join(f"{branch}.run.map {{ {params} -> {call} }}" for call in calls)
    lines.append(f"    {Idioms.CALL.fill(process=process.name, arguments=call_args)}")
    for emit in (port.emit or port.name for port in process.outputs):
        channel = _conditional_channel_name(process.name, emit)
        lines.append(f"    {Idioms.MIX.fill(channel=channel, process=process.name, emit=emit, skip=skip)}")
    return lines


def _render_conditional_invocation(process: NfProcess, arguments: list[str]) -> list[str]:
    """Lower a conditional process call: branch on the predicate, mix in the ``[]`` sentinel.

    Combines the process's bound input channels into one tuple channel by
    merging them two at a time (the n-ary ``merge`` with a closure is not
    callable once a later argument is a queue channel, as a process output
    is), then branches it (:func:`_render_branch`).

    Closure parameters use synthetic names rather than the port names
    themselves: Groovy rejects a closure parameter that shadows an
    already-declared script variable, and every port name here is also the
    name of an outer take:/channel variable.
    """
    ports = process.all_inputs
    synthetic = [f"__w{index}" for index in range(len(ports))]
    in_channel = f"ch_{process.name}_in"
    lines: list[str] = []
    if len(ports) == 1:
        # A single-element channel needs no tuple: Nextflow only auto-spreads
        # a multi-element item across more than one closure parameter.
        in_channel = arguments[0]
    else:
        lines.append(f"    {Idioms.MERGE.fill(process=process.name, first=arguments[0], second=arguments[1])}")
        for index in range(2, len(ports)):
            carried = ", ".join(f"__merged[{earlier}]" for earlier in range(index))
            merged = Idioms.MERGE_NEXT.fill(argument=arguments[index], parameter=synthetic[index], carried=carried)
            lines.append(f"        {merged}")
    rename = dict(zip((port.name for port in ports), synthetic, strict=True))
    return lines + _render_branch(process, in_channel, ", ".join(synthetic), rename, synthetic, "[]")


def _render_conditional_scatter(
    process: NfProcess, scatter_channel: str, scattered: list[str], others: list[NfPort], other_args: list[str]
) -> list[str]:
    """Per-combination ``when`` over an indexed scatter (design §6, Topology).

    Each invocation item is ``[index, scattered elements..., broadcasts...]``;
    the run branch calls the process and the skip branch emits
    ``[index, []]`` per output, so a gather keeps CWL ``null`` at each skipped
    position. Broadcasts are boxed before ``combine`` so a list-valued one is
    carried whole rather than spliced into the item.
    """
    index = "__i"
    elements = [f"__w{position}" for position in range(len(scattered))]
    broadcasts = [f"__b{position}" for position in range(len(others))]
    params = ", ".join([index, *elements, *broadcasts])
    combined = scatter_channel
    for arg in other_args:
        combined = Idioms.COMBINE.fill(channels=combined, channel=Idioms.BOXED.fill(source=arg))
    rename = dict(zip([*scattered, *(port.name for port in others)], [*elements, *broadcasts], strict=True))
    calls = [f"tuple({', '.join([index, *elements])})", *broadcasts]
    return _render_branch(process, combined, params, rename, calls, f"{params} -> tuple({index}, [])")


def _process_map(workflow: ExecutableNextflowWorkflow) -> dict[str, NfProcess]:
    return {process.name: process for process in workflow.processes}


# The line the entry workflow prints for each workflow output, once every output is published, when the pipeline
# records them (design §7): this marker, then the JSON array of the output's name and its published value, each path
# as its text.
NF_OUTPUT_MARKER = "sophios-output"


# The publishing helper (design §4.5) gives each path its place in the outputs folder, which is outside the work
# directory, so Nextflow publishes it as it is, placed as Toil places a CWL run's outputs. `copies` holds each path
# copied, for every output: a path a copied folder holds is at its place in that folder's copy, and any other is
# copied once, under the first name no copy has taken, its own, then the name and _2, _3 and on. The caller first
# passes each path no other returned path holds, the outputs in the order of their names, as Toil walks them, so that
# a path inside a returned folder is never copied on its own.
def _publish_function(copy: str, named: str) -> str:
    """The publishing helper, copying each path with the lines `copy` and returning it with the fields `named` adds."""
    return f'''def {NF_OUTPUT_HELPER}(value, int depth, Map copies) {{
    if( depth > 0 )
        return value.collect {{ item -> {NF_OUTPUT_HELPER}(item, depth - 1, copies) }}
    if( value instanceof java.nio.file.Path ) {{
        def copied = copies.keySet().find {{ path -> value.startsWith(path) }}
        if( copied == null ) {{
            def taken = copies.values().collect {{ made -> made.name }}
            def name = (1..taken.size() + 1).collect {{ copy -> copy == 1 ? value.name : value.name + '_' + copy }}
                .find {{ candidate -> !(candidate in taken) }}
{copy}
            copied = value
        }}
        return ['class': java.nio.file.Files.isDirectory(value) ? 'Directory' : 'File',
                'path': copies[copied].resolve(copied.relativize(value)){named}]
    }}
    return value == [] ? null : value
}}'''


# The helper of the form a compute service runs, whose outputs folder is missing or empty when the run starts.
NF_PUBLISH_FUNCTION = _publish_function(
    "            copies[value] = value.copyTo(workflow.outputDir.resolve(name))", "")
# The helper of the form that records its outputs, which a local run, whose outputs folder may hold files, runs: a copy
# replaces what the folder holds under its name, a folder and all in it (a link, never what it links to), so a run
# into the folder of an earlier one publishes as the first did. Each path keeps its own name as its `basename`, as
# cwltool reports it, whatever name its copy took.
NF_RECORDED_PUBLISH_FUNCTION = _publish_function(
    "            def target = workflow.outputDir.resolve(name)\n"
    "            if( java.nio.file.Files.isDirectory(target, java.nio.file.LinkOption.NOFOLLOW_LINKS) )\n"
    "                target.deleteDir()\n"
    "            else\n"
    "                java.nio.file.Files.deleteIfExists(target)\n"
    "            copies[value] = value.copyTo(target)", ", 'basename': value.name")


NF_NEST_FUNCTION = f'''def {NF_NEST_HELPER}(List flat, List shape) {{
    if( shape.size() == 1 )
        return flat
    def inner = shape.drop(1).inject(1) {{ product, size -> product * size }}
    return (0..<shape[0]).collect {{ position ->
        {NF_NEST_HELPER}(flat.subList(position * inner, (position + 1) * inner), shape.drop(1))
    }}
}}'''


def _gathered(expression: str) -> str:
    """Collect an indexed scatter's outputs once, as one array in invocation order."""
    return Idioms.GATHERED.fill(source=expression)


def _multi_input_sources(
    workflow: ExecutableNextflowWorkflow, process: NfProcess
) -> list[tuple[str, str, str]]:
    """Return (port, whole-array channel, label) for multi-input-scattered ports, in port order.

    A source is a workflow input, or the gathered output of an upstream
    multi-input scatter (design §6, Topology, Gather).
    """
    processes = _process_map(workflow)
    by_port: dict[str, tuple[str, str]] = {}
    for connection in scatter_edges(workflow.connections):
        if connection.to_process != process.name:
            continue
        match connection:
            case NfWorkflowInputConnection(from_port, _, to_port, _):
                by_port[to_port] = (from_port, from_port)
            case NfProcessConnection(from_process, from_port, _, to_port, _):
                upstream = _source_expression(replace(connection, adapter=None), processes)
                by_port[to_port] = (_gathered(upstream), f"{from_process}.{from_port}")
    return [(port.name, *by_port[port.name]) for port in process.inputs if port.name in by_port]


def _multi_input_methods(workflow: ExecutableNextflowWorkflow) -> dict[str, str]:
    """The multi-input scatter method of each process that has one; the model admits one per process."""
    return {edge.to_process: str(edge.adapter) for edge in scatter_edges(workflow.connections)}


def _output_depth(workflow: ExecutableNextflowWorkflow, connection: NfWorkflowOutputConnection) -> int:
    """The array levels of a workflow output's value: one per scattered input under ``nested_crossproduct``, one
    under any other scatter, and none for an unscattered process."""
    adapters = [edge.adapter for edge in scatter_edges(workflow.connections)
                if edge.to_process == connection.from_process]
    return len(adapters) if "nested_crossproduct" in adapters else min(len(adapters), 1)


def _published_outputs(workflow: ExecutableNextflowWorkflow, outputs: list[NfWorkflowOutputConnection],
                       record: bool) -> str:
    """The entry workflow's lines that publish its outputs (design §4.5), after its call: each as one value, its paths
    in the outputs folder once every output has completed, as a CWL run places them: each path no other returned path
    holds is copied first, the outputs in the order of their names, and then each path is given its copy, or its place
    in the copy of the returned folder that holds it; with `record`, each then printed as its record (design §7). A
    null never binds a channel, so an output that is null leaves its channel empty instead, which Nextflow shows as
    null."""
    outputs = sorted(outputs, key=lambda connection: connection.to_port)
    sources = [f"{workflow.name}.out.{connection.to_port}.toList()" for connection in outputs]
    values = ", ".join(
        f"{NF_OUTPUT_HELPER}(items[{index}], {depth}, copies)" if depth
        else f"{NF_OUTPUT_HELPER}(items[{index}][0], 0, copies)"
        for index, depth in enumerate(_output_depth(workflow, connection) for connection in outputs))
    published = "".join(
        f"    {connection.to_port} = {NF_OUTPUTS_NAME}.filter {{ values -> values[{index}] != null }}"
        f".map {{ values -> values[{index}] }}\n"
        for index, connection in enumerate(outputs))
    gathered = f"{sources[0]}.concat({', '.join(sources[1:])})" if sources[1:] else sources[0]
    # Groovy's JSON writer would walk a path as the list of its names, without end: a path is written as its text.
    records = "".join(
        f"        println({groovy_literal(NF_OUTPUT_MARKER + ' ')} + json.toJson("
        f"[{groovy_literal(connection.to_port)}, values[{index}]]))\n" for index, connection in enumerate(outputs))
    printed = (f"    {NF_OUTPUTS_NAME}.subscribe {{ values ->\n"
               "        def json = new groovy.json.JsonGenerator.Options()"
               ".addConverter(java.nio.file.Path) { path -> path.toString() }.build()\n"
               f"{records}    }}\n") if record else ""
    return (f"    {NF_OUTPUTS_NAME} = {gathered}.toList().map {{ items ->\n        def copies = [:]\n"
            "        def paths = items.flatten().findAll { item -> item instanceof java.nio.file.Path }\n"
            "        paths.findAll { path -> !paths.any { held -> path.parent.startsWith(held) } }\n"
            f"            .each {{ path -> {NF_OUTPUT_HELPER}(path, 0, copies) }}\n"
            f"        return [{values}]\n    }}\n{printed}\n    publish:\n{published}")


def _render_multi_input_channel(process_name: str, sources: list[tuple[str, str, str]], method: str) -> str:
    """Combine multi-input scatter source value channels into one [index, elem...] queue channel.

    Combines the whole-array value channels the design requires (design §6,
    Topology), then computes every invocation from the whole arrays directly
    by one fixed Groovy idiom -- never by pairing per-element queue channels,
    whose pairing would depend on arrival order. ``dotproduct`` pairs the
    arrays by index: unequal lengths fail the run naming each scattered input
    and its length, and equal empty arrays yield zero invocations.
    ``flat_crossproduct`` runs every combination with the first declared input
    outermost and checks no lengths; any empty array yields zero invocations.
    ``nested_crossproduct`` runs the same invocations and also emits each
    input's length on a shape channel, so the workflow output can regroup the
    results into one dimension per input.
    """
    locals_ = [f"__d{index}" for index in range(len(sources))]
    # Nextflow's combine flattens a List-valued item into the concatenated
    # tuple, and a whole scattered array is exactly such a value; boxing each
    # one in a singleton list first keeps combine from splicing its elements
    # into the tuple instead of carrying the array itself.
    boxed = Idioms.BOXED.fill(source=sources[0][1])
    for _, channel, _label in sources[1:]:
        boxed = Idioms.COMBINE.fill(channels=boxed, channel=Idioms.BOXED.fill(source=channel))
    # A one-parameter closure receives a single boxed item unspread, so a lone
    # array is passed as itself.
    combine_expr = boxed if len(sources) > 1 else sources[0][1]
    params_decl = ", ".join(locals_)
    if method in {"flat_crossproduct", "nested_crossproduct"}:
        # Nested loops with the first declared input outermost: the CWL
        # reference order. Groovy's combinations() varies the first list
        # fastest, so it cannot be used.
        # Strict Nextflow syntax has no for loops, so the nesting is collectMany.
        loop_vars = [f"__e{index}" for index in range(len(locals_))]
        product = f"[[{', '.join(loop_vars)}]]"
        for var, local in reversed(list(zip(loop_vars, locals_))):
            product = f"{local}.collectMany {{ {var} -> {product} }}"
        lines = [
            f"    {Idioms.SCATTER.fill(process=process_name, sources=combine_expr, parameters=params_decl)}",
            f"        {product}.withIndex().collect {{ combination, index -> [index] + combination }}",
            "    }",
        ]
        if method == "nested_crossproduct":
            # The same invocations as flat, plus each input's length, so the
            # gathered results can be regrouped into one dimension per input
            # even where a dimension is empty.
            sizes = ", ".join(f"{local}.size()" for local in locals_)
            shape = Idioms.SHAPE.fill(process=process_name, sources=combine_expr, parameters=params_decl, sizes=sizes)
            lines.append(f"    {shape}")
        return "\n".join(lines)
    mismatch = " || ".join(f"{locals_[0]}.size() != {name}.size()" for name in locals_[1:])
    detail = ", ".join(
        f"{label}=${{{local}.size()}}" for local, (_, _channel, label) in zip(locals_, sources)
    )
    message = f"{process_name}: dotproduct scatter inputs have mismatched lengths: {detail}"
    tuple_elements = ", ".join(f"{local}[i]" for local in locals_)
    return "\n".join([
        f"    {Idioms.SCATTER.fill(process=process_name, sources=combine_expr, parameters=params_decl)}",
        *([f'        if ({mismatch}) {{ throw new RuntimeException("{message}") }}'] if mismatch else []),
        f"        (0..<{locals_[0]}.size()).collect {{ i -> tuple(i, {tuple_elements}) }}",
        "    }",
    ])


def _source_expression(
    connection: NfWorkflowInputConnection | NfProcessConnection | NfWorkflowOutputConnection,
    processes: Mapping[str, NfProcess],
) -> str:
    match connection:
        case NfWorkflowInputConnection(from_port, _, _, _):
            return from_port
        case NfProcessConnection(from_process, from_port, _, _, "gather"):
            return _gathered(_source_expression(replace(connection, adapter=None), processes))
        case NfProcessConnection(from_process, from_port, _, _, _) | NfWorkflowOutputConnection(
            from_process, from_port, _
        ):
            process = processes[from_process]
            output = next(port for port in process.outputs if port.name == from_port)
            emit = output.emit or output.name
            if process.condition is not None:
                return _conditional_channel_name(process.name, emit)
            return Idioms.PROCESS_OUTPUT.fill(process=process.name, emit=emit)


def _step_input_expression(workflow: ExecutableNextflowWorkflow, connection: NfStepInputConnection) -> str:
    """The idioms over a step input's values: one value, as every source is (design §6, Topology, Step inputs).

    Each source is boxed so ``combine`` carries a list value whole; the joined
    item is then the list of the step input's values, in order.
    """
    processes = _process_map(workflow)
    channels = [Idioms.BOXED.fill(source=_source_expression(source, processes)) for source in connection.sources]
    arrays = [
        param_channel(workflow.param_types[source.from_port]).carries_list
        if isinstance(source, NfWorkflowInputConnection) else source.adapter == "gather"
        for source in connection.sources
    ]
    combined = channels[0]
    for channel in channels[1:]:
        combined = Idioms.COMBINE.fill(channels=combined, channel=channel)
    return Idioms.STEP_INPUT.fill(
        channels=combined,
        label=groovy_literal(f"{connection.to_process}.{connection.to_port}"),
        arrays=", ".join("true" if array else "false" for array in arrays),
        link_merge=groovy_literal(connection.link_merge),
        pick_value="null" if connection.pick_value is None else groovy_literal(connection.pick_value),
    )


def _argument(
    workflow: ExecutableNextflowWorkflow, connection: NfIncomingConnection, methods: Mapping[str, str] | None = None
) -> str:
    """The channel a process input is called with.

    ``methods`` maps every multi-input-scattered process to its method when
    the input broadcasts to the tasks of a scattered one. An unscattered
    process emits one element per output. The output is a queue when one of
    the process's inputs is, such as a conditional step's output, and taken
    as it is that queue would pair with the first invocation only; on a value
    channel ``.first()`` changes nothing (design §6, Topology, Collection
    cardinality).
    """
    if isinstance(connection, NfStepInputConnection):
        return _step_input_expression(workflow, connection)
    expression = _source_expression(connection, _process_map(workflow))
    if methods is not None and isinstance(connection, NfProcessConnection) and connection.from_process not in methods:
        return f"{expression}.first()"
    return expression


def _workflow_input_names(workflow: ExecutableNextflowWorkflow) -> list[str]:
    return list(dict.fromkeys(
        edge.from_port for edge in edges(workflow.connections) if isinstance(edge, NfWorkflowInputConnection)
    ))


def _render_named_workflow(workflow: ExecutableNextflowWorkflow) -> str:
    processes = _process_map(workflow)
    incoming = incoming_connections(workflow.connections)
    workflow_inputs = _workflow_input_names(workflow)
    lines = [Idioms.WORKFLOW.fill(name=workflow.name)]
    if workflow_inputs:
        lines.append("    take:")
        lines.extend(f"    {name}" for name in workflow_inputs)

    methods = _multi_input_methods(workflow)
    lines.append("    main:")
    # The model holds its processes in the order they are called (design §5.2).
    for process in workflow.processes:
        multi_input_sources = _multi_input_sources(workflow, process)
        if multi_input_sources:
            multi_input_names = {name for name, _, _ in multi_input_sources}
            channel_name = f"ch_{process.name}_scatter"
            lines.append(_render_multi_input_channel(process.name, multi_input_sources, methods[process.name]))
            other_ports = [port for port in process.all_inputs if port.name not in multi_input_names]
            arguments = [channel_name] + [
                _argument(workflow, incoming[(process.name, port.name)], methods)
                for port in other_ports
            ]
        else:
            # The executable IR guarantees every process input is connected.
            arguments = [
                _argument(workflow, incoming[(process.name, port.name)])
                for port in process.all_inputs
            ]
        if process.condition is None:
            lines.append(f"    {Idioms.CALL.fill(process=process.name, arguments=', '.join(arguments))}")
        elif multi_input_sources:
            lines.extend(_render_conditional_scatter(
                process, channel_name, [name for name, _, _ in multi_input_sources], other_ports, arguments[1:]
            ))
        else:
            lines.extend(_render_conditional_invocation(process, arguments))

    workflow_outputs = [
        connection
        for connection in workflow.connections
        if isinstance(connection, NfWorkflowOutputConnection)
    ]
    if workflow_outputs:
        lines.append("    emit:")
        for connection in workflow_outputs:
            expression = _source_expression(connection, processes)
            if methods.get(connection.from_process) == "nested_crossproduct":
                # Regroup the index-sorted results by the recorded input
                # lengths: one array dimension per scattered input.
                expression = (
                    f"{expression}.toSortedList {{ it[0] }}.map {{ [it.collect {{ row -> row[1] }}] }}"
                    f".combine(ch_{connection.from_process}_shape)"
                    f".flatMap {{ flat, shape -> {NF_NEST_HELPER}(flat, shape) }}"
                )
            elif (port := next(
                port for port in processes[connection.from_process].outputs if port.name == connection.from_port
            )).optional:
                # An optional output that matched nothing reports CWL null.
                expression += at_most_one_suffix(connection.to_port) if port.one_file else ".ifEmpty([])"
            elif connection.from_process in methods:
                # Sort by the hidden invocation index before stripping it, so
                # the gathered workflow output never depends on task
                # completion order (design §6, Topology, Gather).
                expression = (
                    f"{expression}.toSortedList {{ it[0] }}"
                    ".flatMap { it.collect { row -> row[1] } }"
                )
            lines.append(f"    {Idioms.EMIT.fill(output=connection.to_port, expression=expression)}")
    lines.append("}")
    return "\n".join(lines)


def _checked_parameter(workflow: ExecutableNextflowWorkflow, name: str) -> str:
    return Idioms.CHECKED.fill(name=name, type=groovy_literal(workflow.param_types[name]))


def _parameter_expression(workflow: ExecutableNextflowWorkflow, name: str) -> str:
    # The graph validator holds every sink of the parameter to this channel.
    channel = param_channel(workflow.param_types[name])
    checked = _checked_parameter(workflow, name)
    if channel.path_kind is None:
        return f"Channel.value({checked})"
    if channel.carries_list:
        # One Channel.value(...) element holding a Groovy list, so Nextflow
        # stages every element for a single process call instead of fanning
        # the channel out over several calls.
        return f"Channel.value({checked}.collect {{ entry -> file(entry, glob: false) }})"
    # A workflow input is one value, which CWL passes unchanged to every job
    # of a scattered step: a value channel, as for every other input.
    return f"Channel.value(file({checked}, glob: false))"


def _is_float(param_type: str) -> bool:
    return param_type.removesuffix("?").removesuffix("[]") == "float"


def _float_texts(workflow: ExecutableNextflowWorkflow) -> dict[str, frozenset[str]]:
    """Each process's inputs a float parameter reaches that it renders as text."""
    reached = {
        (edge.to_process, edge.to_port) for edge in edges(workflow.connections)
        if isinstance(edge, NfWorkflowInputConnection) and _is_float(workflow.param_types[edge.from_port])
    }
    texts: dict[str, frozenset[str]] = {}
    for process in workflow.processes:
        names = inputs_read(template_segments(process.command, process.outputs), NfInputReference) | inputs_read(
            process.command.tokens, NfArrayBinding, NfOptionalBinding)
        texts[process.name] = frozenset(name for name in names if (process.name, name) in reached)
    return texts


# Every helper the renderer may write, each byte for byte as it writes it.
NF_HELPER_FUNCTIONS: Final = (
    NF_SHELL_QUOTE_FUNCTION, NF_INPUT_FUNCTION, NF_LOAD_CONTENTS_FUNCTION, NF_EXPRESSION_FUNCTIONS, NF_NEST_FUNCTION,
    NF_STEP_INPUT_FUNCTION, NF_FLOAT_TEXT_FUNCTION, NF_PUBLISH_FUNCTION, NF_RECORDED_PUBLISH_FUNCTION,
)
#: The line of `nextflow.config` that enables each container engine a pipeline runs its containers with, when a
#: process has a container.
NF_ENGINE_CONFIG: Final = {"docker": "docker.enabled = {enabled}",
                           "singularity": "singularity {{ enabled = {enabled}; autoMounts = true }}"}


def render_nextflow(workflow: ExecutableNextflowWorkflow, *, engine: str = "docker", record: bool = True) -> str:
    """Render a supported workflow as deterministic Nextflow DSL2 source, which publishes every workflow output into
    the outputs folder (design §4.5).

    Args:
        workflow (ExecutableNextflowWorkflow): Validated executable IR; no
            other representation is accepted.
        engine (str): What runs the containers: ``docker``, or
            ``singularity``, each task's command after the image's
            runscript, with its HOME its task directory.
        record (bool): Print each published output's record (design §7),
            which a local run reads its outputs from, and replace what the
            outputs folder holds under a copy's name; a compute service
            reads Nextflow's own, into a folder that is empty.

    Returns:
        str: The complete ``workflow.nf`` text; byte-stable across calls.

    Raises:
        ValueError: Another engine.
    """
    if engine not in NF_ENGINE_CONFIG:
        raise ValueError(f"container_engine={engine!r}: a Nextflow pipeline runs its containers with 'docker' or "
                         "'singularity'")
    sections = [
        "nextflow.enable.dsl=2",
        NF_SHELL_QUOTE_FUNCTION,
        NF_INPUT_FUNCTION,
    ]
    # Each helper is emitted only where the model uses it.
    if any(
        port.capture == "text"
        for process in workflow.processes
        for port in process.outputs
    ):
        sections.append(NF_LOAD_CONTENTS_FUNCTION)
    if any(process.condition is not None for process in workflow.processes):
        sections.append(NF_EXPRESSION_FUNCTIONS)
    if "nested_crossproduct" in _multi_input_methods(workflow).values():
        sections.append(NF_NEST_FUNCTION)
    if any(isinstance(connection, NfStepInputConnection) for connection in workflow.connections):
        sections.append(NF_STEP_INPUT_FUNCTION)
    floats = _float_texts(workflow)
    if any(floats.values()):
        sections.append(NF_FLOAT_TEXT_FUNCTION)
    outputs = [connection for connection in workflow.connections if isinstance(connection, NfWorkflowOutputConnection)]
    if outputs:
        sections.append(NF_RECORDED_PUBLISH_FUNCTION if record else NF_PUBLISH_FUNCTION)
    sections.extend(
        _render_process(process, tuple(name for name, _, _ in _multi_input_sources(workflow, process)),
                        floats[process.name], engine == "singularity")
        for process in workflow.processes
    )
    sections.append(_render_named_workflow(workflow))
    connected = _workflow_input_names(workflow)
    # A parameter no step reads is checked all the same, before the call, in sorted order, as a model
    # read back from its JSON holds its parameters.
    unread = "".join(f"    {_checked_parameter(workflow, name)}\n" for name in sorted(workflow.params)
                     if name not in connected)
    arguments = ",\n        ".join(_parameter_expression(workflow, name) for name in connected)
    call = f"{NF_PARSER_CHECK}{unread}    {workflow.name}({arguments})\n"
    if outputs:
        sections.append(f"workflow {{\n    main:\n{call}{_published_outputs(workflow, outputs, record)}}}")
        sections.append("output {\n" + "".join(f"    {connection.to_port} {{ }}\n" for connection in outputs) + "}")
    else:
        sections.append(f"workflow {{\n{call}}}")
    return "\n\n".join(sections) + "\n"


def render_nextflow_config(workflow: ExecutableNextflowWorkflow, engine: str = "docker") -> str:
    """Render the deterministic executor configuration.

    Args:
        workflow (ExecutableNextflowWorkflow): Validated executable IR.
        engine (str): The engine ``render_nextflow`` wrote the pipeline for.

    Returns:
        str: The ``nextflow.config`` text: the engine's line, enabled
            when a process has a container.
    """
    return NF_ENGINE_CONFIG[engine].format(enabled=str(workflow.containers_enabled).lower()) + "\n"


def _float_param(value: Any) -> Any:
    """A float as its Python text, which the entry check reads exactly; Nextflow reads a JSON zero without its sign."""
    if isinstance(value, list):
        return [_float_param(item) for item in value]
    return repr(value) if isinstance(value, float) else value


def nextflow_params(workflow: ExecutableNextflowWorkflow) -> dict[str, Any]:
    """The parameter values ``nextflow_params.json`` holds: each float parameter's floats as their Python text.

    Args:
        workflow (ExecutableNextflowWorkflow): Validated executable IR.

    Returns:
        dict[str, Any]: The JSON object of the params file.
    """
    params: dict[str, Any] = workflow.to_dict()["params"]
    return {name: _float_param(value) if _is_float(workflow.param_types[name]) else value
            for name, value in params.items()}


def remove_nextflow_artifacts(outdir: str | Path) -> None:
    """Remove the four fixed-name artifacts, so a workflow the lowering rejects leaves none."""
    for name in (NEXTFLOW_JSON, NEXTFLOW_SCRIPT, NEXTFLOW_CONFIG, NEXTFLOW_PARAMS):
        (Path(outdir) / name).unlink(missing_ok=True)


def write_nextflow_artifacts(
    workflow: ExecutableNextflowWorkflow,
    outdir: str | Path,
    engine: str = "docker",
) -> tuple[Path, Path, Path, Path]:
    """Validate every representation before writing the four artifacts: the pipeline, which records its outputs.

    Args:
        workflow (ExecutableNextflowWorkflow): Validated executable IR.
        outdir (str | Path): Output directory; created when missing.
        engine (str): What runs the containers, as ``render_nextflow``
            takes it.

    Returns:
        tuple[Path, Path, Path, Path]: Paths to the versioned JSON IR,
            ``workflow.nf``, ``nextflow.config``, and
            ``nextflow_params.json``, in that order.

    Raises:
        ValueError: Another engine, as ``render_nextflow`` raises it.
    """
    serialized = f"{workflow.to_json()}\n"
    script = render_nextflow(workflow, engine=engine)
    config = render_nextflow_config(workflow, engine)
    params = json.dumps(nextflow_params(workflow), indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    output = Path(outdir)
    return (
        _write_text(output / NEXTFLOW_JSON, serialized),
        _write_text(output / NEXTFLOW_SCRIPT, script),
        _write_text(output / NEXTFLOW_CONFIG, config),
        _write_text(output / NEXTFLOW_PARAMS, params),
    )
