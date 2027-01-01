"""Property, parameterized, and fixture tests for `sophios.api.python` (0.2.0 Python SDK)."""
from __future__ import annotations

from collections.abc import Callable, Mapping
import functools
import operator
from pathlib import Path
import sys
from types import FunctionType
from typing import Any

from hypothesis import given, strategies as st
import pytest

from core.budgets import budget
from properties.doors.harness import ArgsExec
from sophios import diagnostics
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow, glob, path, read, stderr, stdout
from sophios.api.python import types as T
from sophios.doors.nextflow import has_nextflow_jvm
from sophios.kernel import abt, dynamics, statics
from sophios.surface import lift, syntax, wic

FAST = budget(75)
FIXTURES = Path(__file__).parent / "fixtures"


class _Mode(T.Enum):
    Fast = T.symbol()
    Accurate = T.symbol()


class _EchoExec:
    """Deterministic task executor returning port sum or task name for SDK dynamics properties."""

    def execute(self, step_id: str, task: abt.Task, args: Mapping[str, abt.Val]) -> dynamics.EvalResult:
        del step_id
        first = task.outputs[0]
        total = 0
        for val in args.values():
            if isinstance(val, abt.IntVal):
                total += val.value
            elif isinstance(val, abt.ListVal):
                total += len(val.items)
        return dynamics.Ok(abt.RecordVal(((first.name, abt.StringVal(str(total))),)))


def _make_sink_tool() -> Tool:
    tin = Inputs(n=T.Int, pairs_n=T.Int)
    return Tool(
        "sink_count",
        inputs=tin,
        outputs=Outputs(total=read(stdout)),
        command=["echo", tin.n, tin.pairs_n],
    )


def _build_relational_workflow(sink: Tool) -> Workflow:
    row_t = T.Record(k=T.String, v=T.Int)
    wf_in = Inputs(
        nested=T.List(T.List(T.Int), default=[[1, 2]]),
        maybes=T.List(T.Opt(T.Int), default=[1, T.Null]),
        extra=T.List(T.String, default=["a", "b"]),
        left=T.List(row_t, default=[{"k": "a", "v": 1}]),
        right=T.List(row_t, default=[{"k": "a", "v": 2}]),
        raw_num=T.Int(default=5),
        nums=T.List(T.Int, default=[3]),
        flags=T.Map(T.Bool, default={"go": True}),
        opt_tag=T.Opt(T.String, default=T.Null),
        mode=_Mode(default=_Mode.Fast),
    )
    flat = Step.flatten("flat", wf_in.nested)
    compact = Step.drop_nulls("compact", wf_in.maybes)
    prod = Step.product("prod", flat, wf_in.extra)
    grouped = Step.group_by("grouped", wf_in.left, key=lambda r: r.k)
    joined = Step.join("joined", wf_in.left, wf_in.right, on=lambda a, b: (a.k, b.k))
    boxed = Step.box("boxed", wf_in.raw_num)
    unboxed = Step.unbox("unboxed", boxed, T.Int)
    guarded = Step("guarded", sink, title="Summarize\nRows").bind(n=unboxed, pairs_n=wf_in.raw_num)
    guarded = guarded.when(
        (compact.len() >= 0)
        & (wf_in.nums.len() > 0)
        & (wf_in.nums[0] > 0)
        & (wf_in.flags.len() > 0)
        & wf_in.flags.has("go")
        & wf_in.flags["go"]
    )
    outputs = Outputs(
        flat=flat,
        compact=compact,
        prod=prod,
        grouped=grouped,
        joined=joined,
        unboxed=unboxed,
        summary=guarded.total,
    )
    return Workflow(
        "rel_wf",
        inputs=wf_in,
        steps=[flat, compact, prod, grouped, joined, boxed, unboxed, guarded],
        outputs=outputs,
    )


def _row_val(key: str, val: int) -> abt.RecordVal:
    return abt.RecordVal((("k", abt.StringVal(key)), ("v", abt.IntVal(val))))


@pytest.mark.fast
def test_tools_steps_and_workflows_are_immutable() -> None:
    """A `Tool`, a `Step` and a `Workflow` refuse a changed attribute, and `inputs` is never a plain dict."""
    sink = _make_sink_tool()
    step = Step("s", sink).bind(n=1, pairs_n=2)
    wf = Workflow("imm", steps=[step], outputs=Outputs(res=step.total))
    for frozen in (sink, step, wf):
        with pytest.raises(AttributeError):
            setattr(frozen, "name", "mutated")
    with pytest.raises(TypeError):
        Tool("bad_in", inputs={"x": T.Int}, command=["echo"])  # type: ignore[arg-type]


