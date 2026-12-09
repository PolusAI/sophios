"""The 0.2.0 step forms: each fixture `.wic` gives the values its runs say; the rules refuse what they refuse."""
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st

from properties.doors.harness import ArgsExec, LocalOracleExec
from sophios import diagnostics, driver
from sophios.api.python import Step, Tool, Workflow
from sophios.api.python import types as T
from sophios.kernel import abt, dynamics, statics, types
from sophios.surface import lift, wic

FIXTURES = (Path(__file__).parent / "fixtures").resolve()
FORMS = FIXTURES / "forms"
RUNS = sorted(FORMS.glob("*.runs.yml"))


def tool(name: str) -> Tool:
    """The tool `name.wic` among the forms."""
    return Tool.load(FORMS / f"{name}.wic")


class Mode(T.Enum):
    Fast = T.symbol()
    Accurate = T.symbol()


def _value(raw: Any, typ: types.Type) -> abt.Val:
    lit, diags = wic.check_yaml_literal(raw, typ)
    assert isinstance(lit, abt.Lit), diags
    return lit.value


@pytest.mark.fast
@pytest.mark.parametrize("runs", RUNS, ids=lambda path: path.name.removesuffix(".runs.yml"))
def test_a_form_gives_the_values_its_runs_say(runs: Path) -> None:
    """Each run of a form, with tools that echo their arguments, gives the outputs its `.runs.yml` lists."""
    wf = Workflow.load(FORMS / runs.name.replace(".runs.yml", ".wic")).to_kernel()
    output_types = statics.check_workflow(wf).output_types
    for run in yaml.safe_load(runs.read_text(encoding="utf-8")):
        inputs = {port.name: _value(run["inputs"][port.name], port.typ) for port in wf.inputs}
        res = dynamics.evaluate_workflow(wf, inputs, ArgsExec())
        assert isinstance(res, dynamics.Ok) and isinstance(res.value, abt.RecordVal)
        assert dict(res.value.fields) == {name: _value(run["outputs"][name], typ) for name, typ in output_types.items()}


def _rows_step() -> Step:
    return Step("p", tool("pair")).each(row=T.Inputs(rows=T.List(T.Record(k=T.Int, v=T.String))).rows)


def _ns() -> Any:
    return T.Inputs(ns=T.List(T.Int)).ns


_REFUSED: dict[str, tuple[diagnostics.Code, Any]] = {
    "a function given the wrong number of items": (
        diagnostics.Code.E102, lambda: _rows_step().when(lambda r, extra: r.k > extra)),
    "an item, then a value for the same port": (
        diagnostics.Code.E202, lambda: Step("p", tool("pair")).each(n=_ns()).bind(n=2)),
    "a value, then an item for the same port": (
        diagnostics.Code.E202, lambda: Step("p", tool("pair")).bind(n=1).each(n=_ns())),
    "one item named twice": (
        diagnostics.Code.E202, lambda: Step("p", tool("pair")).each(n=_ns()).each(n=_ns())),
    "a port no case of a match has": (
        diagnostics.Code.E203, lambda: Step.match("m", T.Inputs(mode=Mode).mode,
                                                  {Mode.Fast: tool("quick"), Mode.Accurate: tool("deep")}).bind(bogus=1)),
    "a string as a match key": (
        diagnostics.Code.E205, lambda: Step.match("m", T.Inputs(mode=Mode).mode,
                                                  {"Fast": tool("deep"), Mode.Accurate: tool("deep")})),
    "an output source that is not a source word": (
        diagnostics.Code.E102, lambda: T.Output(T.File, "*.bam")),  # type: ignore[arg-type]
    "two steps leaving one port unbound": (
        diagnostics.Code.E202, lambda: Workflow("w", steps=[Step("a", tool("pair")), Step("b", tool("quick"))])),
    "two step outputs with one name": (
        diagnostics.Code.E202, lambda: Workflow("w", steps=[Step("a", tool("pair")).bind(n=1, s="x"),
                                                            Step("b", tool("quick")).bind(n=2, s="y")])),
}


