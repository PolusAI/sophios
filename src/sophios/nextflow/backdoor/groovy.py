"""Values as the Groovy of a Nextflow script writes them, and the helpers every pipeline defines."""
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


def place(value: FileValue) -> str | None:
    """Where a File or Directory is, as Nextflow's `file()` reads it: a local path, or a URI of another scheme."""
    if value.location is None:
        return None
    text = value.location.text
    if value.location.uri and urlsplit(text).scheme == 'file':
        return unquote(urlsplit(text).path)
    return text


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

def sophiosTarget(value) {
    if( value instanceof List )
        return value.collect { item -> sophiosTarget(item) }
    return value instanceof nextflow.processor.TaskPath ? value.target : value
}

def sophiosBasename(value) {
    return value.toString().tokenize('/')[-1]
}

def sophiosContents(path) {
    if( path.size() > 65536 )
        error("Sophios: ${path.name} is ${path.size()} bytes; an output's text must be 65536 bytes or less")
    return path.text
}

def sophiosOne(files, String output) {
    if( files.size() > 1 )
        error("Sophios: output ${output} matched ${files.size()} files; it takes at most one")
    return files ? files[0] : []
}

def sophiosNumber(value) {
    if( value instanceof List )
        return value.collect { item -> sophiosNumber(item) }
    return value instanceof String ? new BigDecimal(value) : value
}

def sophiosObject(value) {
    if( value instanceof Path )
        return ['class': value.isDirectory() ? 'Directory' : 'File', 'path': value, 'basename': value.name]
    if( value instanceof List )
        return value.collect { item -> sophiosObject(item) }
    return value
}
'''
