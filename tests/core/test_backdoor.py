"""The construct table, judged on drawn views: `apply` asks the back door about every construct a view holds, once, and
either lowers them all or refuses with every refusal at once."""
from collections import Counter
from collections.abc import Callable
from dataclasses import fields, replace
from typing import Any

import pytest
from hypothesis import given, settings, strategies as st

from sophios.cwl.backdoor import CWL
from sophios.ir.backdoor import AppliedView, BackDoor, Expand, Refuse, Refusals, apply
from sophios.ir.policy import RunPolicy
from sophios.ir.refusals import NotLowered
from sophios.ir.resolved import ResolvedStep, ResolvedWorkflow
from sophios.lang.diagnostics import Diagnostic, Severity, SophiosError
from sophios.lang.error_codes import SophiosErrorCode
from sophios.lang.needs import Inherited
from sophios.lang.sealed import ForeignItem, ForeignKind, Sealed
from sophios.lang.tools import ToolNode
from sophios.nextflow.backdoor.table import NEXTFLOW
from sophios.wic_types import Tool

from .strategies import views

_CODE = SophiosErrorCode.NF_FOREIGN_FEATURE
_ECHO = Tool('echo.cwl', {'class': 'CommandLineTool', 'cwlVersion': 'v1.2', 'baseCommand': 'echo', 'inputs': {},
                          'outputs': {}}).node
_CONSTRUCTS = tuple(each.name for each in fields(BackDoor) if each.name != 'dialect')


def _lowering(construct: str) -> Any:
    """A `Lower` whose one piece names `construct`."""
    return lambda node: (construct,)


def _refusal(construct: str, by_lower: set[str]) -> Any:
    """A refusal of `construct` with a fix that names it: by a `Lower` of each node if `by_lower` holds it, else whole."""
    if construct in by_lower:
        refusal = Diagnostic(Severity.ERROR, _CODE, construct, fix=f'fix-{construct}')
        return lambda node: Refusals((refusal,))
    return Refuse(_CODE, f'fix-{construct}')


def _door(answer: Callable[[str], Any]) -> BackDoor[str]:
    """A back door of a dialect no view seals, whose answer for each construct `answer` makes."""
    return BackDoor(dialect='door', **{construct: answer(construct) for construct in _CONSTRUCTS})


def _unscattered(step: ResolvedStep) -> tuple[ResolvedStep, ...]:
    return (replace(step, scatter=None),)


def _one_step(tool: ToolNode) -> ResolvedWorkflow:
    """A root workflow whose one step runs `tool`."""
    step = ResolvedStep('t', 't', tool, (), (), None, None, (), None)
    return ResolvedWorkflow('root', (), (), (step,), (), (), None, RunPolicy(), True, None)


def _steps(view: ResolvedWorkflow) -> list[ResolvedStep]:
    """Every step of `view`, at any depth."""
    inner = [each for step in view.steps if isinstance(step.run, ResolvedWorkflow) for each in _steps(step.run)]
    return [*view.steps, *inner]


@pytest.mark.fast
@settings(deadline=None)
@given(views(), st.sets(st.sampled_from(_CONSTRUCTS)))
def test_a_back_door_that_refuses_everything_reports_each_construct_once(drawn: tuple[ResolvedWorkflow, list],
                                                                         by_lower: set[str]) -> None:
    """Every construct the view holds is refused once, by the table or by its `Lower`, in one `NotLowered` with its
    code and its own fix, naming its step."""
    view, held = drawn
    backdoor = _door(lambda construct: _refusal(construct, by_lower))
    refused = apply(view, backdoor)
    assert isinstance(refused, NotLowered)
    reported = [each.to_json() for each in refused.diagnostics]
    assert Counter((each['fix'], each['step']) for each in reported) == Counter((f'fix-{c}', s) for c, s in held)
    assert {each['code'] for each in reported} == {str(_CODE)}
    assert all(each.fix is not None and each.fix in str(each) for each in refused.diagnostics)