@pytest.mark.fast
@FAST
@given(
    chunks=st.lists(st.lists(st.integers(-5, 5), min_size=1, max_size=2), min_size=1, max_size=3),
    maybes=st.lists(st.none() | st.integers(-5, 5), max_size=5),
    left_rows=st.lists(st.tuples(st.sampled_from(("a", "b", "c")), st.integers(0, 9)), max_size=4),
    right_rows=st.lists(st.tuples(st.sampled_from(("a", "b", "c")), st.integers(0, 9)), max_size=4),
    raw_num=st.integers(-20, 20),
    head_num=st.integers(-3, 5),
    go=st.booleans(),
)
def test_relational_any_index_and_defaults_property(
    chunks: list[list[int]],
    maybes: list[int | None],
    left_rows: list[tuple[str, int]],
    right_rows: list[tuple[str, int]],
    raw_num: int,
    head_num: int,
    go: bool,
) -> None:
    """Relational steps, `drop_nulls`, `box`/`unbox`, `PIndex`, titles, and defaults round-trip and match Python."""
    sink = _make_sink_tool()
    wf = _build_relational_workflow(sink)
    wic_text = wf.write()
    assert "drop_nulls:" in wic_text
    reloaded = Workflow.load(text=wic_text)
    assert abt.alpha_equiv(wf.to_kernel(), reloaded.to_kernel())
    assert any(b.meta.step_id == "guarded" and b.meta.title == "Summarize\nRows" for b in reloaded.to_kernel().bindings)

    flat_py = [n for chunk in chunks for n in chunk]
    tags_py = [f"t{idx}" for idx in range(len(flat_py))]
    run_in: dict[str, abt.Val] = {
        "nested": abt.ListVal(tuple(abt.ListVal(tuple(abt.IntVal(n) for n in c)) for c in chunks)),
        "maybes": abt.ListVal(tuple(
            abt.InjVal("Null", abt.UNIT_VAL) if m is None else abt.InjVal("Some", abt.IntVal(m)) for m in maybes
        )),
        "extra": abt.ListVal(tuple(abt.StringVal(t) for t in tags_py)),
        "left": abt.ListVal(tuple(_row_val(k, v) for k, v in left_rows)),
        "right": abt.ListVal(tuple(_row_val(k, v) for k, v in right_rows)),
        "raw_num": abt.IntVal(raw_num),
        "nums": abt.ListVal((abt.IntVal(head_num),)),
        "flags": abt.MapVal((("go", abt.BoolVal(go)),)),
        "opt_tag": abt.InjVal("Null", abt.UNIT_VAL),
        "mode": abt.InjVal("Fast", abt.UNIT_VAL),
    }
    res = dynamics.evaluate_workflow(reloaded.to_kernel(), run_in, _EchoExec())
    assert isinstance(res, dynamics.Ok) and isinstance(res.value, abt.RecordVal)
    fields = res.value.fields
    assert fields["unboxed"] == abt.IntVal(raw_num)
    assert fields["compact"] == abt.ListVal(tuple(abt.IntVal(m) for m in maybes if m is not None))
    assert isinstance(fields["prod"], abt.ListVal) and len(fields["prod"].items) == len(flat_py) * len(tags_py)
    expected_joins = sum(1 for lk, _ in left_rows for rk, _ in right_rows if lk == rk)
    assert isinstance(fields["joined"], abt.ListVal) and len(fields["joined"].items) == expected_joins
    expected_summary = (
        abt.InjVal("Some", abt.StringVal(str(raw_num + raw_num)))
        if (head_num > 0 and go)
        else abt.InjVal("Null", abt.UNIT_VAL)
    )
    assert fields["summary"] == expected_summary


@pytest.mark.fast
def test_unbox_mismatch_and_index_bounds_dynamics() -> None:
    """`unbox` type mismatch and out-of-range/missing `PIndex` fail cleanly with `EvalError` at runtime."""
    shape_t = T.Sum(circle=T.Float, rect=T.Int)
    wf_in = Inputs(
        text=T.String, xs=T.List(T.Int), flags=T.Map(T.Bool),
        rows=T.List(T.Record(id=T.Int)), shape=shape_t,
    )
    boxed = Step.box("boxed", wf_in.text)
    bad_unbox = Step.unbox("bad_unbox", boxed, T.Int)
    wf_unbox = Workflow("bad_u", inputs=wf_in, steps=[boxed, bad_unbox], outputs=Outputs(n=bad_unbox))
    base_args: dict[str, abt.Val] = {
        "text": abt.StringVal("nope"),
        "xs": abt.ListVal(()),
        "flags": abt.MapVal(()),
        "rows": abt.ListVal((abt.RecordVal((("id", abt.IntVal(5)),)),)),
        "shape": abt.InjVal("circle", abt.FloatVal(1.0)),
    }
    res_u = dynamics.evaluate_workflow(wf_unbox.to_kernel(), base_args, _EchoExec())
    assert isinstance(res_u, dynamics.Fail) and isinstance(res_u.error, dynamics.EvalError)

    sink = _make_sink_tool()
    idx_step = Step("idx_s", sink).bind(n=1, pairs_n=1).when((wf_in.xs[0] > 0) & wf_in.flags["missing"])
    wf_idx = Workflow("bad_i", inputs=wf_in, steps=[idx_step], outputs=Outputs(r=idx_step.total))
    res_i = dynamics.evaluate_workflow(wf_idx.to_kernel(), base_args, _EchoExec())
    assert isinstance(res_i, dynamics.Fail) and isinstance(res_i.error, dynamics.EvalError)

    row_step = Step("row_s", sink).bind(n=1, pairs_n=1).when(
        (wf_in.rows[0].id == 5) & (wf_in.rows[0]["id"] == 5) & (wf_in.shape == shape_t.circle)
    )
    wf_row = Workflow("ok_row", inputs=wf_in, steps=[row_step], outputs=Outputs(r=row_step.total))
    res_r = dynamics.evaluate_workflow(wf_row.to_kernel(), base_args, _EchoExec())
    assert isinstance(res_r, dynamics.Ok) and isinstance(res_r.value, abt.RecordVal)
    assert res_r.value.fields["r"] == abt.InjVal("Some", abt.StringVal("2"))

    # Bad .len()/.has() types fail with E206; inputs literally named `len`/`has` remain valid vars.
    for bad_pred in (
        lambda: wf_in.text.len(),
        lambda: wf_in.xs.has("k"),
        lambda: wf_in.flags.has(1),  # type: ignore[arg-type]
    ):
        with pytest.raises(diagnostics.SophiosError) as exc:
            bad_pred()
        assert exc.value.diagnostic.code is diagnostics.Code.E206
    var_in = Inputs(len=T.Int, has=T.Bool)
    var_s = Step("vs", sink).bind(n=1, pairs_n=1).when((var_in.len > 0) & var_in.has)
    assert statics.check_workflow(Workflow("kw_ok", inputs=var_in, steps=[var_s]).to_kernel()).ok


