"""Property, parameterized, and fixture tests for `sophios.api.python` (0.2.0 SDK and legacy CLT bridge)."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from hypothesis import given, strategies as st
import pytest

from core.budgets import budget
from sophios import api as top_api
from sophios import diagnostics
import sophios.api.python as py_api
from sophios.api.python import Step, Tool, Workflow, legacy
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
    tin = T.Inputs(n=T.Int(), pairs_n=T.Int())
    return Tool(
        "sink_count",
        inputs=tin,
        outputs=T.Outputs(total=T.Output(T.String(), stdout=True, text=True)),
        command=["echo", tin.n, tin.pairs_n],
    )


def _build_relational_workflow(sink: Tool) -> Workflow:
    row_t = T.Record(k=T.String(), v=T.Int())
    wf_in = T.Inputs(
        nested=T.List(T.List(T.Int()), default=[[1, 2]]),
        extra=T.List(T.String(), default=["a", "b"]),
        left=T.List(row_t, default=[{"k": "a", "v": 1}]),
        right=T.List(row_t, default=[{"k": "a", "v": 2}]),
        raw_num=T.Int(default=5),
        nums=T.List(T.Int(), default=[3]),
        flags=T.Map(T.Bool(), default={"go": True}),
        opt_tag=T.Opt(T.String(), default=T.Null),
        mode=_Mode(default=_Mode.Fast),
    )
    flat = Step(T.flatten(wf_in.nested), name="flat")
    zipped = Step(T.zip(flat.output, wf_in.extra), name="zipped")
    prod = Step(T.product(flat.output, wf_in.extra), name="prod")
    grouped = Step(T.group_by(wf_in.left, key=lambda r: r.k), name="grouped")
    joined = Step(T.join(wf_in.left, wf_in.right, on=lambda l, r: (l.k, r.k)), name="joined")
    boxed = Step(T.box(wf_in.raw_num), name="boxed")
    unboxed = Step(T.unbox(boxed.output, T.Int()), name="unboxed")
    guarded = Step(
        sink(n=unboxed.output, pairs_n=wf_in.raw_num),
        name="guarded",
        title="Summarize\nRows",
        when=(wf_in.nums[0] > 0) & wf_in.flags["go"],
    )
    return Workflow(
        "rel_wf",
        inputs=wf_in,
        steps=[flat, zipped, prod, grouped, joined, boxed, unboxed, guarded],
        outputs=T.Outputs(
            flat=flat.output,
            zipped=zipped.output,
            prod=prod.output,
            grouped=grouped.output,
            joined=joined.output,
            unboxed=unboxed.output,
            summary=guarded.outputs.total,
        ),
    )


def _row_val(key: str, val: int) -> abt.RecordVal:
    return abt.RecordVal((("k", abt.StringVal(key)), ("v", abt.IntVal(val))))


@pytest.mark.fast
def test_public_namespaces_and_immutability() -> None:
    """`api.python`, `.types`, and `.legacy` expose exact `__all__` sets and freeze `Tool`/`Step`/`Workflow`."""
    assert top_api is not None
    assert py_api.__all__ == ["Step", "Tool", "Workflow"]
    expected_types = {
        "Any", "Bool", "Dir", "Enum", "File", "Float", "Inputs", "Int",
        "Label", "Labels", "List", "Map", "Needs", "Null", "Opt", "Output",
        "Outputs", "Record", "Runtime", "Stage", "StageText", "String",
        "Sum", "Unit", "box", "flatten", "group_by", "join", "product",
        "symbol", "unbox", "zip",
    }
    assert set(T.__all__) == expected_types
    expected_legacy = {
        "CommandLineTool", "Field", "Fields", "Input", "Inputs", "Output",
        "Outputs", "ToolBuilderValidationError", "ValidationResult", "cwl",
        "validate_cwl_document",
    }
    assert set(legacy.__all__) == expected_legacy
    with pytest.raises(AttributeError):
        _ = getattr(py_api, "CommandLineTool")

    sink = _make_sink_tool()
    step = Step(sink(n=1, pairs_n=2), name="s")
    wf = Workflow("imm", steps=[step], outputs=T.Outputs(res=step.outputs.total))
    for frozen in (sink, step, wf):
        with pytest.raises(AttributeError):
            setattr(frozen, "name", "mutated")
    with pytest.raises(TypeError):
        Tool("bad_in", inputs={"x": T.Int()}, command=["echo"])  # type: ignore[arg-type]


@pytest.mark.fast
@FAST
@given(
    chunks=st.lists(st.lists(st.integers(-5, 5), min_size=1, max_size=2), min_size=1, max_size=3),
    left_rows=st.lists(st.tuples(st.sampled_from(("a", "b", "c")), st.integers(0, 9)), max_size=4),
    right_rows=st.lists(st.tuples(st.sampled_from(("a", "b", "c")), st.integers(0, 9)), max_size=4),
    raw_num=st.integers(-20, 20),
    head_num=st.integers(-3, 5),
    go=st.booleans(),
)
def test_relational_any_index_and_defaults_property(
    chunks: list[list[int]],
    left_rows: list[tuple[str, int]],
    right_rows: list[tuple[str, int]],
    raw_num: int,
    head_num: int,
    go: bool,
) -> None:
    """Relational steps, `box`/`unbox`, `PIndex`, titles, and defaults round-trip through `.wic` and match Python."""
    sink = _make_sink_tool()
    wf = _build_relational_workflow(sink)
    reloaded = Workflow.from_wic(wf.write_wic())
    assert abt.alpha_equiv(wf.to_kernel(), reloaded.to_kernel())
    assert any(b.meta.step_id == "guarded" and b.meta.title == "Summarize\nRows" for b in reloaded.to_kernel().bindings)

    flat_py = [n for chunk in chunks for n in chunk]
    tags_py = [f"t{idx}" for idx in range(len(flat_py))]
    run_in: dict[str, abt.Val] = {
        "nested": abt.ListVal(tuple(abt.ListVal(tuple(abt.IntVal(n) for n in c)) for c in chunks)),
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
    wf_in = T.Inputs(text=T.String(), xs=T.List(T.Int()), flags=T.Map(T.Bool()))
    boxed = Step(T.box(wf_in.text), name="boxed")
    bad_unbox = Step(T.unbox(boxed.output, T.Int()), name="bad_unbox")
    wf_unbox = Workflow("bad_u", inputs=wf_in, steps=[boxed, bad_unbox], outputs=T.Outputs(n=bad_unbox.output))
    base_args: dict[str, abt.Val] = {
        "text": abt.StringVal("nope"),
        "xs": abt.ListVal(()),
        "flags": abt.MapVal(()),
    }
    res_u = dynamics.evaluate_workflow(wf_unbox.to_kernel(), base_args, _EchoExec())
    assert isinstance(res_u, dynamics.Fail) and isinstance(res_u.error, dynamics.EvalError)

    sink = _make_sink_tool()
    idx_step = Step(sink(n=1, pairs_n=1), name="idx_s", when=(wf_in.xs[0] > 0) & wf_in.flags["missing"])
    wf_idx = Workflow("bad_i", inputs=wf_in, steps=[idx_step], outputs=T.Outputs(r=idx_step.outputs.total))
    res_i = dynamics.evaluate_workflow(wf_idx.to_kernel(), base_args, _EchoExec())
    assert isinstance(res_i, dynamics.Fail) and isinstance(res_i.error, dynamics.EvalError)


@pytest.mark.fast
@pytest.mark.parametrize(
    ("port_name", "bad_arg"),
    [
        ("f", "/tmp/a.txt"),
        ("f", Path("/tmp/a.txt")),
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
    tin = T.Inputs(
        f=T.Opt(T.File(), default=T.Null),
        d=T.Opt(T.Dir(), default=T.Null),
        m=_Mode(default=_Mode.Fast),
        n=T.Int(default=1),
    )
    tool = Tool("strict_ports", inputs=tin, outputs=T.Outputs(), command=["echo", tin.n])
    with pytest.raises(diagnostics.SophiosError) as exc:
        tool(**{port_name: bad_arg})
    assert exc.value.diagnostic.code is diagnostics.Code.E203


@pytest.mark.fast
def test_step_target_and_predicate_refusals() -> None:
    """`Step(...)` requires a step expression; `String` ordering and `Enum`/`Opt` literal comparisons emit `E206`."""
    sink = _make_sink_tool()
    clt = legacy.CommandLineTool("echo_clt", inputs=legacy.Inputs(), outputs=legacy.Outputs()).base_command("echo")
    for bad_target in ("sink_count", Path("echo.cwl"), sink, clt):
        with pytest.raises(TypeError):
            Step(bad_target)  # type: ignore[arg-type]

    wf_in = T.Inputs(a=T.String(), b=T.String(), m=_Mode, opt_n=T.Opt(T.Int()))
    for op in ("__lt__", "__le__", "__gt__", "__ge__"):
        with pytest.raises(diagnostics.SophiosError) as exc_ord:
            getattr(wf_in.a, op)(wf_in.b)
        assert exc_ord.value.diagnostic.code is diagnostics.Code.E206
    for lhs, rhs in ((wf_in.m, "Fast"), (wf_in.opt_n, None)):
        with pytest.raises(diagnostics.SophiosError) as exc_eq:
            _ = lhs == rhs
        assert exc_eq.value.diagnostic.code is diagnostics.Code.E206


@pytest.mark.fast
def test_legacy_clt_and_cross_door_composition(tmp_path: Path) -> None:
    """`legacy.CommandLineTool` + `Tool.from_clt` compose with `.cwl`, `std/*`, and `0.0.1` titled `.wic`."""
    decl_clt = (
        legacy.CommandLineTool(
            "prep_msg",
            inputs=legacy.Inputs(text=legacy.Input(legacy.cwl.string, position=1)),
            outputs=legacy.Outputs(out=legacy.Output.stdout()),
        )
        .base_command("echo", "-n")
        .stdout("prep.txt")
    )
    assert decl_clt.validate().path.name == "prep_msg.cwl"
    decl_tool = Tool.from_clt(decl_clt)
    assert isinstance(decl_tool.to_kernel(), abt.ExecTask)

    js_in = legacy.Inputs(tag=legacy.Input(legacy.cwl.string, position=1, value_from="${ return inputs.tag; }"))
    js_clt = (
        legacy.CommandLineTool("gpu_eval", inputs=js_in, outputs=legacy.Outputs(done=legacy.Output.stdout()))
        .base_command("echo")
        .edam()
        .inline_javascript()
        .docker("alpine:3.20")
        .gpu(cuda_version_min="11.7", compute_capability="3.0", device_count_min=1)
        .initial_workdir([{"entryname": "note.txt", "entry": "hello"}])
        .stdout("gpu.txt")
    )
    assert js_clt.validate().path.name == "gpu_eval.cwl"
    opaque_tool = Tool.from_clt(js_clt)
    opaque_k = opaque_tool.to_kernel()
    assert isinstance(opaque_k, abt.OpaqueTask) and opaque_k.dialect == "cwl"
    with pytest.raises(diagnostics.SophiosError) as exc_lift:
        opaque_tool.write_wic(scaffold=False)
    assert exc_lift.value.diagnostic.code is diagnostics.Code.E301
    stub = Tool.from_wic(opaque_tool.write_wic(scaffold=True))
    assert isinstance(stub.to_kernel(), abt.ScriptTask)

    cwl_tool = Tool.load(FIXTURES / "echo_tag.cwl")
    std_cat = Tool.load("std/cat")

    legacy_wf = Workflow.load(FIXTURES / "legacy_titled.wic")
    titles = [b.meta.title for b in legacy_wf.to_kernel().bindings]
    assert titles == ["Greet\nUser", "Override\nSub"]

    wf_in = T.Inputs(greeting=T.String())
    s_clt = Step(decl_tool(text=wf_in.greeting), name="s_clt")
    s_cwl = Step(cwl_tool(msg=wf_in.greeting), name="s_cwl")
    s_cat = Step(std_cat(file=s_cwl.outputs.out), name="s_cat")
    s_leg = Step(legacy_wf(greeting=wf_in.greeting), name="s_leg", title="Legacy\nCall")
    composed = Workflow(
        "cross_door",
        inputs=wf_in,
        steps=[s_clt, s_cwl, s_cat, s_leg],
        outputs=T.Outputs(prep=s_clt.outputs.out, cat_out=s_cat.outputs.stdout, leg=s_leg.outputs.first_out),
    )
    assert not composed.check()
    compiled = composed.compile(target="cwl", out_dir=tmp_path / "cwl_out")
    assert compiled.ok and compiled.root_path is not None and compiled.root_path.is_file()


def _from_text(path: Path) -> Tool | Workflow:
    """What a `.wic` fixture holds, read from its text so that it counts as built in this session."""
    text = path.read_text(encoding="utf-8")
    if text.startswith("tool:"):
        return Tool.from_wic(text)
    return Workflow.from_wic(text, base_dir=path.parent)


def _from_clt(path: Path) -> Tool:
    """A CWL fixture brought in through `Tool.from_clt`, so it exists only in memory."""
    document, _ = syntax.parse_yaml(path.read_text(encoding="utf-8"), str(path))
    return Tool.from_clt(document)


def _calling(piece: Tool | Workflow) -> Workflow:
    """A workflow of one step, `call`, that runs `piece` on its own input and returns the step's whole value."""
    wf_in = T.Inputs(greeting=T.String())
    call = Step(piece(**{piece.to_kernel().inputs[0].name: wf_in.greeting}), name="call")
    return Workflow("outer", inputs=wf_in, steps=[call], outputs=T.Outputs(out=call.output))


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
    (Tool.from_wic, "shout.wic", ("shout.wic",), True),
    (Tool.load, "echo_tag.cwl", ("echo_tag.cwl",), True),
    (Workflow.load, "legacy_titled.wic", ("legacy_titled.wic",), True),
    (Tool.load, "needs_js.cwl", ("needs_js.cwl",), False),
)


