"""A value the Nextflow back door lowers reads its none, `[]`, only where the value can be no empty list and
must not be none; any other join, pick, default, skipped list output, absent list input or output a tolerated exit
leaves with no file it refuses, with a code and a fix. A scatter CWL does not define it refuses too."""
from typing import Any

import pytest

from sophios.targets import resolved_view
from sophios.ir.backdoor import AppliedView, Refuse, Refusals, apply
from sophios.ir.policy import RunPolicy
from sophios.ir.refusals import NotLowered
from sophios.ir.resolved import Entry, InputRef, StepInput, WorkflowOutput, bind
from sophios.lang.error_codes import SophiosErrorCode
from sophios.lang.nodes import Value
from sophios.lang.types import Atom, List, Map, Merge, Pick, PortDeclaration, Record, Type, Union, Unknown, nullable
from sophios.nextflow.backdoor import NEXTFLOW
from sophios.nextflow.backdoor.pieces import Publish

from .testkit import compiled_case

_TEXT = Atom.STRING
_TEXTS = List(Atom.STRING)


def _port(types: tuple[Type, ...], merge: Merge | None, pick: Pick | None, default: Value, has_default: bool) -> StepInput:
    sources = tuple(InputRef(f'source{index}') for index in range(len(types)))
    entry = Entry(sources, merge, pick, False, default, has_default)
    return StepInput('words', None, entry, Unknown(), types, None)


@pytest.mark.fast
@pytest.mark.parametrize('types, merge, pick, default, has_default, refused', [
    ((_TEXT,), None, Pick.FIRST, None, False, True),                        # a pick of one source
    ((_TEXTS, _TEXTS), None, Pick.FIRST, None, False, True),                # a pick that would skip an empty list
    ((_TEXTS,), None, None, ['d'], True, True),                             # a default that would replace one
    ((nullable(_TEXT), _TEXT), None, None, None, False, True),              # a join that would hold none
    ((_TEXT, _TEXT), Merge.FLATTENED, None, 'd', True, True),               # a default beside a join
    ((Unknown(),), None, None, ['d'], True, True),                           # a default beside what may be a list
    ((Unknown(), Unknown()), None, Pick.FIRST, None, False, True),            # a pick over what may be lists
    ((Unknown(), _TEXT), Merge.FLATTENED, None, None, False, True),          # a flattening of what may be a list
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


@pytest.mark.fast
@pytest.mark.parametrize('type_, floats', [
    (List(List(Atom.FLOAT)), True),                                   # each float of a list of lists a number
    (nullable(Union((Atom.INT, Atom.FLOAT))), True),
    (List(Atom.STRING), False),
    (Map(Atom.FLOAT), None),                                          # a map, which the pipeline does not publish
    (Record((('a', Atom.FLOAT),)), None),                             # a record, whose fields are not published
    (Union((Atom.FLOAT, Atom.STRING)), None),                         # text, or a float the parameters hold as text
])
def test_a_workflow_output_publishes_each_float_as_a_number_or_is_refused(type_: Type, floats: bool | None) -> None:
    """A workflow output's floats, at any depth, are numbers again; a type it cannot publish so is refused."""
    assert not isinstance(NEXTFLOW.workflow_output, Refuse)
    lowered = NEXTFLOW.workflow_output(WorkflowOutput('o', PortDeclaration(type_), InputRef('i'), type_, None))
    if floats is None:
        assert isinstance(lowered, Refusals)
        assert [diagnostic.code for diagnostic in lowered.diagnostics] == [SophiosErrorCode.NF_OUTPUT_TYPE]
        assert all(diagnostic.fix for diagnostic in lowered.diagnostics)
    else:
        assert not isinstance(lowered, Refusals)
        assert [piece.floats for piece in lowered if isinstance(piece, Publish)] == [floats]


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


def _pairing(scatter: list[str], method: str | None) -> dict[str, Any]:
    """One step running a tool of two inputs, each a string where it is scattered and a list of them where not,
    scattered over `scatter` by `method`."""
    step: dict[str, Any] = {"id": "pair", "in": {"first": "words", "second": "words"}, "scatter": scatter}
    if method is not None:
        step["scatterMethod"] = method
    inputs = {name: {"type": "string" if name in scatter else "string[]"} for name in ("first", "second")}
    tool = {"id": "pair", "baseCommand": "echo", "inputs": inputs}
    return {"workflow": {"inputs": {"words": {"type": "string[]"}}, "outputs": {}, "steps": [step]}, "tools": [tool]}


@pytest.mark.fast
@pytest.mark.parametrize('scatter, method, refused', [
    (["first", "second"], None, True),
    ([], None, True),
    (["first", "second"], "product", True),
    (["first", "second"], "dotproduct", False),
    (["first"], None, False),
])
def test_a_scatter_cwl_does_not_define_is_refused(scatter: list[str], method: str | None, refused: bool) -> None:
    """Over no input, over two with no method, or by a method CWL lacks, a scatter is refused with a fix."""
    view = bind(resolved_view(compiled_case(_pairing(scatter, method))), values={"words": ["a", "b"]})
    applied = apply(view, NEXTFLOW)
    if refused:
        assert isinstance(applied, NotLowered)
        assert [diagnostic.code for diagnostic in applied.diagnostics] == [SophiosErrorCode.NF_SCATTER_SHAPE]
        assert all(diagnostic.fix for diagnostic in applied.diagnostics)
    else:
        assert isinstance(applied, AppliedView), applied


def _calling(scattered: Any) -> dict[str, Any]:
    """A call whose required file a step makes, so that partial failure may skip it, holding a scatter over
    `scattered`."""
    called = {"inputs": {"file": {"type": "File"}, "words": {"type": "string[]"}}, "outputs": {},
              "steps": [{"id": "read", "in": {"file": "file"}},
                        {"id": "each", "scatter": ["word"], "scatterMethod": "dotproduct", "in": {"word": scattered}}]}
    call = {"id": "called.wic", "subtree": called,
            "parentargs": {"in": {"file": {"wic_alias": "made"}, "words": "words"}}}
    workflow = {"inputs": {"name": {"type": "string"}, "words": {"type": "string[]"}}, "outputs": {},
                "steps": [{"id": "make", "in": {"name": "name"}, "out": [{"made": {"wic_anchor": "made"}}]}, call]}
    tools = [{"id": "make", "inputs": {"name": {"type": "string"}},
              "outputs": {"made": {"type": "File", "outputBinding": {"glob": "$(inputs.name)"}}}, "baseCommand": "touch"},
             {"id": "read", "inputs": {"file": {"type": "File"}}, "baseCommand": "cat"},
             {"id": "each", "inputs": {"word": {"type": "string"}}, "baseCommand": "echo"}]
    return {"workflow": workflow, "tools": tools}


@pytest.mark.fast
@pytest.mark.parametrize('scattered, refused', [({"wic_inline_input": ["a", "b"]}, False), ("words", True)])
def test_a_scatter_in_a_call_partial_failure_may_skip_is_refused_where_it_may_scatter_nothing(
        scattered: Any, refused: bool) -> None:
    """Over a list its call is given it is refused, with a fix: an empty one would read as the skipped call's none."""
    compiled = compiled_case(_calling(scattered), RunPolicy(partial_failure=True, success_codes=(1,)))
    applied = apply(bind(resolved_view(compiled), values={"name": "a", "words": []}), NEXTFLOW)
    if refused:
        assert isinstance(applied, NotLowered)
        assert [diagnostic.code for diagnostic in applied.diagnostics] == [SophiosErrorCode.NF_SCATTERED_CALL]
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
