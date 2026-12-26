"""Interlocking property tests for §3.2 coercion elaboration, 0.2.0 .wic <-> Python round-trip, and E1xx/E2xx."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from hypothesis import given, strategies as st
import pytest

from core.budgets import budget
from core.helpers import REPO_ROOT
from properties.doors.harness import ArgsExec
from properties.kernel.gen import GeneratedWorkflow, st_bool_pred, st_type, st_typed_workflow, st_val
from sophios import config, diagnostics, driver
from sophios.api.python import Inputs, Needs, Outputs, Runtime, StageText, Step, Tool, Workflow, glob, read, stderr, stdout
from sophios.api.python import types as T
from sophios.kernel import abt, dynamics, statics, types
from sophios.runtime._bundle import coerce_runtime_val
from sophios.surface import lift, syntax, wic

FAST = budget(150)


class _ConstExec:
    def __init__(
        self, fail_on: str | None = None, fail_all: bool = False, fixed_out: abt.Val | None = None
    ) -> None:
        self.fail_on = fail_on
        self.fail_all = fail_all
        self.fixed_out = fixed_out

    def execute(self, step_id: str, task: abt.Task, args: Mapping[str, abt.Val]) -> dynamics.EvalResult:
        if self.fail_all or (
            self.fail_on is not None and any(isinstance(v, abt.StringVal) and v.value ==
                                             self.fail_on for v in args.values())
        ):
            return dynamics.Fail(dynamics.TaskFailed(step_id, 1))
        out_pairs = tuple(
            (
                o.name,
                self.fixed_out
                if self.fixed_out is not None
                else (
                    abt.StringVal(f"{task.name}_ok")
                    if o.typ == types.STRING
                    else abt.FileVal(f"/{task.name}/{o.name}", f"{task.name}_{o.name}")
                ),
            )
            for o in task.outputs
        )
        return dynamics.Ok(abt.RecordVal(out_pairs))


def _expect_wf(text: str, resolver: syntax.ToolResolver) -> abt.Workflow:
    wf, diags = wic.from_wic(text, resolver=resolver)
    assert diags == () and isinstance(wf, abt.Workflow)
    return wf


@st.composite
def _st_valid_coercion(draw: st.DrawFn) -> tuple[dict[str, types.Type], abt.Expr, types.Type, types.Type]:
    """Generate valid §3.2 coercion pairs (Opt, Enum widening, Record width, File widen, Box, Union)."""
    t = draw(st_type(0))
    t2 = draw(st_type(0))
    wide_r = types.RecordT({"a": t, "b": t2})
    spec_f = types.file_t("image/tiff/ome", enc="gzip", companions=frozenset({".idx"}))
    narrow_e = types.enum_t("A", "B")
    cases: tuple[tuple[dict[str, types.Type], abt.Expr, types.Type, types.Type], ...] = (
        ({"x": t}, abt.Var("x"), t, types.opt_t(t)),
        ({"e": narrow_e}, abt.Var("e"), narrow_e, types.enum_t("A", "B", "C")),
        ({"r": wide_r}, abt.Var("r"), wide_r, types.RecordT({"a": t})),
        ({"f": spec_f}, abt.Var("f"), spec_f, types.file_t("image/tiff")),
        ({"f": spec_f}, abt.Var("f"), spec_f, types.file_t("image/tiff", "image/png")),
        ({"x": t}, abt.Var("x"), t, types.ANY),
        ({"f": types.FileT()}, abt.Var("f"), types.FileT(), types.SumT({"File": types.FileT(), "Dir": types.DirT()})),
    )
    return draw(st.sampled_from(cases))


@st.composite
def _st_forbidden_coercion(draw: st.DrawFn) -> tuple[types.Type, types.Type]:
    """Generate explicit §3.2 non-coercions (Enum->String, Int->Float, T->List(T), Opt(T)->T)."""
    t = draw(st_type(0))
    cases: tuple[tuple[types.Type, types.Type], ...] = (
        (types.enum_t("Fast", "Accurate"), types.STRING),
        (types.INT, types.FLOAT),
        (t, types.ListT(t)),
        (types.opt_t(t), t),
    )
    return draw(st.sampled_from(cases))


@pytest.mark.fast
@FAST
@given(valid=_st_valid_coercion(), invalid=_st_forbidden_coercion())
def test_coercion_elaboration_soundness_and_non_coercions(
    valid: tuple[dict[str, types.Type], abt.Expr, types.Type, types.Type],
    invalid: tuple[types.Type, types.Type],
) -> None:
    """Every §3.2 coercion produces a Kernel-valid expr of exact target type; forbidden coercions fire E203."""
    env, expr, actual_t, expected_t = valid
    coerced, diags = wic.coerce_expr(expr, actual_t, expected_t)
    assert diags == () and coerced is not None and statics.check_expr(env, coerced) == (expected_t, ())

    bad_src, bad_dst = invalid
    assert wic.coerce_expr(abt.Var("x"), bad_src, bad_dst)[1][0].code is diagnostics.Code.E203

    ambig_u = types.SumT({"String": types.STRING, "Enum": types.enum_t("Fast", "Accurate")})
    assert wic.check_yaml_literal("Fast", ambig_u)[1][0].code is diagnostics.Code.E203
    opt_u = types.opt_t(types.SumT({"Int": types.INT, "String": types.STRING}))
    opt_e, opt_d = wic.check_yaml_literal(3, opt_u)
    assert opt_d == () and opt_e == abt.Lit(abt.InjVal("Some", abt.InjVal("Int", abt.IntVal(3))), opt_u)
    assert wic.check_yaml_literal({1: 2}, types.MapT(types.INT))[1][0].code is diagnostics.Code.E203
    assert wic.check_yaml_literal({"a": 1, "b": 2}, types.RecordT({"a": types.INT}))[1][0].code is diagnostics.Code.E203
    assert wic.check_yaml_literal(float("nan"), types.FLOAT)[1][0].code is diagnostics.Code.E203
    assert wic.check_yaml_literal(float("inf"), types.FLOAT)[1][0].code is diagnostics.Code.E203


_PLACE = (Path(__file__).resolve().parent / "Fast").as_posix()
_ARMS: dict[str, tuple[types.Type, abt.Val]] = {
    "File": (types.FileT(), abt.FileVal(_PLACE, "Fast")),
    "Dir": (types.DirT(), abt.DirVal(_PLACE)),
    "String": (types.STRING, abt.StringVal("Fast")),
    "Enum": (types.enum_t("Fast", "Accurate"), abt.InjVal("Fast", abt.UNIT_VAL)),
}


@pytest.mark.fast
@FAST
@given(words=st.sets(st.sampled_from(sorted(_ARMS)), min_size=2), data=st.data())
def test_a_union_value_is_written_as_the_arm_both_readers_read_back(words: set[str], data: st.DataObject) -> None:
    """A union value, written by the lift, reads back as the same arm and value in `.wic` and in run inputs."""
    union = types.SumT({word: _ARMS[word][0] for word in words})
    label = data.draw(st.sampled_from(sorted(words)))
    value = abt.InjVal(label, _ARMS[label][1])
    written = lift.val_to_yaml(value, union)
    assert wic.check_yaml_literal(written, union) == (abt.Lit(value, union), ())
    assert coerce_runtime_val(written, union, port_name="p") == value


class _Mode(T.Enum):
    Fast = T.symbol()
    Accurate = T.symbol()


def _build_roundtrip_tools() -> tuple[Tool, Tool, Tool, Tool]:
    t_in = Inputs(
        filename=T.String, quiet=T.Bool(default=False), tag=T.Opt(T.String)
    )
    t_out = Outputs(
        file=glob("réport/*.txt", T.File("text/plain")),
        out_log=stdout("out.txt"),
        err_log=stderr("err.txt"),
    )
    touch = Tool(
        "touch",
        inputs=t_in,
        outputs=t_out,
        command=[
            "touch",
            "-t", Runtime.cores,
            t_in.quiet.flag("--msg", "hello world"),
            t_in.tag.opt("--tag"),
            "", "{x}", t_in.filename,
        ],
        container="alpine:3.20",
        needs=Needs(
            cores=2, memory="2 GiB", disk="10 GiB", time="10 m", gpus=1,
            gpu_runtime="12.6", gpu_capability="8.0",
        ),
        env={"LC_ALL": "C"},
        stage=[StageText("{filename}", "cfg.txt")],
    )
    cat_in = Inputs(file=T.File("text/plain"))
    cat = Tool(
        "cat",
        inputs=cat_in,
        outputs=Outputs(stdout=read(stdout)),
        env={"FILE": cat_in.file},
        stdin=cat_in.file,
        script='cat "$FILE"\n',
    )
    a_in = Inputs(items=T.List(T.String))
    quick = Tool(
        "quick_align",
        inputs=a_in,
        outputs=Outputs(bam=glob("*.bam", T.File)),
        entrypoint=[a_in.items.repeat("-i")],
        container="biocontainers/align:1.0",
    )
    deep = Tool(
        "deep_align",
        inputs=a_in,
        outputs=Outputs(bam=glob("*.bam", T.File)),
        command=["da", a_in.items.repeat()],
    )
    return touch, cat, quick, deep


def _build_roundtrip_wf(tools: tuple[Tool, Tool, Tool, Tool]) -> Workflow:
    touch, cat, quick, deep = tools
    wf_in = Inputs(
        names=T.List(T.String), tags=T.List(T.String), mode=_Mode,
        meta=T.Record(tag=T.String), flag=T.Bool, threshold=T.Int,
    )
    make = Step("make", touch, tolerate=True).each(filename=wf_in.names)
    nested = Step("nested", touch).each(filename=wf_in.tags).each(tag=wf_in.tags)
    show = Step("show", cat).each(file=make.file, drop_nulls=True)
    align = Step.match("align", wf_in.mode, {_Mode.Fast: quick, _Mode.Accurate: deep}).bind(items=show.stdout)
    guarded = Step("guarded", touch).bind(filename=wf_in.meta.tag).when(wf_in.flag)
    pick = Step.choose(
        "pick",
        (wf_in.flag & (wf_in.threshold > 2), quick),
        (~wf_in.flag, quick),
        default=deep,
        after=[align],
    ).bind(items=show.stdout)
    return Workflow(
        "greet",
        inputs=wf_in,
        steps=[make, nested, show, align, guarded, pick],
        outputs=Outputs(out=pick.bam, shown=show.stdout, grid_out=nested.file),
    )


@pytest.mark.fast
@FAST
@given(
    names=st.lists(st.sampled_from(("ok1", "ok2", "boom")), min_size=1, max_size=4),
    use_fast=st.booleans(),
    threshold=st.integers(0, 5),
)
def test_python_wic_equivalence(names: list[str], use_fast: bool, threshold: int) -> None:
    """Python API <-> write() preserves metadata, alpha-equivalence, and drop_nulls semantics."""
    tools = _build_roundtrip_tools()
    touch_k = tools[0].to_kernel()
    cat_k = tools[1].to_kernel()
    assert (
        all(wic.from_wic(t.write()) == (t.to_kernel(), ()) for t in tools)
        and isinstance(touch_k, abt.ExecTask)
        and isinstance(cat_k, abt.ScriptTask)
        and touch_k.needs.disk_bytes == 10 * 2**30
        and touch_k.needs.gpus == 1
        and touch_k.needs.gpu_runtime == "12.6"
        and touch_k.needs.gpu_capability == "8.0"
        and cat_k.stdin == abt.PortRef("file")
        and touch_k.stdout == ("out.txt",)
        and touch_k.stderr == ("err.txt",)
        and len(touch_k.stage) == 1
    )

    py_wf = _build_roundtrip_wf(tools)
    wic_wf = _expect_wf(py_wf.write(), syntax.DictResolver({}))
    assert abt.alpha_equiv(py_wf.to_kernel(), wic_wf)

    run_in: dict[str, abt.Val] = {
        "names": abt.ListVal(tuple(abt.StringVal(n) for n in names)),
        "tags": abt.ListVal((abt.StringVal("ok1"), abt.StringVal("ok2"))),
        "mode": abt.InjVal("Fast" if use_fast else "Accurate", abt.UNIT_VAL),
        "meta": abt.RecordVal((("tag", abt.StringVal("ok2")),)),
        "flag": abt.BoolVal(use_fast),
        "threshold": abt.IntVal(threshold),
    }
    ex = _ConstExec(fail_on="boom")
    py_res = dynamics.evaluate_workflow(py_wf.to_kernel(), run_in, ex)
    expected_bam = "quick_align_bam" if (not use_fast or threshold > 2) else "deep_align_bam"
    assert (
        py_res == dynamics.evaluate_workflow(wic_wf, run_in, ex)
        and isinstance(py_res, dynamics.Ok)
        and isinstance(py_res.value, abt.RecordVal)
        and isinstance(shown := py_res.value.fields["shown"], abt.ListVal)
        and len(shown.items) == sum(n != "boom" for n in names)
        and isinstance(out_f := py_res.value.fields["out"], abt.FileVal)
        and out_f.basename == expected_bam
    )


@pytest.mark.fast
def test_python_guards_symbolic_bool_and_duplicate_steps() -> None:
    """Python guards reject bool()/non-Bool when (E206), reserved binders (E102), and duplicate steps/tools (E202)."""
    inp = Inputs(flag=T.Bool, x=T.String, xs=T.List(T.String), y=T.Float)
    touch = _build_roundtrip_tools()[0]
    with pytest.raises(diagnostics.SophiosError) as exc_expr:
        bool(inp.flag)
    with pytest.raises(diagnostics.SophiosError) as exc_pred:
        bool(inp.flag == True)  # noqa: E712
    with pytest.raises(diagnostics.SophiosError) as exc_when:
        Step("touch", touch).bind(filename=inp.x).when(inp.x)
    with pytest.raises(diagnostics.SophiosError) as exc_inf:
        _ = inp.y > float("inf")
    codes = {exc_expr.value.diagnostic.code, exc_pred.value.diagnostic.code, exc_when.value.diagnostic.code}
    assert codes | {exc_inf.value.diagnostic.code} == {diagnostics.Code.E206}

    with pytest.raises(diagnostics.SophiosError) as exc_res:
        Step("touch", touch).each(null=inp.xs)
    with pytest.raises(diagnostics.SophiosError) as exc_port:
        Inputs(each=T.String)
    with pytest.raises(diagnostics.SophiosError) as exc_dup:
        s1 = Step("touch", touch).bind(filename=inp.x)
        s2 = Step("touch", touch).bind(filename=inp.x)
        Workflow("dup", inputs=inp, steps=[s1, s2], outputs=Outputs(out=s2.file))
    alt = Tool("touch", inputs=Inputs(x=T.String), outputs=Outputs(), command=["echo", "alt"])
    with pytest.raises(diagnostics.SophiosError) as exc_tool:
        s1 = Step("a", touch).bind(filename=inp.x)
        s2 = Step("b", alt).bind(x=inp.x)
        Workflow("dup_t", inputs=inp, steps=[s1, s2], outputs=Outputs(out=s1.file))
    assert exc_res.value.diagnostic.code is diagnostics.Code.E102
    assert exc_port.value.diagnostic.code is diagnostics.Code.E102
    assert exc_dup.value.diagnostic.code is diagnostics.Code.E202
    assert exc_tool.value.diagnostic.code is diagnostics.Code.E202


@st.composite
def _st_surface_error_case(draw: st.DrawFn) -> tuple[str, diagnostics.Code]:
    """Generate invalid 0.2.0 `.wic` documents covering Stage 1 (E101/E102/E104) and Stage 2 (E201-E206)."""
    cases: tuple[tuple[str, diagnostics.Code], ...] = (
        ("workflow: w\nsteps: [bad\n", diagnostics.Code.E101),
        ("# comment only\n", diagnostics.Code.E102),
        ("---\n", diagnostics.Code.E102),
        ("null\n", diagnostics.Code.E102),
        ("~\n", diagnostics.Code.E102),
        ("workflow: w\ninputs:\n  a: Int\n  a: Int\n", diagnostics.Code.E102),
        ("tool: t\ntodo: finish me\ncommand: echo hi\n", diagnostics.Code.E102),
        ("workflow: w\ninputs: { xs: List(Int) }\nsteps:\n  s: { run: t, each: { 'not': !* xs } }\n",
         diagnostics.Code.E102),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { run: t, on_failure: { tolerate: [0] }, in: { n: !* x } }\n", diagnostics.Code.E102),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { run: t, on_failure: { tolerate: '10-5' }, in: { n: !* x } }\n", diagnostics.Code.E102),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { run: t, on_failure: { tolerate: [256] }, in: { n: !* x } }\n", diagnostics.Code.E102),
        ("workflow: w\nsteps:\n  s: { run: missing_tool }\n", diagnostics.Code.E104),
        ("tool: bad_hole\ninputs: { x: Int }\ncommand: echo {typo}\n", diagnostics.Code.E201),
        ("workflow: w\nsteps:\n  s: { run: t, in: { n: !* future } }\n", diagnostics.Code.E201),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { run: t, in: { n: !* x }, out: { y: !& x } }\n",
         diagnostics.Code.E202),
        ("workflow: w\ninputs: { xs: List(Int) }\nsteps:\n  s: { run: t, each: { n: !* xs }, in: { n: 1 } }\n",
         diagnostics.Code.E202),
        ("workflow: w\noutputs:\n  s: !ii { a: b }\n", diagnostics.Code.E102),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { run: t, in: { n: !ii \"[1,\" } }\n", diagnostics.Code.E203),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { run: t, in: { n: !ii \"a: b\" } }\n", diagnostics.Code.E203),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { run: t, in: { n: !* x, bogus: 1 } }\n",
         diagnostics.Code.E203),
        ("tool: bad_out\noutputs: { s: String = stdout }\ncommand: echo hi\n", diagnostics.Code.E203),
        ("tool: old_out\noutputs: { f: File from \"*.txt\" }\ncommand: echo hi\n", diagnostics.Code.E102),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { choose: [{ when: 'x > 0', run: t }], in: { n: !* x } }\n", diagnostics.Code.E102),
        ("workflow: w\ninputs: { xs: List(Int) }\nsteps:\n  s: { run: t, each: { n: !* xs, drop_nulls: true } }\n", diagnostics.Code.E203),
        ("workflow: w\nsteps:\n  s: { run: t }\n", diagnostics.Code.E204),
        ("workflow: w\ninputs:\n  m: Enum(A, B)\nsteps:\n  s: { match: { on: !* m, cases: { A: 1 } } }\n", diagnostics.Code.E205),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { run: t, when: 'x', in: { n: !* x } }\n",
         diagnostics.Code.E206),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n"
         "  s: { choose: [{ when: 'x > 0', title: Big, run: t }, { else: 0 }], in: { n: !* x } }\n",
         diagnostics.Code.E102),
        ("workflow: w\ninputs: { m: Opt(Int) }\nsteps:\n"
         "  s: { match: { on: !* m, cases: { Some: { run: t, in: { n: !* m } }, Null: 0 } } }\n",
         diagnostics.Code.E102),
        ("workflow: w\nsteps:\n  s: { run: { tool: inner, command: 'echo {typo}' } }\n", diagnostics.Code.E201),
        ("tool: t2\ninputs: { each: String }\ncommand: echo\n", diagnostics.Code.E102),
        ("workflow: w\ninputs: { drop_nulls: Int }\n", diagnostics.Code.E102),
        ("workflow: w\ninputs: { xs: List(Int) }\nsteps:\n  s: { run: t, each: { n: !* xs, each: { n: !* xs } } }\n",
         diagnostics.Code.E202),
        ("workflow: w\ninputs:\n  m: Enum(A, B)\nsteps:\n"
         "  s: { match: { on: !* m, cases: { A: { run: t }, B: null } }, in: { n: 1, bogus: 1 } }\n",
         diagnostics.Code.E203),
        ("workflow: w\ninputs: { xs: List(List(Int)) }\nsteps:\n  s: { flatten: !* xs, in: { bogus: 1 } }\n",
         diagnostics.Code.E102),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { run: t, in: { n: !* x }, after: [x] }\n",
         diagnostics.Code.E201),
    )
    return draw(st.sampled_from(cases))


@pytest.mark.fast
@FAST
@given(case=_st_surface_error_case())
def test_stage_barriers_and_e1xx_e2xx_diagnostics(case: tuple[str, diagnostics.Code]) -> None:
    """Invalid 0.2.0 `.wic` docs emit exact E101-E104 / E201-E206 codes with non-empty fix and SourceSpan."""
    text, expected_code = case
    t_task = abt.ExecTask("t", (abt.PortDecl("n", types.INT),),
                          (abt.OutputDecl("y", types.INT),), abt.Command(abt.LitWord("t")))
    _, diags = wic.from_wic(text, resolver=syntax.DictResolver({"t": t_task}), path="bad.wic")
    assert any(
        d.code is expected_code and d.fix and d.span is not None and (
            expected_code is not diagnostics.Code.E101 or bool(d.upstream))
        for d in diags
    )


@pytest.mark.fast
@FAST
@given(gen=st_typed_workflow())
def test_a_lifted_workflow_loads_alone_and_evaluates_the_same(gen: GeneratedWorkflow) -> None:
    """The lift refuses with E301 or E302, or writes text that loads with no registry and evaluates as the original."""
    doc, diags = lift.to_wic_doc(gen.workflow)
    if doc is None:
        assert diags and all(diag.code in (diagnostics.Code.E301, diagnostics.Code.E302) for diag in diags)
        return
    reloaded = Workflow.load(text=wic.write_wic(doc)).to_kernel()
    original_result = dynamics.evaluate_workflow(gen.workflow, gen.inputs, gen.executor)
    assert dynamics.evaluate_workflow(reloaded, gen.inputs, gen.executor) == original_result


#: Every file of the repository's fixtures and tutorials a door may read.
_READ_FILES = sorted(
    path.relative_to(REPO_ROOT)
    for folder in ("docs", "tests")
    for suffix in ("wic", "cwl", "nf")
    for path in (REPO_ROOT / folder).rglob(f"*.{suffix}")
)
#: Workflows a door reads that 0.2.0 cannot say yet: a loop over a list written in place.
_NO_020_FORM = frozenset({
    "tests/properties/doors/fixtures/nextflow/v1_scatter/scatter_pipe.nf",
    "tests/properties/doors/fixtures/nextflow_cases/lift_shapes/main.nf",
})


class _DrawnTools:
    """Each tool gives drawn outputs, the same for the same arguments, so a step fed other values gives others."""

    def __init__(self, data: st.DataObject) -> None:
        self.data = data
        self.given: dict[tuple[str, tuple[tuple[str, abt.Val], ...]], abt.Val] = {}

    def execute(self, step_id: str, task: abt.Task, args: Mapping[str, abt.Val]) -> dynamics.EvalResult:
        del step_id
        key = (task.name, tuple(sorted(args.items())))
        if key not in self.given:
            self.given[key] = self.data.draw(st_val(types.RecordT({o.name: o.typ for o in task.outputs})))
        return dynamics.Ok(self.given[key])


def _read(path: Path) -> abt.Task | abt.Workflow | None:
    """What a door makes of `path` with the search folders of its `sophios.toml`, or None when it refuses the file."""
    project = config.load_config(path)
    folders = [Path(raw) for section in ("search_paths_cwl", "search_paths_wic")
               for raw in project[section].get("global", [])]
    try:
        return driver.load(path, base_dir=path.parent, search_dirs=folders).kernel
    except diagnostics.SophiosError:
        return None


def _written_and_read_back(rel_path: Path, out_dir: Path) -> tuple[abt.Workflow, abt.Workflow] | None:
    """The workflow a door reads from `rel_path` and what its 0.2.0 text reads back to; None for a tool or a refusal."""
    original = _read(REPO_ROOT / rel_path)
    if not isinstance(original, abt.Workflow):
        return None
    doc, diags = lift.to_wic_doc(original)
    if rel_path.as_posix() in _NO_020_FORM:
        assert doc is None and {diag.code for diag in diags} == {diagnostics.Code.E301}
        return None
    assert doc is not None, [diag.code for diag in diags]
    written = out_dir / f"{original.name}.wic"
    written.write_text(wic.write_wic(doc), encoding="utf-8")
    reloaded = driver.load(written, base_dir=out_dir).kernel
    assert isinstance(reloaded, abt.Workflow)
    return original, reloaded


@pytest.fixture(scope="module", name="read_back")
def _read_back(tmp_path_factory: pytest.TempPathFactory) -> Callable[[Path], tuple[abt.Workflow, abt.Workflow] | None]:
    """Write and read back each file once for the module."""
    pairs: dict[Path, tuple[abt.Workflow, abt.Workflow] | None] = {}

    def read_back(rel_path: Path) -> tuple[abt.Workflow, abt.Workflow] | None:
        if rel_path not in pairs:
            pairs[rel_path] = _written_and_read_back(rel_path, tmp_path_factory.mktemp("lifted"))
        return pairs[rel_path]

    return read_back


@pytest.mark.parametrize("rel_path", _READ_FILES, ids=str)
@budget(5)
@given(data=st.data())
def test_a_workflow_a_door_reads_is_written_and_evaluates_the_same(
    rel_path: Path, read_back: Callable[[Path], tuple[abt.Workflow, abt.Workflow] | None], data: st.DataObject
) -> None:
    """A workflow a door reads from the repository is written as 0.2.0 that reads back to the same values."""
    pair = read_back(rel_path)
    if pair is None:
        return
    original, reloaded = pair
    inputs = {port.name: data.draw(st_val(port.typ)) for port in original.inputs}
    tools = _DrawnTools(data)
    original_result = dynamics.evaluate_workflow(original, inputs, tools)
    assert dynamics.evaluate_workflow(reloaded, inputs, tools) == original_result


_RES_T = types.RecordT({"res": types.STRING})
_BRANCH_TASKS = tuple(
    abt.ExecTask(name, (abt.PortDecl("n", types.INT),), (abt.OutputDecl("res", types.STRING),),
                 abt.Command(abt.LitWord(name)))
    for name in ("quick", "deep")
)


def _branch_body(draw: st.DrawFn, kind: str, opt_t: types.SumT | None) -> abt.Expr:
    """What one branch gives: a tool run on the step's `n`, a value, or nothing; `opt_t` when any branch is null."""
    if kind == "null" and opt_t is not None:
        return abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), opt_t)
    if kind == "run":
        body: abt.Expr = abt.CallExpr(draw(st.sampled_from(_BRANCH_TASKS)), (("n", abt.Var("n")),))
    else:
        body = abt.Lit(abt.RecordVal((("res", abt.StringVal(draw(st.sampled_from(("a", "b"))))),)), _RES_T)
    return body if opt_t is None else abt.InjExpr("Some", body, opt_t)