@pytest.mark.fast
@pytest.mark.parametrize(("obtain", "fixture", "files", "converts"), _PIECES)
def test_write_wic_holds_what_was_built_and_names_what_was_read(
    obtain: Callable[[Path], Tool | Workflow], fixture: str, files: tuple[str, ...], converts: bool, tmp_path: Path
) -> None:
    """A step holds in place what was built here and names a file by reference; `convert=True` writes all in place."""
    built = _calling(obtain(FIXTURES / fixture))
    text = built.write_wic()
    written, _ = wic.parse_wic(text)
    assert isinstance(written, wic.WorkflowWicDoc)
    assert isinstance(written.data["steps"]["call"]["run"], dict) is (fixture not in files)
    assert {Path(ref).name for ref in _references(written.data)} == set(files)
    assert abt.alpha_equiv(Workflow.from_wic(text, base_dir=FIXTURES).to_kernel(), built.to_kernel())

    if not converts:
        with pytest.raises(diagnostics.SophiosError) as refused:
            built.write_wic(convert=True)
        assert refused.value.diagnostic.code is diagnostics.Code.E301
        return
    converted_text = built.write_wic(convert=True)
    converted, _ = wic.parse_wic(converted_text)
    assert isinstance(converted, wic.WorkflowWicDoc) and not _references(converted.data)
    reloaded = Workflow.from_wic(converted_text, base_dir=tmp_path).to_kernel()
    assert statics.check_workflow(reloaded).output_types == statics.check_workflow(built.to_kernel()).output_types


