"""Values as the Groovy of a Nextflow script writes them, and the helpers every pipeline defines."""
import math
import re
from typing import Any, Final
from urllib.parse import unquote, urlsplit

from ...lang.values import FileValue

_ESCAPES: Final = {ord('\\'): '\\\\', ord("'"): "\\'", **{code: f'\\u{code:04x}' for code in (*range(32), 127)}}
_GSTRING_ESCAPES: Final = {ord('\\'): '\\\\', ord('"'): '\\"', ord('$'): '\\$',
                           **{code: f'\\u{code:04x}' for code in (*range(32), 127)}}


def string(text: str) -> str:
    """`text` as a single-quoted Groovy string, which interpolates nothing."""
    return "'" + text.translate(_ESCAPES) + "'"


def fragment(text: str) -> str:
    """`text` as literal text inside a triple-quoted GString: a backslash, quote and dollar escaped."""
    return text.translate(_GSTRING_ESCAPES)


def glob(text: str) -> str:
    """`text` of a CWL glob as a Nextflow glob that matches what it matches: a backslash and a brace escaped, which
    CWL takes as they are, and each run of `*` one, which CWL does not take across folders."""
    escaped = text.replace('\\', '\\\\').replace('{', '\\{').replace('}', '\\}')
    return re.sub(r'\*+', '*', escaped)


def place(value: FileValue) -> str | None:
    """Where a File or Directory is, as Nextflow's `file()` reads it: a local path, a `file://` URI's among them."""
    if value.location is None:
        return None
    text = value.location.text
    if value.location.uri and urlsplit(text).scheme == 'file':
        return unquote(urlsplit(text).path)
    return text


def written_alike(value: float) -> bool:
    """Whether the Python text of `value`, which a command reads from the pipeline, is the text cwltool gives it: a
    finite float written with no exponent."""
    return math.isfinite(value) and 'e' not in repr(value)


def literal(value: Any) -> str:
    """A JSON value, or a File or Directory, as a Groovy expression: a float is its Python text, which a command
    reads, and a file is `file(...)` of where it is."""
    match value:
        case None:
            return 'null'
        case bool():
            return 'true' if value else 'false'
        case int():
            return str(value)
        case float():
            return string(repr(value))
        case str():
            return string(value)
        case FileValue():
            location = place(value)
            if location is None:
                raise ValueError('a File or Directory with no location has no Groovy value')
            return f'file({string(location)}, glob: false, checkIfExists: true)'
        case list():
            return '[' + ', '.join(literal(item) for item in value) + ']'
        case dict():
            if not value:
                return '[:]'
            return '[' + ', '.join(f'{string(str(key))}: {literal(item)}' for key, item in value.items()) + ']'
    raise TypeError(f'{value!r} is no JSON value')


