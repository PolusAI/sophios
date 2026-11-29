"""A value the Nextflow back door lowers reads its none, `[]`, only where the value can be no empty list and
must not be none; any other join, pick, default, skipped list output or absent list input it refuses, with a code
and a fix."""
from typing import Any

import pytest

from sophios.compiler import resolved_view
from sophios.ir.backdoor import AppliedView, Refuse, Refusals, apply
from sophios.ir.policy import RunPolicy
from sophios.ir.refusals import NotLowered
from sophios.ir.resolved import Entry, InputRef, StepInput, bind
from sophios.lang.error_codes import SophiosErrorCode
from sophios.lang.nodes import Value
from sophios.lang.types import Array, Atom, Merge, Pick, Type, nullable
from sophios.nextflow.backdoor import NEXTFLOW

from .testkit import compiled_case

_TEXT = Atom.STRING
_TEXTS = Array(Atom.STRING)


def _port(types: tuple[Type, ...], merge: Merge | None, pick: Pick | None, default: Value, has_default: bool) -> StepInput:
    sources = tuple(InputRef(f'source{index}') for index in range(len(types)))
    entry = Entry(sources, (), merge, pick, False, default, has_default)
    return StepInput('words', None, entry, Atom.ANY, types, None)


@pytest.mark.fast
@pytest.mark.parametrize('types, merge, pick, default, has_default, refused', [
    ((_TEXT,), None, Pick.FIRST, None, False, True),                        # a pick of one source
    ((_TEXTS, _TEXTS), None, Pick.FIRST, None, False, True),                # a pick that would skip an empty list
    ((_TEXTS,), None, None, ['d'], True, True),                             # a default that would replace one
    ((nullable(_TEXT), _TEXT), None, None, None, False, True),              # a join that would hold none
    ((_TEXT, _TEXT), Merge.FLATTENED, None, 'd', True, True),               # a default beside a join
    ((nullable(_TEXT), _TEXT), None, Pick.FIRST, None, False, False),
    ((_TEXTS, _TEXTS), Merge.FLATTENED, None, None, False, False),
    ((nullable(_TEXT),), None, None, 'd', True, False),
])
def test_a_step_input_is_refused_where_none_would_be_read_wrongly(types: tuple[Type, ...], merge: Merge | None,
                                                                  pick: Pick | None, default: Value,
                                                                  has_default: bool, refused: bool) -> None:
    """Refused by NF_JOIN with a fix exactly where `[]` would stand for an empty list or for a none it cannot hold."""
    assert not isinstance(NEXTFLOW.edge, Refuse)
    lowered = NEXTFLOW.edge(_port(types, merge, pick, default, has_default))
    assert isinstance(lowered, Refusals) == refused
    if isinstance(lowered, Refusals):
        assert [diagnostic.code for diagnostic in lowered.diagnostics] == [SophiosErrorCode.NF_JOIN]
        assert all(diagnostic.fix for diagnostic in lowered.diagnostics)


def _listing(conditional: bool) -> dict[str, Any]:
    """A step listing files, perhaps under a `when`, and an optional list workflow input, each a workflow output."""
    listing: dict[str, Any] = {"id": "touch_all", "in": {"go": "go"}, "out": ["result"]}
    if conditional:
        listing["when"] = "$(inputs.go)"
    workflow = {"inputs": {"go": {"type": "boolean"}, "unset": {"type": "string[]?"}},
                "outputs": {"listed": {"type": "File[]?", "outputSource": "touch_all/result"},
                            "words": {"type": "string[]?", "outputSource": "unset"}},
                "steps": [listing]}
    tool = {"id": "touch_all", "inputs": {"go": {"type": "boolean"}}, "baseCommand": "touch",
            "outputs": {"result": {"type": "File[]", "outputBinding": {"glob": "*.txt"}}}}
    return {"workflow": workflow, "tools": [tool]}


@pytest.mark.fast
@pytest.mark.parametrize('conditional, values, refused', [
    (True, {"go": False}, [SophiosErrorCode.NF_SKIPPED_OUTPUT, SophiosErrorCode.NF_ABSENT_OPTIONAL]),
    (False, {"go": False, "unset": []}, []),
])
def test_a_list_whose_none_would_be_empty_is_refused(conditional: bool, values: dict[str, Any],
                                                     refused: list[SophiosErrorCode]) -> None:
    """A skipped step's list output and a list workflow input with no value are refused, each with a fix."""
    view = bind(resolved_view(compiled_case(_listing(conditional))), values=values, outputs=["listed", "words"])
    applied = apply(view, NEXTFLOW)
    if refused:
        assert isinstance(applied, NotLowered)
        assert sorted(diagnostic.code for diagnostic in applied.diagnostics) == sorted(refused)
        assert all(diagnostic.fix for diagnostic in applied.diagnostics)
    else:
        assert isinstance(applied, AppliedView), applied


@pytest.mark.fast
@pytest.mark.parametrize('binding, type_, refused', [
    ({'glob': 'o.txt'}, 'File', False),
    ({'glob': 'o.txt', 'outputEval': '$(self[0])'}, 'File', True),
    ({'glob': 'o.txt', 'loadContents': True, 'outputEval': '$(self[0].contents)'}, 'string', True)])
def test_an_output_of_the_first_file_or_its_text_is_refused_under_partial_failure(
        binding: dict[str, Any], type_: str, refused: bool) -> None:
    """Refused with a fix: cwltool fails the run where a tolerated exit wrote no file for it; a file alone is none."""
    tool = {'id': 'T', 'inputs': {}, 'outputs': {'o': {'type': type_, 'outputBinding': binding}}}
    compiled = compiled_case({'tool': tool, 'out': [], 'job': {}}, RunPolicy(partial_failure=True, success_codes=(1,)))
    applied = apply(bind(resolved_view(compiled), values={}), NEXTFLOW)
    if refused:
        assert isinstance(applied, NotLowered)
        assert [diagnostic.code for diagnostic in applied.diagnostics] == [SophiosErrorCode.NF_TOLERATED_OUTPUT]
        assert all(diagnostic.fix for diagnostic in applied.diagnostics)
    else:
        assert isinstance(applied, AppliedView), applied