@pytest.mark.fast
@settings(deadline=None)
@given(views())
def test_a_back_door_that_lowers_everything_lowers_each_construct_once(drawn: tuple[ResolvedWorkflow, list]) -> None:
    """Every node is lowered once, by the field of its construct, and keyed by its construct and step."""
    view, held = drawn
    backdoor = _door(_lowering)
    applied = apply(view, backdoor)
    assert isinstance(applied, AppliedView)
    assert applied.view == view
    assert all(set(pieces) == {key.construct} for key, pieces in applied.pieces.items())
    assert Counter((piece, key.step) for key, pieces in applied.pieces.items() for piece in pieces) == Counter(held)


@pytest.mark.fast
@settings(deadline=None)
@given(views())
def test_an_expanded_construct_is_rewritten_before_anything_is_lowered(drawn: tuple[ResolvedWorkflow, list]) -> None:
    """A scatter the table expands away is lowered by nobody, and every other construct still is, once."""
    view, held = drawn
    backdoor = _door(_lowering)
    applied = apply(view, replace(backdoor, scatter=Expand(_unscattered)))
    assert isinstance(applied, AppliedView)
    assert all(step.scatter is None for step in _steps(applied.view))
    lowered = Counter((piece, key.step) for key, pieces in applied.pieces.items() for piece in pieces)
    assert lowered == Counter(each for each in held if each[0] != 'scatter')


@pytest.mark.fast
@settings(deadline=None)
@given(views())
def test_an_expand_that_leaves_its_construct_is_a_defect(drawn: tuple[ResolvedWorkflow, list]) -> None:
    """A rewrite that gives back a scattered step is never lowered as if it were expanded."""
    view, held = drawn
    backdoor = _door(_lowering)
    leaving = replace(backdoor, scatter=Expand(lambda step: (step,)))
    if any(construct == 'scatter' for construct, _ in held):
        with pytest.raises(ValueError):
            apply(view, leaving)
    else:
        assert isinstance(apply(view, leaving), AppliedView)


@pytest.mark.fast
@settings(deadline=None)
@given(views())
def test_a_tool_its_loader_refused_is_reported_not_raised(drawn: tuple[ResolvedWorkflow, list]) -> None:
    """A tool step whose inherited body the loader refused is one more refusal, beside what else the view holds."""
    view, _ = drawn
    loader = SophiosError([Diagnostic(Severity.ERROR, SophiosErrorCode.INVALID_TOOL, 'refused')])
    refused_body = Inherited('EnvVarRequirement', {}, False, refused=loader)
    step = ResolvedStep('t', 't', _ECHO, (), (), None, None, (), None, inherited=(refused_body,))
    backdoor = _door(_lowering)
    refused = apply(replace(view, steps=(*view.steps, step)), backdoor)
    assert isinstance(refused, NotLowered)
    assert {each.code for each in refused.diagnostics} == {SophiosErrorCode.INVALID_TOOL}


@pytest.mark.fast
@pytest.mark.parametrize('items', [(), (ForeignItem(ForeignKind.TOOL_FEATURE, 'directive', 'process', 'a directive'),)])
def test_the_cwl_door_refuses_a_tool_sealed_in_another_language(items: tuple) -> None:
    """It refuses the tool's process and each item it cannot run, each with a fix."""
    tool = replace(_ECHO, sealed=Sealed('nextflow', (('script', 'echo hi'),), items))
    refused = apply(_one_step(tool), CWL)
    assert isinstance(refused, NotLowered)
    expected = {SophiosErrorCode.CWL_FOREIGN_PROCESS} | {SophiosErrorCode.CWL_FOREIGN_FEATURE for _ in items}
    assert {each.code for each in refused.diagnostics} == expected
    assert all(each.fix for each in refused.diagnostics)


@pytest.mark.fast
@pytest.mark.parametrize('dialect', ['cwl', 'nextflow'])
def test_the_nextflow_door_refuses_a_tool_its_loader_refused_whatever_sealed_it(dialect: str) -> None:
    """It writes no sealed source back, so no tool's body is another runner's to judge."""
    loader = SophiosError([Diagnostic(Severity.ERROR, SophiosErrorCode.INVALID_TOOL, 'refused')])
    tool = replace(_ECHO, sealed=Sealed(dialect), own=None, refused=loader)
    refused = apply(_one_step(tool), NEXTFLOW)
    assert isinstance(refused, NotLowered)
    assert {each.code for each in refused.diagnostics} == {SophiosErrorCode.INVALID_TOOL}