@pytest.mark.fast
@pytest.mark.parametrize(("loader", "fixture"), ((Tool.load, "echo_tag.cwl"), (Workflow.load, "legacy_titled.wic")))
def test_something_loaded_is_written_only_by_converting_it(loader: Any, fixture: str) -> None:
    """What was loaded has no `.wic` text of its own: plain `write_wic()` refuses, `convert=True` writes text that loads."""
    loaded = loader(FIXTURES / fixture)
    with pytest.raises(diagnostics.SophiosError) as refused:
        loaded.write_wic()
    assert refused.value.diagnostic.code is diagnostics.Code.E301
    assert type(loaded).from_wic(loaded.write_wic(convert=True)).to_kernel().name == loaded.name


@pytest.mark.fast
def test_a_tool_with_no_text_and_no_file_cannot_be_written() -> None:
    """A step may call an in-memory tool that needs JavaScript, but the workflow's text cannot name it."""
    with pytest.raises(diagnostics.SophiosError) as refused:
        _calling(_from_clt(FIXTURES / "needs_js.cwl")).write_wic()
    assert refused.value.diagnostic.code is diagnostics.Code.E301


@pytest.mark.fast
def test_an_explicit_null_argument_survives_the_lift() -> None:
    """A `Null` passed to an optional input with a default is written as null, not left for the default to fill."""
    tool = Tool("sample", inputs=T.Inputs(x=T.Opt(T.String(), default="fallback")), command=["echo"])
    before = Workflow("demo", steps=[Step(tool(x=T.Null), name="s")]).to_kernel()
    doc, diags = lift.to_wic_doc(before)
    assert doc is not None and not diags
    assert abt.alpha_equiv(before, Workflow.from_wic(wic.write_wic(doc)).to_kernel())