@pytest.mark.fast
@pytest.mark.parametrize(
    ("port_name", "bad_arg"),
    [
        ("f", "/tmp/a.txt"),
        ("f", {"class": "File", "path": "/tmp/a.txt"}),
        ("d", "/tmp/dir"),
        ("m", "Fast"),
        ("n", True),
        ("n", None),
        ("n", T.Null),
    ],
)
def test_call_site_literal_refusals(port_name: str, bad_arg: Any) -> None:
    """2C call-site boundary rejects path strings/dicts for `File`/`Dir`, strings for `Enum`, `bool` for `Int`, and `None`."""
    tin = Inputs(
        f=T.Opt(T.File, default=T.Null),
        d=T.Opt(T.Dir, default=T.Null),
        m=_Mode(default=_Mode.Fast),
        n=T.Int(default=1),
    )
    tool = Tool("strict_ports", inputs=tin, outputs=Outputs(), command=["echo", tin.n])
    with pytest.raises(diagnostics.SophiosError) as exc:
        Step("s", tool).bind(**{port_name: bad_arg})
    assert exc.value.diagnostic.code is diagnostics.Code.E203


@pytest.mark.fast
def test_step_target_and_predicate_refusals() -> None:
    """A step runs a `Tool` or `Workflow` only; `String` ordering and `Enum`/`Opt` literal comparisons emit `E206`."""
    sink = _make_sink_tool()
    for bad_target in ("sink_count", Path("echo.cwl"), Step("s", sink), {"class": "CommandLineTool"}):
        with pytest.raises(TypeError):
            Step("s", bad_target)  # type: ignore[call-overload]

    wf_in = Inputs(a=T.String, b=T.String, m=_Mode, opt_n=T.Opt(T.Int), flags=T.List(T.Bool))
    assert not hasattr(wf_in.flags[0], "flag")
    with pytest.raises(TypeError):
        _ = (wf_in.a == "x") + "y"
    for op in ("__lt__", "__le__", "__gt__", "__ge__"):
        with pytest.raises(diagnostics.SophiosError) as exc_ord:
            getattr(wf_in.a, op)(wf_in.b)
        assert exc_ord.value.diagnostic.code is diagnostics.Code.E206
    for lhs, rhs in ((wf_in.m, "Fast"), (wf_in.opt_n, None)):
        with pytest.raises(diagnostics.SophiosError) as exc_eq:
            _ = lhs == rhs
        assert exc_eq.value.diagnostic.code is diagnostics.Code.E206


@pytest.mark.fast
@pytest.mark.needs_cwltool
def test_cwl_mapping_and_cross_door_composition(tmp_path: Path) -> None:
    """`Tool.load(mapping)` + `.cwl` + `std/*` + `0.2.0` subworkflows compose and compile cleanly to CWL."""
    decl_tool = _from_clt(FIXTURES / "echo_tag.cwl")
    assert isinstance(decl_tool.to_kernel(), abt.ExecTask)

    opaque_tool = _from_clt(FIXTURES / "needs_js.cwl")
    opaque_k = opaque_tool.to_kernel()
    assert isinstance(opaque_k, abt.OpaqueTask) and opaque_k.dialect == "cwl"
    with pytest.raises(diagnostics.SophiosError) as exc_lift:
        opaque_tool.write(scaffold=False)
    assert exc_lift.value.diagnostic.code is diagnostics.Code.E301
    stub = Tool.load(text=opaque_tool.write(scaffold=True))
    assert isinstance(stub.to_kernel(), abt.ScriptTask)

    cwl_tool = Tool.load(FIXTURES / "echo_tag.cwl")
    std_cat = Tool.load("std/cat")
    sub_wf = Workflow.load(FIXTURES / "calls_echo.wic")

    wf_in = Inputs(greeting=T.String)
    s_clt = Step("s_clt", decl_tool).bind(msg=wf_in.greeting)
    s_cwl = Step("s_cwl", cwl_tool).bind(msg=wf_in.greeting)
    s_cat = Step("s_cat", std_cat).bind(file=s_cwl.out)
    s_sub = Step("s_sub", sub_wf, title="Sub\nCall").bind(msg=wf_in.greeting)
    composed = Workflow(
        "cross_door",
        inputs=wf_in,
        steps=[s_clt, s_cwl, s_cat, s_sub],
        outputs=Outputs(prep=s_clt.out, cat_out=s_cat.stdout, sub=s_sub.out),
    )
    assert not composed.check()
    compiled = composed.compile(target="cwl", out=tmp_path / "cwl_out")
    assert compiled.ok and compiled.root_path is not None and compiled.root_path.is_file()
    assert compiled.artifact is not None and not any("/" in k for k in compiled.artifact.files)
    inlined = composed.compile(target="cwl", out=tmp_path / "cwl_inline", inline=True)
    assert inlined.ok and inlined.root_path is not None and inlined.artifact is not None
    assert list(inlined.artifact.files) == ["cross_door.cwl"]
    nf_compiled = composed.compile(target="nextflow", out=tmp_path / "nf_out")
    assert nf_compiled.ok and nf_compiled.root_path == tmp_path / "nf_out" / "nextflow_cross_door" / "workflow.nf"


def _from_text(path: Path) -> Tool | Workflow:
    """What a `.wic` fixture holds, read from its text so that it counts as built in this session."""
    text = path.read_text(encoding="utf-8")
    if text.startswith("tool:"):
        return Tool.load(text=text)
    return Workflow.load(text=text, base_dir=path.parent)


def _from_clt(path: Path) -> Tool:
    """A CWL fixture brought in through `Tool.load(mapping)`, so it exists only in memory."""
    document, _ = syntax.parse_yaml(path.read_text(encoding="utf-8"), str(path))
    return Tool.load(document)


def _calling(piece: Tool | Workflow) -> Workflow:
    """A workflow of one step, `call`, that runs `piece` on its own input and returns the step's whole value."""
    wf_in = Inputs(greeting=T.String)
    call = Step("call", piece).bind(**{piece.to_kernel().inputs[0].name: wf_in.greeting})
    return Workflow("outer", inputs=wf_in, steps=[call], outputs=Outputs(out=call))


