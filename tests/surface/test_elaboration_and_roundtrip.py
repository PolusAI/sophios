"""Interlocking property tests for §3.2 coercion elaboration, 0.2.0 .wic <-> Python round-trip, and E1xx/E2xx."""
from __future__ import annotations

from collections.abc import Callable, Mapping
import inspect
import keyword
from hypothesis import assume, given, strategies as st
import pytest

from core.budgets import budget
from kernel.gen import GeneratedWorkflow, st_type, st_typed_workflow, st_val
from sophios import diagnostics
from sophios.api.python import Step, Tool, Workflow
from sophios.api.python import types as T
from sophios.kernel import abt, dynamics, statics, types
from sophios.surface import lift, syntax, wic

FAST = budget(150)
_IDENT = st.from_regex(r"[a-z][a-z0-9_]{2,10}", fullmatch=True).filter(
    lambda s: s not in syntax.RESERVED_IDENTS and not keyword.iskeyword(s)
)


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


def _named_fn(param: str, fn: Callable[[Any], Step]) -> Callable[[Any], Step]:
    def wrapper(arg: Any) -> Step:
        return fn(arg)
    sig = inspect.Signature([inspect.Parameter(param, inspect.Parameter.POSITIONAL_OR_KEYWORD)])
    setattr(wrapper, "__signature__", sig)
    return wrapper