@pytest.mark.fast
@pytest.mark.parametrize("case", _REFUSED, ids=str)
def test_a_form_the_rules_refuse(case: str) -> None:
    """Each form the rules refuse is refused on the line that writes it, with its code."""
    code, build = _REFUSED[case]
    with pytest.raises(diagnostics.SophiosError) as refused:
        build()
    assert refused.value.diagnostic.code is code


@pytest.mark.fast
@given(first=st.integers(0, 9), last=st.integers(0, 9))
def test_binding_again_or_guarding_again_keeps_only_the_last(first: int, last: int) -> None:
    """`.bind(p=a).bind(p=b)` writes `.bind(p=b)`, and `.when(c1).when(c2)` writes `.when(c2)`."""
    wf_in = T.Inputs(floor=T.Int)
    twice = Step("p", tool("pair")).bind(n=first, s="x").when(wf_in.floor > first).bind(n=last).when(wf_in.floor > last)
    once = Step("p", tool("pair")).bind(n=last, s="x").when(wf_in.floor > last)
    assert abt.alpha_equiv(Workflow("w", steps=[twice]).to_kernel(), Workflow("w", steps=[once]).to_kernel())


@pytest.mark.fast
@given(value_first=st.booleans(), present=st.booleans(), count=st.integers(0, 3))
def test_a_branch_that_gives_a_record_runs_nothing(value_first: bool, present: bool, count: int) -> None:
    """A record value in a match table or a choose is a value wherever it sits; only tools take a binding."""
    shout = tool("shout")
    wf_in = T.Inputs(msg=T.Opt(T.String), count=T.Int)
    none = {"out": "none"}
    table: dict[Any, Any] = {T.Null: none, T.Some: shout} if value_first else {T.Some: shout, T.Null: none}
    said = Step.match("said", wf_in.msg, table).bind(msg=wf_in.msg)
    picked = Step.choose("picked", (wf_in.count > 1, none), default=shout).bind(msg="x")
    outputs = T.Outputs(picked=picked.outputs.out, said=said.outputs.out)
    built = Workflow("values", inputs=wf_in, steps=[said, picked], outputs=outputs).to_kernel()
    msg = abt.InjVal("Some", abt.StringVal("hi")) if present else abt.InjVal("Null", abt.UNIT_VAL)
    res = dynamics.evaluate_workflow(built, {"msg": msg, "count": abt.IntVal(count)}, ArgsExec())
    expected_said = "shout(msg=hi)" if present else "none"
    expected_picked = "none" if count > 1 else "shout(msg=x)"
    expected = (("picked", abt.StringVal(expected_picked)), ("said", abt.StringVal(expected_said)))
    assert res == dynamics.Ok(abt.RecordVal(expected))


@pytest.mark.fast
def test_inside_a_clause_the_port_name_is_its_value(tmp_path: Path) -> None:
    """`{label: --label {label}}` gives the value of an `Opt`, `{tags: --tag {tags}}` each item of a `List`."""
    tool_t = Tool.from_wic(FIXTURES / "tag_clauses.wic").to_kernel()
    args: dict[str, abt.Val] = {
        "tags": abt.ListVal((abt.StringVal("a"), abt.StringVal("b"))),
        "label": abt.InjVal("Some", abt.StringVal("x")),
        "quiet": abt.BoolVal(False),
    }
    res = LocalOracleExec(tmp_path).execute("tagged", tool_t, args)
    assert res == dynamics.Ok(abt.RecordVal((("line", abt.StringVal("--label x --tag a --tag b\n")),)))
    doc, _ = lift.to_wic_doc(tool_t)
    assert doc is not None and wic.from_wic(wic.write_wic(doc)) == (tool_t, ())


@pytest.mark.fast
@pytest.mark.parametrize(
    ("ref", "found"),
    (("shout", True), ("shout.wic", True), ("shout.v2", True), ("echo_tag.cwl", True), ("echo_tag", False)),
)
def test_the_ending_of_a_reference_decides_the_file(ref: str, found: bool) -> None:
    """`.cwl` and `.nf` name their file; anything else is the reference plus `.wic`, never a search across endings."""
    target, diags = driver.CompositeResolver(FIXTURES).resolve(ref)
    assert (target is not None) is found
    if not found:
        assert [diag.code for diag in diags] == [diagnostics.Code.E104]