#: The helpers a pipeline's processes and workflow call, each named with `names.OWN`.
HELPERS: Final = '''def sophiosQuote(value) {
    return "'" + value.toString().replace("'", "'\\"'\\"'") + "'"
}

def sophiosText(value) {
    return value == [] || value == null ? 'null' : value.toString()
}

def sophiosGiven(value, String input) {
    if( value == [] || value == null )
        error("Sophios: input ${input} has no value")
    return value
}

def sophiosTaskName(value, String where) {
    def name = value.toString()
    def segments = name.tokenize('/').findAll { segment -> segment != '.' }
    if( name.startsWith('/') || segments.size() != 1 || segments[0] == '..' || segments[0].startsWith('.sophios') )
        error("Sophios: ${where} ${name} is not the name of a file at the top of the task directory")
    return name
}

def sophiosTarget(value) {
    if( value instanceof List )
        return value.collect { item -> sophiosTarget(item) }
    return value instanceof nextflow.processor.TaskPath ? value.target : value
}

def sophiosBasename(value) {
    return value.toString().tokenize('/')[-1]
}

def sophiosContents(files, String output) {
    files.each { path ->
        if( path.size() > 65536 )
            error("Sophios: ${output}: ${path.name} is ${path.size()} bytes; an output's text must be 65536 bytes or less")
    }
    return files[0].text
}

def sophiosGlob(value) {
    return value.toString().replace('\\\\', '\\\\\\\\').replace('{', '\\\\{').replace('}', '\\\\}').replaceAll(/\\*+/, '*')
}

def sophiosGlobOrder(files) {
    if( !(files instanceof List) )
        return files
    return files.sort(false) { path ->
        java.net.URLEncoder.encode(path.toString(), 'UTF-8').replace('+', '%20').replace('*', '%2A')
            .replace('%7E', '~').replace('%2F', '/')
    }
}

def sophiosClassed(files, boolean directory, String output) {
    def listed = files instanceof List ? files : [files]
    def other = listed.find { path -> path.isDirectory() != directory }
    if( other != null )
        sophiosStop("Sophios: ${output}: ${other.name} is ${directory ? 'no Directory' : 'a Directory'}")
    return files
}

def sophiosOne(files, String what) {
    if( files.size() > 1 )
        error("Sophios: ${what} matched ${files.size()} files; it takes at most one")
    return files ? files[0] : []
}

def sophiosNumber(value) {
    if( value instanceof List )
        return value.collect { item -> sophiosNumber(item) }
    return value instanceof String ? new BigDecimal(value) : value
}

def sophiosStop(String message) {
    // An operator's failure is reported without its message: the log holds it.
    log.error(message)
    throw new IllegalStateException(message)
}

def sophiosFinite(double value, String where, String part, Map inputs) {
    if( Double.isNaN(value) || Double.isInfinite(value) )
        sophiosStop("Sophios: ${where}: ${part} is ${value} with inputs ${inputs}")
    // + 0.0d makes -0.0 0.0: JavaScript never tells them apart, Groovy's == does.
    return value + 0.0d
}

def sophiosRound(double value) {
    double floor = Math.floor(value)
    return value - floor >= 0.5d ? floor + 1.0d : floor
}

def sophiosRequired(value, String input, boolean listed) {
    if( !listed && (value == [] || value == null) )
        sophiosStop("Sophios: ${input} has no value")
    if( listed && value.any { item -> item == [] || item == null } )
        sophiosStop("Sophios: ${input} holds an item with no value")
    return value
}

def sophiosStepInput(String name, List values, List arrays, merge, pick, boolean defaulted) {
    def sources = defaulted ? values.subList(0, values.size() - 1) : values
    def joined = sources
    if( merge == 'merge_flattened' )
        joined = [sources, arrays].transpose().collectMany { pair -> pair[1] ? pair[0] : [pair[0]] }
    else if( merge == null && sources.size() == 1 )
        joined = sources[0]
    def value = joined
    if( pick != null ) {
        def present = joined.findAll { item -> item != [] }
        if( pick == 'all_non_null' )
            value = present
        else if( pick == 'first_non_null' && present || pick == 'the_only_non_null' && present.size() == 1 )
            value = present[0]
        else
            sophiosStop("Sophios: step input ${name}: ${pick} finds ${present.size()} values that are not null")
    }
    return defaulted && value == [] ? values[-1] : value
}

def sophiosCombinations(List lists, String method, String step) {
    if( method != 'dotproduct' )
        return lists.inject([[]]) { made, list -> made.collectMany { prefix -> list.collect { item -> prefix + [item] } } }
    def sizes = lists.collect { list -> list.size() }
    if( sizes.unique(false).size() > 1 )
        sophiosStop("Sophios: step ${step}: the inputs of its dotproduct scatter have the lengths ${sizes}")
    return (0..<sizes[0]).collect { index -> lists.collect { list -> list[index] } }
}

def sophiosJobs(List row, List scattered, String method, String step) {
    if( !scattered )
        return [[0] + row]
    def combinations = sophiosCombinations(scattered.collect { position -> row[position] }, method, step)
    return combinations.withIndex().collect { combination, index ->
        def job = [index] + row
        scattered.eachWithIndex { position, at -> job[position + 1] = combination[at] }
        return job
    }
}

def sophiosShape(List row, List scattered, String method) {
    def sizes = scattered.collect { position -> row[position].size() }
    if( !scattered || method == 'nested_crossproduct' )
        return sizes
    return [sizes.inject(1) { product, size -> product * size }]
}

def sophiosNest(List flat, List shape) {
    if( shape.size() == 1 )
        return flat
    def inner = shape.drop(1).inject(1) { product, size -> product * size }
    return (0..<shape[0]).collect { position ->
        sophiosNest(flat.subList(position * inner, (position + 1) * inner), shape.drop(1))
    }
}

def sophiosGathered(List rows, List shape) {
    def values = rows.sort(false) { row -> row[0] }.collect { row -> row[1] }
    return shape ? sophiosNest(values, shape) : values[0]
}

def sophiosPaths(value) {
    if( value instanceof List )
        return value.collectMany { item -> sophiosPaths(item) }
    return value instanceof Path ? [value] : []
}

def sophiosCopy(Path path, Map copies) {
    def taken = copies.values().collect { made -> made.name }
    def name = (1..taken.size() + 1).collect { copy -> copy == 1 ? path.name : path.name + '_' + copy }
        .find { candidate -> !(candidate in taken) }
    def target = workflow.outputDir.resolve(name)
    if( java.nio.file.Files.isDirectory(target, java.nio.file.LinkOption.NOFOLLOW_LINKS) )
        target.deleteDir()
    else
        java.nio.file.Files.deleteIfExists(target)
    target.parent.mkdirs()
    copies[path] = path.copyTo(target)
}

def sophiosPlaced(value, int depth, int none, Map copies, boolean named) {
    if( value == [] && none <= 0 )
        return null
    if( depth > 0 && value instanceof List )
        return value.collect { item -> sophiosPlaced(item, depth - 1, none - 1, copies, named) }
    if( !(value instanceof Path) )
        return value
    def holder = copies.keySet().find { path -> value.startsWith(path) }
    def placed = ['class': value.isDirectory() ? 'Directory' : 'File',
                  'path': copies[holder].resolve(holder.relativize(value).toString()).toString()]
    return named ? placed + ['basename': value.name] : placed
}

def sophiosPublished(List values, List names, List depths, List nones, boolean named) {
    def copies = [:]
    def order = (0..<names.size()).sort(false) { index -> names[index] }
    def paths = order.collectMany { index -> sophiosPaths(values[index]) }
    paths.findAll { path -> !paths.any { held -> path.parent.startsWith(held) } }
        .each { path -> if( !copies.containsKey(path) ) sophiosCopy(path, copies) }
    return (0..<names.size()).collect { index ->
        [names[index], sophiosPlaced(values[index], depths[index], nones[index], copies, named)]
    }
}
'''
