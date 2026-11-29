"""What the Nextflow back door writes of a name and of a text, judged against small oracles: a name becomes an
identifier Nextflow reads as a name of its own, and a text a Groovy string that holds that text."""
import re
from typing import Literal

import pytest
from hypothesis import given, strategies as st

from sophios.nextflow.backdoor.groovy import fragment, string
from sophios.nextflow.backdoor.names import OWN, PROCESS_RESERVED, RESERVED, distinct, identifier

from ..budgets import FAST

_SURROGATES: tuple[Literal['Cs'], ...] = ('Cs',)
_TEXT = st.text(alphabet=st.characters(blacklist_categories=_SURROGATES), max_size=40)
#: A name, some of them beginning as the pipeline's own names do.
_NAME = _TEXT | st.builds(str.__add__, st.just(OWN), _TEXT)
_IDENTIFIER = re.compile(r'[a-z_][A-Za-z0-9_]*')
#: An escape of a Groovy string: a backslash and the character it stands for, or `\u` and four hex digits.
_ESCAPE = re.compile(r'\\(u[0-9a-fA-F]{4}|.)', re.DOTALL)


def _read(inside: str) -> str:
    """The text Groovy reads from the inside of a string whose escapes are `_ESCAPE`'s."""
    return _ESCAPE.sub(lambda found: chr(int(found[1][1:], 16)) if len(found[1]) == 5 else found[1], inside)


def _unescaped(inside: str, quote: str) -> bool:
    """Whether `inside` holds `quote` only after an odd run of backslashes, which escapes it."""
    for index, char in enumerate(inside):
        if char == quote and (len(inside[:index]) - len(inside[:index].rstrip('\\'))) % 2 == 0:
            return True
    return False


@pytest.mark.fast
@FAST
@given(st.lists(_NAME, max_size=4, unique=True), st.lists(_TEXT, max_size=2))
def test_each_name_becomes_an_identifier_of_its_own(names: list[str], taken: list[str]) -> None:
    """A name is a lower-case Groovy identifier no keyword, builtin or helper of the pipeline holds, and the names of
    one scope, none of them taken, are each a different one."""
    for name in names:
        for reserved in (RESERVED, PROCESS_RESERVED):
            word = identifier(name, reserved)
            assert _IDENTIFIER.fullmatch(word)
            assert word not in reserved
            assert not word.startswith(OWN) or word.endswith('_')
    words = list(distinct(names, taken=taken).values())
    assert len(set(words)) == len(names)
    assert not set(words) & set(taken)


@pytest.mark.fast
@FAST
@given(_TEXT)
def test_a_text_reaches_groovy_as_itself(text: str) -> None:
    """A text is a single-quoted string, and the inside of a GString, that Groovy reads as the text itself, with no
    control character written and no quote or `$` left to end or interpolate it."""
    quoted = string(text)
    assert quoted[0] == quoted[-1] == "'"
    assert _read(quoted[1:-1]) == text
    assert not _unescaped(quoted[1:-1], "'")
    inside = fragment(text)
    assert _read(inside) == text
    assert not _unescaped(inside, '"') and not _unescaped(inside, '$')
    assert not any(ord(char) < 32 or ord(char) == 127 for char in quoted + inside)