def _references(node: object) -> set[str]:
    """Every reference a written document names in a `run:`, at any depth."""
    if isinstance(node, list):
        return set().union(*(_references(item) for item in node))
    if not isinstance(node, dict):
        return set()
    own = {node["run"]} if isinstance(node.get("run"), str) else set()
    return own.union(*(_references(value) for value in node.values()))


# How the piece a step calls was obtained, its fixture, the files the written text names, and whether it converts.
_PIECES = (
    (_from_text, "shout.wic", (), True),
    (_from_text, "calls_echo.wic", ("echo_tag.cwl",), True),
    (_from_clt, "echo_tag.cwl", (), True),
    (Tool.load, "shout.wic", ("shout",), True),
    (Tool.load, "echo_tag.cwl", ("echo_tag.cwl",), True),
    (Tool.load, "needs_js.cwl", ("needs_js.cwl",), False),
)


@pytest.mark.fast
@pytest.mark.parametrize(("obtain", "fixture", "files", "converts"), _PIECES)
def test_write_holds_what_was_built_and_names_what_was_read(
    obtain: Callable[[Path], Tool | Workflow], fixture: str, files: tuple[str, ...], converts: bool, tmp_path: Path
) -> None:
    """A step holds in place what was built here and names a file by reference; `convert=True` writes all in place."""
    built = _calling(obtain(FIXTURES / fixture))
    text = built.write()
    written, _ = wic.parse_wic(text)
    assert isinstance(written, wic.WorkflowWicDoc)
    assert isinstance(written.data["steps"]["call"]["run"], dict) is (fixture.removesuffix(".wic") not in files)
    assert {Path(ref).name for ref in _references(written.data)} == set(files)
    assert abt.alpha_equiv(Workflow.load(text=text, base_dir=FIXTURES).to_kernel(), built.to_kernel())

    if not converts:
        with pytest.raises(diagnostics.SophiosError) as refused:
            built.write(convert=True)
        assert refused.value.diagnostic.code is diagnostics.Code.E301
        return
    converted_text = built.write(convert=True)
    converted, _ = wic.parse_wic(converted_text)
    assert isinstance(converted, wic.WorkflowWicDoc) and not _references(converted.data)
    reloaded = Workflow.load(text=converted_text, base_dir=tmp_path).to_kernel()
    assert statics.check_workflow(reloaded).output_types == statics.check_workflow(built.to_kernel()).output_types


@pytest.mark.fast
@pytest.mark.parametrize(("loader", "fixture"), ((Tool.load, "echo_tag.cwl"),))
def test_something_loaded_is_written_only_by_converting_it(loader: Any, fixture: str) -> None:
    """What was loaded has no `.wic` text of its own: plain `write()` refuses, `convert=True` writes text that loads."""
    loaded = loader(FIXTURES / fixture)
    with pytest.raises(diagnostics.SophiosError) as refused:
        loaded.write()
    assert refused.value.diagnostic.code is diagnostics.Code.E301
    assert type(loaded).load(text=loaded.write(convert=True)).to_kernel().name == loaded.name


@pytest.mark.fast
def test_a_tool_with_no_text_and_no_file_cannot_be_written() -> None:
    """A step may call an in-memory tool that needs JavaScript, but the workflow's text cannot name it."""
    with pytest.raises(diagnostics.SophiosError) as refused:
        _calling(_from_clt(FIXTURES / "needs_js.cwl")).write()
    assert refused.value.diagnostic.code is diagnostics.Code.E301


@pytest.mark.fast
def test_an_explicit_null_argument_survives_the_lift() -> None:
    """A `Null` passed to an optional input with a default is written as null, not left for the default to fill."""
    tool = Tool("sample", inputs=Inputs(x=T.Opt(T.String, default="fallback")), command=["echo"])
    before = Workflow("demo", steps=[Step("s", tool).bind(x=T.Null)]).to_kernel()
    doc, diags = lift.to_wic_doc(before)
    assert doc is not None and not diags
    assert abt.alpha_equiv(before, Workflow.load(text=wic.write_wic(doc)).to_kernel())


@pytest.mark.fast
@pytest.mark.needs_cwltool
def test_each_workflow_reads_a_shared_step_on_its_own() -> None:
    """One step gives its port to one workflow, its whole value to another, and both to a third."""
    tool = Tool("t", inputs=Inputs(n=T.Int), outputs=Outputs(o=read(stdout), p=read(stderr)),
                command=["echo"])
    wf_in = Inputs(n=T.Int)
    shared = Step("s", tool).bind(n=wf_in.n)
    by_port = Workflow("a", inputs=wf_in, steps=[shared], outputs=Outputs(x=shared.o))
    by_value = Workflow("b", inputs=wf_in, steps=[shared], outputs=Outputs(rec=shared))
    both = Workflow("c", inputs=wf_in, steps=[shared], outputs=Outputs(x=shared.o, rec=shared))
    assert not by_port.check() and not by_value.check() and not both.check()


@pytest.mark.nextflow
@pytest.mark.skipif(not has_nextflow_jvm(), reason="Java 17+ and Nextflow 26+ required")
def test_cross_door_nextflow_composition(tmp_path: Path) -> None:
    """`Tool.load('.nf#PROC')` composes with a `0.2.0` subworkflow and compiles to CWL."""
    nf_tool = Tool.load(f"{FIXTURES / 'upper_proc.nf'}#UPPER")
    assert isinstance(nf_tool.to_kernel(), abt.ScriptTask)
    sub_wf = Workflow.load(FIXTURES / "calls_echo.wic")

    wf_in = Inputs(greeting=T.String)
    s_nf = Step("s_nf", nf_tool).bind(msg=wf_in.greeting)
    s_sub = Step("s_sub", sub_wf, title="Sub\nCall").bind(msg=s_nf.out)
    composed = Workflow(
        "cross_door_nf",
        inputs=wf_in,
        steps=[s_nf, s_sub],
        outputs=Outputs(sub=s_sub.out),
    )
    assert not composed.check()
    compiled = composed.compile(target="cwl", out=tmp_path / "cwl_out")
    assert compiled.ok and compiled.root_path is not None and compiled.root_path.is_file()