@st.composite
def _st_valid_coercion(draw: st.DrawFn) -> tuple[dict[str, types.Type], abt.Expr, types.Type, types.Type]:
    """Generate valid §3.2 coercion pairs (Opt, Enum widening, Record width, File widen, Box, Union)."""
    t = draw(st_type(0))
    t2 = draw(st_type(0))
    wide_r = types.RecordT({"a": t, "b": t2})
    spec_f = types.FileT("image/tiff/ome", enc="gzip", companions=frozenset({".idx"}))
    narrow_e = types.enum_t("A", "B")
    cases: tuple[tuple[dict[str, types.Type], abt.Expr, types.Type, types.Type], ...] = (
        ({"x": t}, abt.Var("x"), t, types.opt_t(t)),
        ({"e": narrow_e}, abt.Var("e"), narrow_e, types.enum_t("A", "B", "C")),
        ({"r": wide_r}, abt.Var("r"), wide_r, types.RecordT({"a": t})),
        ({"f": spec_f}, abt.Var("f"), spec_f, types.FileT("image/tiff")),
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


from typing import Any  # noqa: E402


class _Mode(T.Enum):
    Fast = T.symbol()
    Accurate = T.symbol()


def _build_roundtrip_tools() -> tuple[Tool, Tool, Tool, Tool]:
    t_in = T.Inputs(
        filename=T.String(), quiet=T.Bool(default=False), tag=T.Opt(T.String())
    )
    touch = Tool(
        "touch",
        inputs=t_in,
        outputs=T.Outputs(file=T.Output(T.File("text/plain"), glob="réport/*.txt")),
        command=[
            "touch",
            "-t", T.Runtime.cores,
            t_in.quiet.flag("--msg", "hello world"),
            t_in.tag.opt(lambda tg: ["--tag", tg]),
            "", "{x}", t_in.filename,
        ],
        container="alpine:3.20",
        needs=T.Needs(
            cores=2, memory="2 GiB", disk="10 GiB", time="10 m", gpus=1,
            gpu_runtime="12.6", gpu_capability="8.0",
        ),
        env={"LC_ALL": "C"},
        labels=[T.Labels.cpu, T.Label("io_light")],
        stdin=t_in.filename,
        stdout="out.txt",
        stderr="err.txt",
        stage=[T.StageText("{filename}", "cfg.txt")],
    )
    cat_in = T.Inputs(file=T.File("text/plain"))
    cat = Tool(
        "cat",
        inputs=cat_in,
        outputs=T.Outputs(stdout=T.Output(T.String(), stdout=True, text=True)),
        env={"FILE": cat_in.file},
        script='cat "$FILE"\n',
    )
    a_in = T.Inputs(items=T.List(T.String()))
    quick = Tool(
        "quick_align",
        inputs=a_in,
        outputs=T.Outputs(bam=T.Output(T.File(), glob="*.bam")),
        entrypoint=[a_in.items.repeat(lambda item: ["-i", item])],
        container="biocontainers/align:1.0",
    )
    deep = Tool(
        "deep_align",
        inputs=a_in,
        outputs=T.Outputs(bam=T.Output(T.File(), glob="*.bam")),
        command=["da", a_in.items.repeat(lambda item: [item])],
    )
    return touch, cat, quick, deep


def _build_roundtrip_wf(
    tools: tuple[Tool, Tool, Tool, Tool], b_map: str, b_match: str
) -> Workflow:
    touch, cat, quick, deep = tools
    wf_in = T.Inputs(
        names=T.List(T.String()), grid=T.List(T.List(T.String())),
        mode=_Mode, opt_name=T.Opt(T.String()),
        meta=T.Record(tag=T.String()), flag=T.Bool(), threshold=T.Int(),
    )
    make = Step.map(
        wf_in.names,
        _named_fn(
            b_map,
            lambda item: Step(touch(filename=item), name="make", tolerate=True, labels=[T.Label("step_lbl")]),
        ),
    )
    nested = Step.map(
        wf_in.grid, lambda row: Step.map(row, lambda cell: Step(touch(filename=cell), name="nested"))
    )
    show = Step.map(make.outputs.file, lambda f: Step(cat(file=f), name="show"), drop_nulls=True)
    opt_pick = Step.match(
        wf_in.opt_name,
        name="opt_pick",
        Some=_named_fn(b_match, lambda v: touch(filename=v)),
        Null=lambda _: touch(filename=wf_in.meta.tag),
    )
    align = Step.match(
        wf_in.mode,
        name="align",
        Fast=lambda _: quick(items=show.outputs.stdout),
        Accurate=lambda _: deep(items=show.outputs.stdout),
    )
    guarded = Step(touch(filename=wf_in.meta.tag), name="guarded", when=wf_in.flag)
    pick = Step.choose(
        (wf_in.flag & (wf_in.threshold > 2), quick(items=show.outputs.stdout)),
        (~wf_in.flag, quick(items=show.outputs.stdout)),
        default=deep(items=show.outputs.stdout),
        name="pick",
        after=[align],
    )
    return Workflow(
        "greet",
        inputs=wf_in,
        steps=[make, nested, show, opt_pick, align, guarded, pick],
        outputs=T.Outputs(
            out=pick.outputs.bam, shown=show.outputs.stdout,
            grid_out=nested.outputs.file, opt_out=opt_pick.outputs.file,
        ),
    )


@pytest.mark.fast
@FAST
@given(
    names=st.lists(st.sampled_from(("ok1", "ok2", "boom")), min_size=1, max_size=4),
    use_fast=st.booleans(),
    threshold=st.integers(0, 5),
    b_map=_IDENT,
    b_match=_IDENT,
)
def test_python_wic_equivalence(
    names: list[str], use_fast: bool, threshold: int, b_map: str, b_match: str
) -> None:
    """Python API <-> write_wic() preserves metadata, authored binders, alpha-equivalence, and drop_nulls semantics."""
    reserved = {
        "names", "grid", "mode", "opt_name", "meta", "flag", "threshold", "make", "nested",
        "row", "cell", "show", "opt_pick", "align", "guarded", "pick", "out", "shown",
        "grid_out", "opt_out", "fast", "accurate", "some", "null",
    }
    assume(b_map != b_match and b_map not in reserved and b_match not in reserved)
    tools = _build_roundtrip_tools()
    touch_k = tools[0].to_kernel()
    assert (
        all(wic.from_wic(t.write_wic()) == (t.to_kernel(), ()) for t in tools)
        and isinstance(touch_k, abt.ExecTask)
        and touch_k.needs.disk_bytes == 10 * 2**30
        and touch_k.needs.gpus == 1
        and touch_k.needs.gpu_runtime == "12.6"
        and touch_k.needs.gpu_capability == "8.0"
        and touch_k.stdin == abt.PortRef("filename")
        and touch_k.stdout == ("out.txt",)
        and touch_k.stderr == ("err.txt",)
        and len(touch_k.stage) == 1
    )

    py_wf = _build_roundtrip_wf(tools, b_map, b_match)
    wic_s = py_wf.write_wic()
    wic_wf = _expect_wf(wic_s, syntax.DictResolver({}))
    assert (
        f"as: !& {b_map}" in wic_s and f"as: !& {b_match}" in wic_s
        and abt.alpha_equiv(py_wf.to_kernel(), wic_wf)
        and "step_lbl" in py_wf.to_kernel().bindings[0].meta.labels
    )

    row_val = abt.ListVal(tuple(abt.StringVal(n) for n in names))
    ok_row = abt.ListVal((abt.StringVal("ok1"), abt.StringVal("ok2")))
    run_in: dict[str, abt.Val] = {
        "names": row_val, "grid": abt.ListVal((ok_row,)),
        "mode": abt.InjVal("Fast" if use_fast else "Accurate", abt.UNIT_VAL),
        "opt_name": abt.InjVal("Some", abt.StringVal("ok1")) if use_fast else abt.InjVal("Null", abt.UNIT_VAL),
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
    inp = T.Inputs(flag=T.Bool(), x=T.String(), xs=T.List(T.String()))
    touch = _build_roundtrip_tools()[0]
    with pytest.raises(diagnostics.SophiosError) as exc_expr:
        bool(inp.flag)
    with pytest.raises(diagnostics.SophiosError) as exc_pred:
        bool(inp.flag == True)  # noqa: E712
    with pytest.raises(diagnostics.SophiosError) as exc_when:
        Step(touch(filename=inp.x), when=inp.x)
    assert {exc_expr.value.diagnostic.code, exc_pred.value.diagnostic.code, exc_when.value.diagnostic.code} == {
        diagnostics.Code.E206
    }

    with pytest.raises(diagnostics.SophiosError) as exc_res:
        Step.map(inp.xs, lambda null: touch(filename=null))
    with pytest.raises(diagnostics.SophiosError) as exc_dup:
        s1 = touch(filename=inp.x)
        s2 = touch(filename=inp.x)
        Workflow("dup", inputs=inp, steps=[s1, s2], outputs=T.Outputs(out=s2.outputs.file))
    alt = Tool("touch", inputs=T.Inputs(x=T.String()), outputs=T.Outputs(), command=["echo", "alt"])
    with pytest.raises(diagnostics.SophiosError) as exc_tool:
        s1 = Step(touch(filename=inp.x), name="a")
        s2 = Step(alt(x=inp.x), name="b")
        Workflow("dup_t", inputs=inp, steps=[s1, s2], outputs=T.Outputs(out=s1.outputs.file))
    assert exc_res.value.diagnostic.code is diagnostics.Code.E102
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
        ("workflow: w\ninputs: { xs: List(Int) }\nsteps:\n  s: { run: t, map: { over: !* xs, as: !& true }, in: { n: !* true } }\n", diagnostics.Code.E102),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { run: t, on_failure: { tolerate: [0] }, in: { n: !* x } }\n", diagnostics.Code.E102),
        ("workflow: w\nsteps:\n  s: { run: missing_tool }\n", diagnostics.Code.E104),
        ("tool: bad_hole\ninputs: { x: Int }\ncommand: echo {typo}\n", diagnostics.Code.E201),
        ("workflow: w\nsteps:\n  s: { run: t, in: { n: !* future } }\n", diagnostics.Code.E201),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { run: t, in: { n: !* x }, out: { y: !& x } }\n",
         diagnostics.Code.E202),
        ("workflow: w\ninputs: { x: Opt(Int) }\nsteps:\n  s: { match: { on: !* x, cases: { Some: { as: !& x, then: 1 }, Null: 0 } } }\n",
         diagnostics.Code.E202),
        ("workflow: w\noutputs:\n  s: !ii { a: b }\n", diagnostics.Code.E102),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { run: t, in: { n: !ii \"[1,\" } }\n", diagnostics.Code.E203),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { run: t, in: { n: !ii \"a: b\" } }\n", diagnostics.Code.E203),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { run: t, in: { n: !* x, bogus: 1 } }\n",
         diagnostics.Code.E203),
        ("tool: bad_out\noutputs: { s: String = stdout }\ncommand: echo hi\n", diagnostics.Code.E203),
        ("tool: old_out\noutputs: { f: File from \"*.txt\" }\ncommand: echo hi\n", diagnostics.Code.E102),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { choose: [{ when: 'x > 0', run: t, in: { n: !* x } }] }\n", diagnostics.Code.E102),
        ("workflow: w\ninputs: { xs: List(Int) }\nsteps:\n  s: { run: t, map: { over: !* xs, drop_nulls: true, as: !& x }, in: { n: !* x } }\n", diagnostics.Code.E203),
        ("workflow: w\nsteps:\n  s: { run: t }\n", diagnostics.Code.E204),
        ("workflow: w\ninputs:\n  m: Enum(A, B)\nsteps:\n  s: { match: { on: !* m, cases: { A: 1 } } }\n", diagnostics.Code.E205),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n  s: { run: t, when: 'x', in: { n: !* x } }\n",
         diagnostics.Code.E206),
        ("workflow: w\ninputs: { x: Int }\nsteps:\n"
         "  s: { choose: [{ when: 'x > 0', title: Big, run: t, in: { n: !* x } }, { else: 0 }] }\n",
         diagnostics.Code.E102),
        ("workflow: w\ninputs: { m: Opt(Int) }\nsteps:\n"
         "  s: { match: { on: !* m, cases: { Some: { as: !& v, labels: [gpu], run: t, in: { n: !* v } }, Null: 0 } } }\n",
         diagnostics.Code.E102),
        ("workflow: w\nsteps:\n  s: { run: { tool: inner, command: 'echo {typo}' } }\n", diagnostics.Code.E201),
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
    reloaded = Workflow.from_wic(wic.write_wic(doc)).to_kernel()
    original_result = dynamics.evaluate_workflow(gen.workflow, gen.inputs, gen.executor)
    assert dynamics.evaluate_workflow(reloaded, gen.inputs, gen.executor) == original_result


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
    t_in = T.Inputs(
        src=T.File() | T.Dir(),
        val=T.Int() | T.String(),
        unit=T.String(default="μm"),
    )
    tool = Tool(
        "inspect_union",
        inputs=t_in,
        outputs=T.Outputs(out=T.Output(T.String(), stdout=True, text=True)),
        command=["echo", t_in.unit],
    )
    wf_in = T.Inputs(f=T.File(), x=T.Float(), tag=T.String(default="café"))
    step = Step(tool(src=wf_in.f, val=5), name="call", when=(wf_in.x > 1e-5) & (wf_in.tag == "café"))
    py_wf = Workflow("u_wf", inputs=wf_in, steps=[step], outputs=T.Outputs(res=step.outputs.out))
    wic_s = py_wf.write_wic()
    assert '"café"' in wic_s and '"μm"' in tool.write_wic()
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
def test_match_binder_rules_and_non_finite_float_guard() -> None:
    """Match rejects shadowing an existing input with E202, allows multiple Null arms, and rejects non-finite floats."""
    t_in = T.Inputs(v=T.String())
    echo = Tool(
        "echo_s",
        inputs=t_in,
        outputs=T.Outputs(out=T.Output(T.String(), stdout=True, text=True)),
        command=["echo", t_in.v],
    )
    wf_in = T.Inputs(m=T.Opt(T.String()), some=T.String(), x=T.Float())
    clash = Step.match(
        wf_in.m,
        name="clash",
        Some=lambda some: echo(v=some),
        Null=lambda _: echo(v=wf_in.some),
    )
    with pytest.raises(diagnostics.SophiosError) as exc_clash:
        Workflow("clash_wf", inputs=wf_in, steps=[clash], outputs=T.Outputs(o=clash.outputs.out))
    assert exc_clash.value.diagnostic.code is diagnostics.Code.E202

    m1 = Step.match(wf_in.m, name="m1", Some=lambda v1: echo(v=v1), Null=lambda _: echo(v=wf_in.some))
    m2 = Step.match(wf_in.m, name="m2", Some=lambda v2: echo(v=v2), Null=lambda _: echo(v=wf_in.some))
    ok_wf = Workflow("two_nulls", inputs=wf_in, steps=[m1, m2], outputs=T.Outputs(a=m1.outputs.out, b=m2.outputs.out))
    ok_res = syntax.DictResolver({"echo_s": echo.to_kernel()})
    assert abt.alpha_equiv(ok_wf.to_kernel(), _expect_wf(ok_wf.write_wic(), ok_res))

    with pytest.raises(diagnostics.SophiosError) as exc_inf:
        _ = wf_in.x > float("inf")
    assert exc_inf.value.diagnostic.code is diagnostics.Code.E206


@pytest.mark.fast
def test_lockstep_map_roundtrip_and_eval() -> None:
    """Lockstep map zips parallel lists in Python/.wic, works in `when:`, and fails on length mismatch."""
    t_in = T.Inputs(n=T.Int(), s=T.String())
    pair = Tool(
        "pair_t",
        inputs=t_in,
        outputs=T.Outputs(out=T.Output(T.String(), stdout=True, text=True)),
        command=["echo", t_in.n, t_in.s],
    )
    wf_in = T.Inputs(ns=T.List(T.Int()), ss=T.List(T.String()))
    step = Step.map(
        [wf_in.ns, wf_in.ss],
        lambda n, s: Step(pair(n=n, s=s), name="p", when=n > 0),
    )
    wf_py = Workflow("lockstep_wf", inputs=wf_in, steps=[step], outputs=T.Outputs(res=step.outputs.out))
    res = syntax.DictResolver({"pair_t": pair.to_kernel()})
    wf_wic = _expect_wf(wf_py.write_wic(), res)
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
        "workflow: bad\ninputs:\n  a: List(Int)\n  b: List(String)\n"
        "steps:\n  s:\n    run: pair_t\n    map: { over: [!* a, !* b], as: [!& x] }\noutputs: {}\n"
    )
    _, bad_d = wic.parse_wic(bad_wic)
    assert any(d.code is diagnostics.Code.E102 for d in bad_d)

    # Nested Opt(List(File)) command binders round-trip; shadowing and Dir.nameroot fail cleanly
    nb_in = T.Inputs(extras=T.Opt(T.List(T.File())), out_dir=T.Dir())
    nb_tool = Tool(
        "nested_bams",
        inputs=nb_in,
        outputs=T.Outputs(ok=T.Output(T.String(), stdout=True, text=True)),
        command=[
            "samtools",
            nb_in.out_dir.basename,
            nb_in.extras.opt(lambda xs: ["--bams", xs.repeat(lambda x: [x.nameroot, x.nameext])]),
        ],
    )
    assert "extras as xs: --bams {xs as x:" in nb_tool.write_wic()
    assert wic.from_wic(nb_tool.write_wic()) == (nb_tool.to_kernel(), ())
    _, shadow_d = wic.from_wic("tool: t\ninputs: {xs: Opt(Int)}\noutputs: {}\ncommand: 'echo {xs as xs: {xs}}'\n")
    assert any(d.code is diagnostics.Code.E202 for d in shadow_d)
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
            f'  d: File = stderr\n  e: String = text(stdout)\n  g: String = text(stderr)\n  h: String = text("m.txt")\n'
            f"{spec}"
        )
        assert not sdiags and isinstance(stask, abt.ScriptTask)
        assert stask.interp == exp_interp and stask.body == raw_body
        assert stask.needs.env == (("F", (abt.PortRef("f"),)),)

    flat_choose_wic = (
        "workflow: ch\ninputs: { x: Int }\nsteps:\n  pick:\n    choose:\n"
        "      - when: x > 0\n        run: pair_t\n        in: { n: !* x, s: pos }\n"
        "      - else:\n          run: pair_t\n          in: { n: 0, s: zero }\n"
        "    out: { out: !& res }\noutputs: { res: !* res }\n"
    )
    ch_wf = _expect_wf(flat_choose_wic, res)
    assert isinstance(ch_wf.bindings[0].expr, abt.ChooseExpr) and len(ch_wf.bindings[0].expr.branches) == 1