@st.composite
def _st_branch_step(draw: st.DrawFn) -> tuple[abt.Workflow, dict[str, abt.Val]]:
    """One `match` or `choose` step running a tool in at least one branch; the others run, give a value or nothing."""
    sum_t = draw(st.sampled_from((types.enum_t("A", "B", "C"), types.opt_t(types.INT))))
    is_match = draw(st.booleans())
    count = len(sum_t.items) if is_match else 3
    kinds = draw(st.lists(st.sampled_from(("run", "value", "null")), min_size=count, max_size=count))
    if "run" not in kinds:
        kinds[0] = "run"
    opt_t = types.opt_t(_RES_T) if "null" in kinds else None
    bodies = [_branch_body(draw, kind, opt_t) for kind in kinds]
    if is_match:
        expr: abt.Expr = abt.CaseExpr(
            abt.Var("s"), tuple(abt.CaseArm(label, "_", body) for (label, _), body in zip(sum_t.items, bodies))
        )
    else:
        branches = tuple(abt.ChooseBranch(draw(st_bool_pred({"n": types.INT})), body) for body in bodies[:-1])
        expr = abt.ChooseExpr(branches, bodies[-1])
    wf = abt.Workflow(
        "branches",
        (abt.PortDecl("n", types.INT), abt.PortDecl("s", sum_t)),
        (abt.Binding("v", expr, abt.StepMeta("pick")),),
        (("result", abt.Var("v")),),
    )
    return wf, {"n": abt.IntVal(draw(st.integers(-3, 3))), "s": draw(st_val(sum_t))}


