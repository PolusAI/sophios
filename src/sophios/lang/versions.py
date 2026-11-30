"""The Sophios language versions, and the version each document is read under.

A newer version reads what an older one does, so no document needs a tag: an untagged root is the version the
compile asks for, else the newest, and any other untagged document is its caller's. A `wic: lang_version:` tag
holds a document to a version: it says no newer syntax and runs no newer document.
"""
from enum import StrEnum
from typing import Final

from .diagnostics import SophiosError
from .error_codes import SophiosErrorCode
from .spans import SourceSpan

#: Every version that has ever existed, oldest first. Append-only.
KNOWN_VERSIONS: Final[tuple[str, ...]] = ('0.0.1', '0.2.0')

#: The version of an untagged root no compile asks a version of.
NEWEST: Final = KNOWN_VERSIONS[-1]

#: The CWL versions a document may declare in its `cwlVersion:`, the ones cwltool runs. A plain `str` each: PyYAML
#: dispatches representers on exact type and cannot write a `StrEnum` member.
CWL_VERSIONS: Final[tuple[str, ...]] = ('v1.0', 'v1.1', 'v1.2')


class Syntax(StrEnum):
    """A construct that an older version cannot say."""

    TOOL = 'a tool (`command:` or `script:`)'


#: The version each construct is first syntax in.
SINCE: Final[dict[Syntax, str]] = {Syntax.TOOL: '0.2.0'}


def known(version: str, span: SourceSpan | None = None) -> str:
    """`version`, when it exists; asking for one that does not is reported, never coerced."""
    if version not in KNOWN_VERSIONS:
        raise SophiosError.error(
            SophiosErrorCode.UNKNOWN_LANG_VERSION,
            f'Unknown lang_version {version!r}. Known versions: {", ".join(KNOWN_VERSIONS)}', span=span)
    return version


def newer(version: str, than: str) -> bool:
    """Whether `version` comes after `than` in the history."""
    return KNOWN_VERSIONS.index(version) > KNOWN_VERSIONS.index(than)


def call(caller: str, callee: str, name: str) -> str | None:
    """Why a document of version `caller` cannot run `name`, of version `callee`; None when it can."""
    if not newer(callee, caller):
        return None
    return (f'This document is lang_version {caller} and runs {name}, which is lang_version {callee}: '
            f'{_fix(callee)}.')


def says(version: str, syntax: Syntax) -> str | None:
    """Why a document of `version` cannot say `syntax`; None when it can."""
    since = SINCE[syntax]
    if not newer(since, version):
        return None
    return (f'{syntax.value[0].upper()}{syntax.value[1:]} is lang_version {since} syntax, and this document is '
            f'lang_version {version}: {_fix(since)}.')


def _fix(version: str) -> str:
    """How an author lets a document be read as `version`."""
    return (f'remove the older version set for it (its `wic: lang_version:` tag, that of a document that runs it, '
            f'`--lang_version` or `compile(lang_version=)`), or set {version}')