def _pair_tool(name: str = "pair", **extra: Any) -> Tool:
    tin = Inputs(n=T.Int, s=T.String, **extra)
    return Tool(name, inputs=tin, outputs=Outputs(out=read(stdout)), command=["echo"])


def _run(wf: Workflow, **inputs: abt.Val) -> abt.Val:
    """Evaluate `wf` after a round trip through its written `.wic`, which must hold the same workflow."""
    reloaded = Workflow.load(text=wf.write()).to_kernel()
    assert abt.alpha_equiv(wf.to_kernel(), reloaded)
    res = dynamics.evaluate_workflow(reloaded, inputs, ArgsExec())
    assert isinstance(res, dynamics.Ok)
    return res.value


@pytest.mark.fast
@FAST
@given(pairs=st.lists(st.tuples(st.integers(0, 9), st.sampled_from("abc")), max_size=3))
def test_each_walks_lists_together_in_one_call_and_nests_on_a_second(pairs: list[tuple[int, str]]) -> None:
    """`.each(n=xs, s=ys)` runs once per pair; `.each(n=xs).each(s=ys)` once per combination, grouped by `n`."""
    wf_in = Inputs(ns=T.List(T.Int), ss=T.List(T.String))
    pair = _pair_tool()
    together = Step("together", pair).each(n=wf_in.ns, s=wf_in.ss)
    nested = Step("nested", pair).each(n=wf_in.ns).each(s=wf_in.ss)
    wf = Workflow("loops", steps=[together, nested], outputs=Outputs(a=together.out, b=nested.out))
    ns = [n for n, _ in pairs]
    ss = [s for _, s in pairs]
    result = _run(
        wf,
        ns=abt.ListVal(tuple(abt.IntVal(n) for n in ns)),
        ss=abt.ListVal(tuple(abt.StringVal(s) for s in ss)),
    )
    together_py = abt.ListVal(tuple(abt.StringVal(f"pair(n={n},s={s})") for n, s in pairs))
    nested_py = abt.ListVal(
        tuple(abt.ListVal(tuple(abt.StringVal(f"pair(n={n},s={s})") for s in ss)) for n in ns)
    )
    assert result == abt.RecordVal((("a", together_py), ("b", nested_py)))


def _with_names(fn: Callable[..., Any], names: list[str]) -> Callable[..., Any]:
    """`fn` with the same body and its parameters renamed, in order, to `names`."""
    count = fn.__code__.co_argcount
    code = fn.__code__.replace(co_varnames=(*names[:count], *fn.__code__.co_varnames[count:]))
    return FunctionType(code, fn.__globals__, fn.__name__, fn.__defaults__, fn.__closure__)


def _every_slot_written(slot: Callable[[Callable[..., Any]], Callable[..., Any]]) -> list[str]:
    """One workflow per value slot, each slot holding a function of the items in scope, as written `.wic`."""
    row_t = T.Record(id=T.String, k=T.Int)
    wf_in = Inputs(grid=T.List(T.List(T.String)), rows=T.List(row_t), samples=T.List(T.Record(sample=T.String)),
                   floor=T.Int)
    tin = Inputs(msg=T.String, k=T.Int, label=T.Opt(T.File), bams=T.List(T.File))
    label = tin.label.opt(slot(lambda f: ["--label", f.nameroot]))
    bams = tin.bams.repeat("--bam", slot(lambda b: b.nameroot))
    tool = Tool("named", inputs=tin, outputs=Outputs(out=read(stdout)),
                command=["echo", label, bams])
    cells = Step("cells", tool).each(row=wf_in.grid).each(msg=slot(lambda r: r))
    scored = Step("scored", tool).each(row=wf_in.rows).bind(msg=slot(lambda r: r.id), k=slot(lambda r: r.k))
    scored = scored.when(slot(lambda r: r.k > wf_in.floor))
    by_id = Step.group_by("by_id", wf_in.rows, key=slot(lambda r: r.id))
    pairs = Step.join("pairs", wf_in.rows, wf_in.samples, on=slot(lambda a, b: (a.id, b.sample)))
    return [Workflow("w", steps=[step]).write() for step in (cells, scored, by_id, pairs)]


@pytest.mark.fast
@FAST
@given(names=st.lists(st.from_regex(r"x_[a-z][a-z0-9_]{0,6}", fullmatch=True), min_size=2, max_size=2, unique=True))
def test_every_value_slot_takes_a_function_whose_parameter_names_change_nothing(names: list[str]) -> None:
    """`.bind`, `.each`, `.when`, `key=`, `on=`, `.opt` and `.repeat` take a function of the items in scope."""
    def unchanged(fn: Callable[..., Any]) -> Callable[..., Any]:
        return fn

    def renamed(fn: Callable[..., Any]) -> Callable[..., Any]:
        return _with_names(fn, names)

    assert _every_slot_written(renamed) == _every_slot_written(unchanged)


_PAYLOAD_TYPES: dict[str, Any] = {"Int": T.Int, "String": T.String, "Unit": T.Unit}
_PAYLOAD_VALUES: dict[str, abt.Val] = {"Int": abt.IntVal(0), "String": abt.StringVal(""), "Unit": abt.UNIT_VAL}