@pytest.mark.fast
@FAST
@given(gen=_st_branch_step())
def test_every_branch_form_a_case_can_name_is_written_and_reads_back_the_same(
    gen: tuple[abt.Workflow, dict[str, abt.Val]],
) -> None:
    """A `match` or `choose` whose branches run tools on shared arguments, give values or give nothing is written."""
    wf, inputs = gen
    doc, diags = lift.to_wic_doc(wf)
    assert doc is not None, diags
    reloaded = Workflow.load(text=wic.write_wic(doc)).to_kernel()
    original_result = dynamics.evaluate_workflow(wf, inputs, ArgsExec())
    assert dynamics.evaluate_workflow(reloaded, inputs, ArgsExec()) == original_result


@st.composite
def _st_type_and_val(draw: st.DrawFn) -> tuple[types.Type, abt.Val]:
    t = draw(st_type(max_depth=1))
    return t, draw(st_val(t))


@pytest.mark.fast
@FAST
@given(tv=_st_type_and_val(), go=st.booleans(), should_fail=st.booleans())
def test_when_plus_tolerate_single_opt_property(tv: tuple[types.Type, abt.Val], go: bool, should_fail: bool) -> None:
    """`when:` + `on_failure: tolerate` always yields single Opt(tau) and evaluates to Null iff skipped or failed."""
    out_t, out_v = tv
    t_task = abt.ExecTask("t", (abt.PortDecl("x", types.INT),),
                          (abt.OutputDecl("y", out_t),), abt.Command(abt.LitWord("t")))
    text = (
        "workflow: w\ninputs: { x: Int, go: Bool }\nsteps:\n  s:\n    run: t\n"
        "    when: go\n    on_failure: tolerate\n    in: { x: !* x }\n    out: { y: !& out_y }\noutputs: { res: !* out_y }\n"
    )
    wf = _expect_wf(text, syntax.DictResolver({"t": t_task}))
    assert statics.check_workflow(wf).output_types["res"] == types.opt_t(out_t)
    res = dynamics.evaluate_workflow(wf, {"x": abt.IntVal(1), "go": abt.BoolVal(go)},
                                     _ConstExec(fail_all=should_fail, fixed_out=out_v))
    expected = abt.InjVal("Null", abt.UNIT_VAL) if (not go or should_fail) else abt.InjVal("Some", out_v)
    assert res == dynamics.Ok(abt.RecordVal((("res", expected),)))


