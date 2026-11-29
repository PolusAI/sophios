"""Sophios names as Nextflow identifiers: a port's within its process, a step's, a parameter's and an output's within
the pipeline."""
import re
from collections.abc import Iterable
from typing import Final

#: Words no Nextflow identifier can be: Groovy's keywords and type names, the literals, and the names a task resolves
#: before its own (nf-lang's ScriptLexer and ScriptAstBuilder, Nextflow 26.04): `task`, `log`, `channel`, Nextflow's
#: `session`, and the properties of the Groovy closure a process script is, which it reads before its inputs.
RESERVED: Final = frozenset({
    '_', 'abstract', 'as', 'assert', 'boolean', 'break', 'byte', 'case', 'catch', 'channel', 'char', 'class',
    'const', 'continue', 'def', 'default', 'delegate', 'directive', 'do', 'double', 'else', 'enum', 'extends',
    'false', 'final', 'finally', 'float', 'for', 'goto', 'if', 'implements', 'import', 'in', 'include', 'instanceof',
    'int', 'interface', 'log', 'long', 'maximumNumberOfParameters', 'metaClass', 'native', 'new', 'null', 'owner',
    'package', 'parameterTypes', 'private', 'protected', 'public', 'resolveStrategy', 'return', 'session', 'short',
    'static', 'super', 'switch', 'synchronized', 'task', 'this', 'thisObject', 'throw', 'throws', 'transient', 'true',
    'try', 'void', 'volatile', 'while',
})

#: What a process cannot be named besides: the names every script declares (nf-lang's ScriptDsl), which a process of
#: that name would shadow, and those Nextflow keeps for its own (its ScriptToGroovyVisitor's RESERVED_NAMES).
PROCESS_RESERVED: Final = RESERVED | frozenset({
    'baseDir', 'branchCriteria', 'env', 'error', 'exit', 'file', 'files', 'groupKey', 'launchDir', 'main',
    'moduleDir', 'multiMapCriteria', 'nextflow', 'params', 'print', 'printf', 'println', 'projectDir', 'record',
    'run', 'runScript', 'secrets', 'sendMail', 'sleep', 'tuple', 'workDir', 'workflow',
})

#: What the pipeline's own helpers and locals begin with; none ends with an underscore, which an identifier of a
#: Sophios name that begins with it is given.
OWN: Final = 'sophios'

_NOT_IDENTIFIER: Final = re.compile(r'[^A-Za-z0-9_]')


def identifier(name: str, reserved: frozenset[str] = RESERVED) -> str:
    """`name` as a Nextflow identifier: each character no identifier holds an underscore, then an underscore before
    one that would read as a class, a number or nothing, and after a word of `reserved` or one of the pipeline's
    own."""
    word = _NOT_IDENTIFIER.sub('_', name)
    if not word or not (word[0].islower() or word[0] == '_'):
        word = f'_{word}'
    if word in reserved or word.startswith(OWN):
        word = f'{word}_'
    return word


def clashes(names: Iterable[str]) -> list[tuple[str, ...]]:
    """Each set of `names`, in their order, that become one identifier."""
    taken: dict[str, list[str]] = {}
    for name in names:
        taken.setdefault(identifier(name), []).append(name)
    return [tuple(group) for group in taken.values() if len(group) > 1]


def distinct(names: Iterable[str], taken: Iterable[str] = (), reserved: frozenset[str] = RESERVED) -> dict[str, str]:
    """Each of `names`, all different, its own identifier past `reserved`, none of `taken`: the first to take an
    identifier keeps it, and a later one takes the first of it suffixed `_2`, `_3`, ... that is free."""
    given: dict[str, str] = {}
    used = set(taken)
    for name in names:
        word = identifier(name, reserved)
        count = 1
        while word in used:
            count += 1
            word = f'{identifier(name, reserved)}_{count}'
        used.add(word)
        given[name] = word
    return given