@pytest.mark.fast
@FAST
@given(
    cases=st.dictionaries(st.sampled_from(("circle", "square", "paired", "single", "fast", "careful")),
                          st.sampled_from(sorted(_PAYLOAD_TYPES)), min_size=1, max_size=4),
    data=st.data(),
)
def test_a_match_on_a_declared_sum_is_keyed_by_its_cases(cases: dict[str, str], data: st.DataObject) -> None:
    """Every case of a declared `Sum` is a key (`Shape.circle`), and the match gives that case's branch."""
    shape = T.Sum({label: _PAYLOAD_TYPES[payload] for label, payload in cases.items()})
    wf_in = Inputs(shape=shape)
    picked = Step.match("picked", wf_in.shape, {getattr(shape, label): label for label in cases})
    chosen = data.draw(st.sampled_from(sorted(cases)))
    value = abt.InjVal(chosen, _PAYLOAD_VALUES[cases[chosen]])
    assert _run(Workflow("w", steps=[picked]), shape=value) == abt.RecordVal((("picked", abt.StringVal(chosen)),))


_WORD_VALUES: dict[str, abt.Val] = {
    "File": abt.FileVal("/data/reads.fq", "reads.fq"),
    "Dir": abt.DirVal("/data/images"),
    "String": abt.StringVal("sample"),
    "Int": abt.IntVal(3),
}


@pytest.mark.fast
@FAST
@given(words=st.lists(st.sampled_from(sorted(_WORD_VALUES)), min_size=2, max_size=4, unique=True), data=st.data())
def test_a_match_on_a_union_is_keyed_by_its_type_words(words: list[str], data: st.DataObject) -> None:
    """A union is keyed by its type words (`T.File`); the union's own attributes are the same keys."""
    union = functools.reduce(operator.or_, [getattr(T, word) for word in words])
    wf_in = Inputs(value=union)
    by_word = Step.match("picked", wf_in.value, {getattr(T, word): word for word in words})
    by_case = Step.match("picked", wf_in.value, {getattr(union, word): word for word in words})
    chosen = data.draw(st.sampled_from(words))
    for picked in (by_word, by_case):
        result = _run(Workflow("w", steps=[picked]), value=abt.InjVal(chosen, _WORD_VALUES[chosen]))
        assert result == abt.RecordVal((("picked", abt.StringVal(chosen)),))


@pytest.mark.fast
def test_tool_emit_and_uniform_write_with_handle_captures(tmp_path: Path) -> None:
    """`Tool.emit()`, `Artifact.write()`, `CompileResult.write()`, and handle-based captures round-trip cleanly."""
    inputs = Inputs(reads=T.File, out_dir=T.Dir)
    outputs = Outputs(
        counts=stdout(inputs.reads.nameroot, ".counts.txt"),
        masks=path(inputs.out_dir, T.Dir),
        logs=glob(inputs.reads.nameroot, "*.log", T.List(T.File)),
    )
    tool = Tool("align", inputs=inputs, outputs=outputs, command=["echo", inputs.reads, inputs.out_dir])

    wic_path = tmp_path / "align.wic"
    assert tool.write(wic_path) == wic_path.read_text(encoding="utf-8")
    assert Tool.load(wic_path).to_kernel() == tool.to_kernel()

    cwl_root = tool.emit("cwl").write(tmp_path / "cwl_tool")
    assert cwl_root.name == "align.cwl" and cwl_root.is_file()
    assert Tool.load(cwl_root).to_kernel().name == "align"

    nf_root = tool.emit("nextflow").write(tmp_path / "nf_tool")
    assert nf_root.is_file() and (tmp_path / "nf_tool" / "nextflow.config").is_file()

    wf_in = Inputs(reads=T.File, out_dir=T.Dir)
    step = Step("align", tool).bind(wf_in)
    wf = Workflow("align_wf", inputs=wf_in, steps=[step], outputs=Outputs(counts=step.counts))
    wf_path = tmp_path / "align_wf.wic"
    wf.write(wf_path)
    assert abt.alpha_equiv(Workflow.load(wf_path).to_kernel(), wf.to_kernel())
    compiled_root = wf.compile(target="cwl").write(tmp_path / "wf_cwl")
    assert compiled_root.is_file()
    assert not hasattr(T, "Inputs") and not hasattr(T, "Label") and not hasattr(T, "Labels")

    from sophios.api.python import Runtime
    s_in = Inputs(meta=T.Record(id=T.String), target=T.File | T.Dir, hdr=T.File)
    s_out = Outputs(n=read(stdout("res.txt"), T.Int), q=path("qc.txt", T.Opt(T.File)))
    script_t = Tool(
        "sc", inputs=s_in, outputs=s_out, env={"THREADS": Runtime.cores, "GREET": "hello world " + s_in.meta.id},
        stdin=s_in.hdr,
        args=["--out=" + s_in.meta.id + ".bam", s_in.target, s_in.target.basename],
        script='echo "$1"\n', labels=["fast_cpu"],
    )
    sc_step = Step("sc", script_t, labels=["stage1"])
    sc_wf = Workflow("sc_wf", steps=[sc_step], outputs=Outputs(summary={"n": sc_step.n}))
    sc_kernel = script_t.to_kernel()
    assert isinstance(sc_kernel, abt.ScriptTask) and sc_kernel.labels == frozenset({"fast_cpu"})
    assert dict(sc_kernel.env)["GREET"] == ("hello world ", abt.PortRef("meta", "id"))
    assert Workflow.load(text=sc_wf.write()).compile(target="nextflow").ok