@pytest.mark.fast
def test_union_ports_at_step_call_sites_and_sci_utf8() -> None:
    """Union tool ports accept arm handles/literals in both Python API and `.wic`; UTF-8 and sci floats round-trip."""
    t_in = Inputs(
        src=T.File | T.Dir,
        val=T.Int | T.String,
        unit=T.String(default="μm"),
    )
    tool = Tool(
        "inspect_union",
        inputs=t_in,
        outputs=Outputs(out=read(stdout)),
        command=["echo", t_in.unit],
    )
    wf_in = Inputs(f=T.File, x=T.Float, tag=T.String(default="café"))
    step = Step("call", tool).bind(src=wf_in.f, val=5).when((wf_in.x > 1e-5) & (wf_in.tag == "café"))
    py_wf = Workflow("u_wf", inputs=wf_in, steps=[step], outputs=Outputs(res=step.out))
    wic_s = py_wf.write()
    assert '"café"' in wic_s and '"μm"' in tool.write()
    resolver = syntax.DictResolver({tool.name: tool.to_kernel()})
    assert abt.alpha_equiv(py_wf.to_kernel(), _expect_wf(wic_s, resolver))

    raw_wic = (
        "workflow: u_raw\ninputs: { f: File, x: Float }\nsteps:\n  call:\n    run: inspect_union\n"
        '    when: "x > 1e-5"\n    in: { src: !* f, val: 5 }\n    out: { out: !& res }\noutputs: { res: !* res }\n'
    )
    wf_raw = _expect_wf(raw_wic, resolver)
    run_args: dict[str, abt.Val] = {"f": abt.FileVal("/a.txt", "a.txt"), "x": abt.FloatVal(2e-5)}
    res = dynamics.evaluate_workflow(wf_raw, run_args, _ConstExec())
    assert res == dynamics.Ok(abt.RecordVal((("res", abt.InjVal("Some", abt.StringVal("inspect_union_ok"))),)))