@pytest.mark.fast
def test_each_workflow_reads_a_shared_step_on_its_own() -> None:
    """One step gives its port to one workflow and its whole value to another; a single workflow cannot take both."""
    tool = Tool("t", inputs=T.Inputs(n=T.Int()), outputs=T.Outputs(o=T.Output(T.String(), stdout=True, text=True)),
                command=["echo"])
    wf_in = T.Inputs(n=T.Int())
    shared = Step(tool(n=wf_in.n), name="s")
    by_port = Workflow("a", inputs=wf_in, steps=[shared], outputs=T.Outputs(x=shared.outputs.o))
    by_value = Workflow("b", inputs=wf_in, steps=[shared], outputs=T.Outputs(rec=shared.output))
    assert not by_port.check() and not by_value.check()
    with pytest.raises(diagnostics.SophiosError) as mixed:
        Workflow("c", inputs=wf_in, steps=[shared], outputs=T.Outputs(x=shared.outputs.o, rec=shared.output))
    assert mixed.value.diagnostic.code is diagnostics.Code.E102


@pytest.mark.nextflow
@pytest.mark.skipif(not has_nextflow_jvm(), reason="Java 17+ and Nextflow 26+ required")
def test_cross_door_nextflow_composition(tmp_path: Path) -> None:
    """`Tool.load('.nf#PROC')` composes with `0.0.1` titled `.wic` and compiles to CWL."""
    nf_tool = Tool.load(f"{FIXTURES / 'upper_proc.nf'}#UPPER")
    assert isinstance(nf_tool.to_kernel(), abt.ScriptTask)
    legacy_wf = Workflow.load(FIXTURES / "legacy_titled.wic")

    wf_in = T.Inputs(greeting=T.String())
    s_nf = Step(nf_tool(msg=wf_in.greeting), name="s_nf")
    s_leg = Step(legacy_wf(greeting=s_nf.outputs.out), name="s_leg", title="Legacy\nCall")
    composed = Workflow(
        "cross_door_nf",
        inputs=wf_in,
        steps=[s_nf, s_leg],
        outputs=T.Outputs(leg=s_leg.outputs.first_out),
    )
    assert not composed.check()
    compiled = composed.compile(target="cwl", out_dir=tmp_path / "cwl_out")
    assert compiled.ok and compiled.root_path is not None and compiled.root_path.is_file()