@pytest.mark.fast
def test_regularized_python_api_surface(tmp_path: Path) -> None:
    """Regularized SDK: single `.load()`, `step.port`/`step['port']`/bare step, `Inputs[k]`, `Outputs` sinks."""
    from sophios import runners, sites
    from sophios.api.python import Needs, Stage, StageText

    assert not hasattr(Inputs, "wic_dict") and not hasattr(Needs, "to_wic_dict")
    assert not hasattr(Stage, "to_wic_dict") and not hasattr(StageText, "to_wic_dict")
    assert not hasattr(Tool, "from_wic") and not hasattr(Tool, "from_clt")
    assert not hasattr(Workflow, "from_wic") and not hasattr(Step, "output") and not hasattr(Step, "outputs")
    assert "RunConfig" in runners.__all__ and "read_config" not in runners.__all__

    with pytest.raises(TypeError):
        T.File(format="bio/fastq")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        T.Dir(format="image/zarr")  # type: ignore[call-arg]

    echo = Tool.load("std/echo")
    default_step = Step(echo).bind(message="hi")
    assert default_step.name == "echo"
    wf = Workflow("demo", steps=[default_step], outputs=Outputs(out=default_step.stdout))
    with pytest.raises(TypeError):
        wf.check(inputs={"x": 1})  # type: ignore[arg-type]
    missing_diags = wf.check(runner=runners.Cwltool(), target="cwl", inputs=Inputs.of(unknown="v"))
    assert any(d.severity is diagnostics.Severity.ERROR for d in missing_diags)
    if sys.platform != "win32":
        site = sites.Machine("ssh://h", runs="/r", bin="/b")
        site_diags = site.check(wf, inputs=Inputs.of(unknown="v"))
        assert [d.code for d in site_diags] == [d.code for d in missing_diags]
        with pytest.raises(diagnostics.SophiosError) as raised:
            site.submit(wf, inputs=Inputs.of(unknown="v"))
        assert [d.code for d in raised.value.diagnostics] == [d.code for d in site_diags]

    job = tmp_path / "job.yml"
    job.write_text("msg: hello\n", encoding="utf-8")
    loaded_inputs = Inputs.load(job)
    assert loaded_inputs.values == {"msg": "hello"} and loaded_inputs.source_file == job
    assert Inputs.of(msg="hello").values == {"msg": "hello"}
    cfg = runners.RunConfig("out").policy(runners.RunPolicy(retries=2))
    assert runners.read_config(cfg, local=True).policy == runners.RunPolicy(retries=2)

    names = ("name", "bind", "join", "opt", "flag", "repeat", "typ", "declared", "is_null", "ref_name")
    col = Step("s", Tool("colliding", outputs=Outputs(**{n: stdout for n in names}), command=["echo", "ok"]))
    wf_col = Workflow("wf_col", steps=[col], outputs=Outputs(**{n: col[n] for n in names}))
    assert tuple(n for n, _ in wf_col.to_kernel().outputs) == names

    s_in = Inputs(load=T.String)
    s_out = Outputs(
        dst=path(s_in["load"], ".txt"),
        tpl=path("{load}.txt"),
        lit=path("{{load}} y.txt"),
        meta=read("meta.txt"),
        log=stdout,
        many=glob("*.txt", T.List(T.File)),
    )
    sink_tool = Tool(
        "sink_t",
        inputs=s_in,
        outputs=s_out,
        command=["cp", "--out=" + s_out.dst, s_out.tpl, s_out.lit, s_out["meta"]],
        env={"OUT": s_out.dst, "TPL": s_out.tpl, "LIT": s_out.lit},
    )
    sink_kt = sink_tool.to_kernel()
    assert isinstance(sink_kt, abt.ExecTask) and isinstance(sink_kt.cmd, abt.Command)
    caps = {o.name: o.capture for o in sink_kt.outputs}
    assert caps["tpl"] == abt.PathCapture((abt.PortRef("load"), ".txt"))
    assert sink_kt.cmd.args[1] == abt.JoinWord((abt.HoleWord(abt.PortRef("load")), abt.LitWord(".txt")))
    assert dict(sink_kt.env)["TPL"] == (abt.PortRef("load"), ".txt")
    assert caps["lit"] == abt.PathCapture(("{load} y.txt",))
    assert sink_kt.cmd.args[2] == abt.LitWord("{load} y.txt")
    assert dict(sink_kt.env)["LIT"] == ("{load} y.txt",)
    for bad_port in ("log", "many"):
        with pytest.raises(diagnostics.SophiosError) as sink_exc:
            _ = s_out[bad_port]
        assert sink_exc.value.diagnostic.code is diagnostics.Code.E102

    one_str = Tool("one_str", inputs=Inputs(x=T.String), outputs=Outputs(v=read(stdout)), command=["echo", "{x}"])
    one_step = Step("one", one_str).bind(x=s_in["load"])
    wf_bare = Workflow("wf_bare", inputs=s_in, steps=[one_step], outputs=Outputs(out=one_step))
    wf_explicit = Workflow("wf_bare", inputs=s_in, steps=[one_step], outputs=Outputs(out=one_step.v))
    assert abt.alpha_equiv(wf_bare.to_kernel(), wf_explicit.to_kernel())
    zero_step = Step("z", Tool("noop", command=["true"]))
    with pytest.raises(diagnostics.SophiosError) as z_exc:
        Workflow("wf_z", steps=[zero_step], outputs=Outputs(bad=zero_step))
    assert z_exc.value.diagnostic.code is diagnostics.Code.E203

    r_in = Inputs(dyn=T.Any, xs=T.List(T.String), flag=T.Bool)
    ub = Step.unbox("ub", r_in.dyn, T.Opt(T.String))
    m_ub = Step.match("m_ub", ub, {T.Some: one_str, T.Null: T.Null}).bind(x=ub)
    guarded = Step("g", one_str).bind(x="ok").when(r_in.flag)
    m_g = Step.match("m_g", guarded, {T.Some: one_str, T.Null: T.Null}).bind(x=guarded)
    sc = Step("sc", one_str).each(x=r_in.xs)
    tbl_tool = Tool("tbl", outputs=Outputs(rows=read(stdout, T.List(T.Record(v=T.String)))), command=["echo", "[]"])
    tbl = Step("tbl", tbl_tool)
    gb = Step.group_by("gb", sc, key=lambda r: r.v)
    gb_tbl = Step.group_by("gb_tbl", tbl, key=lambda r: r.v)
    jn = Step.join("jn", sc, tbl, on=lambda a, b: (a.v, b.v))
    s1 = Step("s1", one_str).bind(x="hi")
    bx = Step.box("bx", s1)
    ubx = Step.unbox("ubx", bx, T.Record(v=T.String))
    pairs = Step.product("pr", r_in.xs, r_in.xs)
    wf_rec = Workflow(
        "wf_rec",
        inputs=r_in,
        steps=[ub, m_ub, guarded, m_g, sc, tbl, gb, gb_tbl, jn, s1, bx, ubx, pairs],
        outputs=Outputs(a=m_ub, b=m_g, g=gb, gt=gb_tbl, j=jn, u=ubx, p0=pairs._0),
    )
    assert wf_rec.compile(target="cwl").ok

    with pytest.raises(diagnostics.SophiosError) as partial_exc:
        Step(echo).bind(Inputs(message=T.String, extra=T.Int))
    assert partial_exc.value.diagnostic.code is diagnostics.Code.E203
    with pytest.raises(diagnostics.SophiosError) as mix_exc:
        Step(echo).bind(Inputs(message=T.String), message="hi")
    assert mix_exc.value.diagnostic.code is diagnostics.Code.E102
    with pytest.raises(diagnostics.SophiosError) as dn_exc:
        Step.drop_nulls("bad", Inputs(xs=T.List(T.Int)).xs)
    assert dn_exc.value.diagnostic.code is diagnostics.Code.E203
    dn_in = Inputs(xs=T.List(T.Opt(T.String)))
    dn_wf = Workflow("dn_wf", inputs=dn_in, steps=[Step.drop_nulls("ok", dn_in.xs)])
    assert dn_wf.compile(target="cwl").ok and dn_wf.compile(target="nextflow").ok

    class Mode(T.Enum):
        Fast = T.symbol()
        Careful = T.symbol()

    assert (Mode.Fast == Mode.Careful) is False and len({Mode.Fast: 1, Mode.Careful: 2}) == 2
    assert isinstance(Mode | T.Int, T._TypeSpec)
    ch_in = Inputs(flag=T.Bool, a=T.String, b=T.String)
    wf_ch = Workflow("ch_wf", steps=[Step.choose("c", (ch_in.flag, ch_in.a), default=ch_in.b)])
    assert {p.name for p in wf_ch.to_kernel().inputs} == {"flag", "a", "b"}
    m_step = Step("m", Tool("multi", outputs=Outputs(a=read(stdout), b=read(stderr)), command=["echo", "hi"]))
    wf_part = Workflow("p_wf", steps=[m_step, Step("u", echo).bind(message=m_step.a)])
    assert Workflow.load(text=wf_part.write()).name == "p_wf"
    conv = Tool("a2b", inputs=Inputs(x=T.File("fmt/a")),
                outputs=Outputs(y=path("o", T.File("fmt/b"))), command=["cp", "{x}", "o"])
    wf_conv = Workflow(
        "c_wf",
        steps=[
            Step("p", Tool("mka", outputs=Outputs(a=path("a", T.File("fmt/a"))), command=["touch", "a"])),
            Step("c", Tool("useb", inputs=Inputs(b=T.File("fmt/b")),
                 outputs=Outputs(ok=read(stdout)), command=["echo", "ok"])),
        ],
        converters=[conv],
    )
    assert Workflow.load(text=wf_conv.write()).compile(target="cwl").ok