@pytest.mark.fast
def test_lockstep_map_roundtrip_and_eval() -> None:
    """Lockstep map zips parallel lists in Python/.wic, works in `when:`, and fails on length mismatch."""
    t_in = Inputs(n=T.Int, s=T.String)
    pair = Tool(
        "pair_t",
        inputs=t_in,
        outputs=Outputs(out=read(stdout)),
        command=["echo", t_in.n, t_in.s],
    )
    wf_in = Inputs(ns=T.List(T.Int), ss=T.List(T.String))
    step = Step("p", pair).each(n=wf_in.ns, s=wf_in.ss).when(lambda count, word: count > 0)
    wf_py = Workflow("lockstep_wf", inputs=wf_in, steps=[step], outputs=Outputs(res=step.out))
    res = syntax.DictResolver({"pair_t": pair.to_kernel()})
    wf_wic = _expect_wf(wf_py.write(), res)
    assert abt.alpha_equiv(wf_py.to_kernel(), wf_wic)

    class _PairExec:
        def execute(
            self, step_id: str, task: abt.Task, args: Mapping[str, abt.Val]
        ) -> dynamics.Ok | dynamics.Fail:
            del step_id, task
            assert isinstance(args["n"], abt.IntVal) and isinstance(args["s"], abt.StringVal)
            return dynamics.Ok(abt.RecordVal((("out", abt.StringVal(f"{args['n'].value}:{args['s'].value}")),)))

    ok = dynamics.evaluate_workflow(
        wf_wic,
        {
            "ns": abt.ListVal((abt.IntVal(0), abt.IntVal(2))),
            "ss": abt.ListVal((abt.StringVal("a"), abt.StringVal("b"))),
        },
        _PairExec(),
    )
    expected_res = abt.ListVal((abt.InjVal("Null", abt.UNIT_VAL), abt.InjVal("Some", abt.StringVal("2:b"))))
    assert ok == dynamics.Ok(abt.RecordVal((("res", expected_res),)))
    mismatch = dynamics.evaluate_workflow(
        wf_wic,
        {"ns": abt.ListVal((abt.IntVal(1),)), "ss": abt.ListVal((abt.StringVal("a"), abt.StringVal("b")))},
        _PairExec(),
    )
    assert isinstance(mismatch, dynamics.Fail) and isinstance(mismatch.error, dynamics.EvalError)

    bad_wic = (
        "workflow: bad\ninputs:\n  a: List(Opt(Int))\n  b: List(String)\n"
        "steps:\n  s:\n    run: pair_t\n    each: { n: !* a, s: !* b, drop_nulls: true }\noutputs: {}\n"
    )
    _, bad_d = wic.parse_wic(bad_wic)
    assert any(d.code is diagnostics.Code.E102 for d in bad_d)

    # Nested Opt(List(File)) command clauses round-trip; Dir.nameroot fails cleanly
    nb_in = Inputs(extras=T.Opt(T.List(T.File)), out_dir=T.Dir)
    nb_tool = Tool(
        "nested_bams",
        inputs=nb_in,
        outputs=Outputs(ok=read(stdout)),
        command=[
            "samtools",
            nb_in.out_dir.basename,
            nb_in.extras.opt(lambda xs: ["--bams", xs.repeat(lambda x: [x.nameroot, x.nameext])]),
        ],
    )
    assert wic.from_wic(nb_tool.write()) == (nb_tool.to_kernel(), ())
    _, dir_nr_d = wic.from_wic("tool: t\ninputs: {d: Dir}\noutputs: {}\ncommand: echo {d.nameroot}\n")
    assert any(d.code is diagnostics.Code.E203 for d in dir_nr_d)

    # Raw script body (no brace interpolation), interp forms, functional outputs, and flat choose arms
    raw_body = "find . -exec echo {} \\; && echo $(date) ${HOME:-/tmp}\n"
    for spec, exp_interp in (
        (f"script: |\n  {raw_body}", ("bash", "-euo", "pipefail")),
        (f"script:\n  interp: bash\n  body: |\n    {raw_body}", ("bash", "-euo", "pipefail")),
        (f"script:\n  interp: python3\n  body: |\n    {raw_body}", ("python3",)),
        (f"script:\n  interp: [bash]\n  body: |\n    {raw_body}", ("bash",)),
    ):
        stask, sdiags = wic.from_wic(
            f"tool: sc\ninputs: {{f: File}}\nenv: {{F: '{{f}}'}}\n"
            f'outputs:\n  a: File = glob("*.txt")\n  b: File = path("x")\n  c: File = stdout\n'
            f'  d: File = stderr\n  e: String = read(stdout)\n  g: String = read(stderr)\n  h: String = read("m.txt")\n'
            f"{spec}"
        )
        assert not sdiags and isinstance(stask, abt.ScriptTask)
        assert stask.interp == exp_interp and stask.body == raw_body
        assert stask.env == (("F", (abt.PortRef("f"),)),)

    flat_choose_wic = (
        "workflow: ch\ninputs: { x: Int }\nsteps:\n  pick:\n    choose:\n"
        "      - when: x > 0\n        run: pair_t\n"
        "      - else:\n          run: pair_t\n"
        "    in: { n: !* x, s: pos }\n"
        "    out: { out: !& res }\noutputs: { res: !* res }\n"
    )
    ch_wf = _expect_wf(flat_choose_wic, res)
    assert isinstance(ch_wf.bindings[0].expr, abt.ChooseExpr) and len(ch_wf.bindings[0].expr.branches) == 1


@pytest.mark.fast
def test_lift_roundtrip_whole_and_field_sum_inj_and_pistag() -> None:
    """`lift.to_wic_doc` preserves mixed whole+field outputs, `InjExpr` Sum tags, and non-Enum `PIsTag`."""
    shape_t = types.SumT({"circle": types.FLOAT, "rect": types.INT})
    t_pair = abt.ExecTask(
        "mk", (), (abt.OutputDecl("a", types.STRING, abt.ReadCapture(abt.StdoutCapture())),
                   abt.OutputDecl("b", types.STRING, abt.ReadCapture(abt.StderrCapture()))),
        abt.Command(abt.LitWord("echo")),
    )
    t_use = abt.ExecTask(
        "use", (abt.PortDecl("sh", shape_t), abt.PortDecl("s", types.STRING)),
        (abt.OutputDecl("out", types.STRING, abt.ReadCapture(abt.StdoutCapture())),),
        abt.Command(abt.LitWord("echo")),
    )
    wf = abt.Workflow(
        "b3_wf",
        (abt.PortDecl("rad", types.FLOAT), abt.PortDecl("sh", shape_t)),
        (
            abt.Binding("_step_mk", abt.CallExpr(t_pair, ()), abt.StepMeta("mk")),
            abt.Binding("whole", abt.Var("_step_mk"), abt.StepMeta("whole")),
            abt.Binding("part_a", abt.FieldExpr(abt.Var("_step_mk"), "a"), abt.StepMeta("part_a")),
            abt.Binding(
                "_step_u",
                abt.GuardExpr(
                    abt.PIsTag(abt.PVar("sh"), "circle"),
                    abt.CallExpr(t_use, (("sh", abt.InjExpr("circle", abt.Var("rad"), shape_t)), ("s", abt.Var("part_a")))),
                ),
                abt.StepMeta("u"),
            ),
        ),
        (("rec", abt.Var("whole")), ("a", abt.Var("part_a")), ("u", abt.Var("_step_u"))),
    )
    doc, diags = lift.to_wic_doc(wf)
    assert doc is not None and diags == (), diags
    reloaded = Workflow.load(text=wic.write_wic(doc)).to_kernel()
    ex = _ConstExec()
    ins: dict[str, abt.Val] = {"rad": abt.FloatVal(2.5), "sh": abt.InjVal("circle", abt.FloatVal(1.0))}
    assert dynamics.evaluate_workflow(reloaded, ins, ex) == dynamics.evaluate_workflow(wf, ins, ex)
    # Dotted `match` arm reading both the narrowed binder and the un-narrowed dotted path is refused (E301).
    cfg_t = types.RecordT({"ref": types.opt_t(types.INT)})
    opt_unit = types.opt_t(types.RecordT(()))
    t_both = abt.ExecTask(
        "both", (abt.PortDecl("n", types.INT), abt.PortDecl("w", types.opt_t(types.INT))),
        (), abt.Command(abt.LitWord("echo")),
    )
    clash_call = abt.CallExpr(t_both, (("n", abt.Var("_v")), ("w", abt.FieldExpr(abt.Var("cfg"), "ref"))))
    clash_wf = abt.Workflow(
        "clash", (abt.PortDecl("cfg", cfg_t),),
        (abt.Binding("_m", abt.CaseExpr(abt.FieldExpr(abt.Var("cfg"), "ref"), (
            abt.CaseArm("Some", "_v", abt.InjExpr("Some", clash_call, opt_unit)),
            abt.CaseArm("Null", "_", abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), opt_unit)),
        )), abt.StepMeta("m")),), (),
    )
    _, clash_diags = lift.to_wic_doc(clash_wf)
    assert any(d.code is diagnostics.Code.E301 for d in clash_diags)