@pytest.mark.fast
def test_load_resolves_base_dir_and_inputs_load_anchors_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`.load` resolves `base_dir`/`search_dirs` (preserving run root); `Inputs.load` anchors paths at its file."""
    from sophios import runners
    from sophios.runtime import preflight
    from sophios.runtime._bundle import lower_for_runtime

    echo = Tool.load("std/echo")
    wf_cases = (
        ("cwd/w.wic", "wf_cwd"),
        ("base/w.wic", "wf_base"),
        ("extra/lib.wic", "wf_extra"),
        ("base/sub/w.wic", "wf_sub"),
    )
    for rel, name in wf_cases:
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        Workflow(name, steps=[Step("s", echo).bind(message="hi")]).write(dest)
    Tool("t_cwd", command=["echo", "hi"]).write(tmp_path / "cwd/t.wic")
    Tool("t_base", command=["echo", "hi"]).write(tmp_path / "base/t.wic")
    monkeypatch.chdir(tmp_path / "cwd")

    base = tmp_path / "base"
    assert Workflow.load("w.wic", base_dir=base).name == "wf_base"
    assert Tool.load("t.wic", base_dir=base).name == "t_base"
    assert Workflow.load("lib.wic", base_dir=base, search_dirs=[tmp_path / "extra"]).name == "wf_extra"
    assert Workflow.load("sub/w.wic", base_dir=base)._base_dir == base

    jobs = tmp_path / "jobs"
    jobs.mkdir()
    data_file = jobs / "data.txt"
    data_file.write_text("hello\n", encoding="utf-8")
    inp = Inputs(data=T.File)
    wf = Workflow("cat_wf", inputs=inp, steps=[Step("cat", Tool.load("std/cat")).bind(file=inp.data)])
    for body in ("data: data.txt\n", "data:\n  class: File\n  path: data.txt\n"):
        job_file = jobs / "job.yml"
        job_file.write_text(body, encoding="utf-8")
        raw, src = runners.unwrap_inputs(Inputs.load(job_file))
        assert raw is not None and src is not None
        for target in ("cwl", "nextflow"):
            low = lower_for_runtime(
                wf.to_kernel(), target=target, inputs=raw, root_dir=tmp_path / "cwd",
                inputs_root_dir=src.parent, resolve_relative=True,
            )
            val = low.job_inputs["data"]
            assert Path(val["path"] if isinstance(val, dict) else val) == data_file.resolve()
            job = preflight.Job(low.bound_inputs, src.parent, str(src))
            assert preflight.path_problems((job,)) == []
    data_file.unlink()
    probs = preflight.path_problems((preflight.Job(low.bound_inputs, job_file.parent, str(job_file)),))
    assert probs[0].code is diagnostics.Code.E401 and "job.yml" in probs[0].message
