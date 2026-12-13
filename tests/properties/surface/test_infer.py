"""Behavioral laws and legacy-parity checks for Stage-2a `0.2.0` edge inference (`surface/infer.py`)."""
from hypothesis import given
from hypothesis import strategies as st
import pytest

from properties.doors.harness import ArgsExec
from sophios import diagnostics, driver
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow, path, text
from sophios.api.python import types as T
from sophios.kernel import abt, dynamics, statics
from sophios.surface import infer, wic

_FMTS = ("edam/format_1476", "edam/format_2033", "edam/format_3878", "edam/format_3987")
_COMPS = (".bai", ".idx", ".tbi")


def _file_tool(
    name: str,
    in_specs: dict[str, T.TypeLike],
    out_specs: dict[str, T.TypeLike],
) -> Tool:
    in_obj = Inputs(**in_specs)
    out_obj = Outputs(**{k: path(f"{k}.dat", typ) for k, typ in out_specs.items()})
    return Tool(name, inputs=in_obj, outputs=out_obj, command=["echo", name])


def _const_producer(name: str, out_vals: dict[str, object]) -> Workflow:
    return Workflow(name, outputs=Outputs(**out_vals))


def _scalar_consumer(name: str, in_specs: dict[str, T.TypeLike]) -> Tool:
    return Tool(name, inputs=Inputs(**in_specs), outputs=Outputs(report=text("report.txt")), command=["echo", name])


@pytest.mark.fast
@given(
    fmts=st.lists(st.sampled_from(_FMTS), min_size=2, max_size=4, unique=True),
)
def test_conservativity_and_explicit_equivalence_laws(fmts: list[str]) -> None:
    """Explicit workflows are untouched by inference; inferred chains equal their explicitized `.wic`."""
    tools = [
        _file_tool(f"t{i}", {"inp": T.File(fmts[i])}, {"out": T.File(fmts[i + 1])})
        for i in range(len(fmts) - 1)
    ]

    wf_in = Inputs(seed=T.File(fmts[0]))
    exp_steps: list[Step] = []
    cur: object = wf_in.seed
    for i, t in enumerate(tools):
        step = Step(f"s{i}", t).bind(inp=cur)
        exp_steps.append(step)
        cur = step.outputs.out
    exp_on = Workflow("explicit_on", inputs=wf_in, steps=exp_steps, outputs=Outputs(res=cur), infer=True)
    exp_off = Workflow("explicit_on", inputs=wf_in, steps=exp_steps, outputs=Outputs(res=cur), infer=False)
    assert exp_on.notes == ()
    assert abt.alpha_equiv(exp_on.to_kernel(), exp_off.to_kernel())

    inf_steps = [Step(f"s{i}", t) for i, t in enumerate(tools)]
    inferred = Workflow("chain", steps=inf_steps, infer=True)
    assert inferred.notes == ()
    assert [p.name for p in inferred.to_kernel().inputs] == ["inp"]
    assert [name for name, _ in inferred.to_kernel().outputs] == ["out"]

    explicit_wic = inferred.write(explicit=True)
    reloaded = Workflow.from_wic(explicit_wic, infer=False)
    assert abt.alpha_equiv(inferred.to_kernel(), reloaded.to_kernel())

    seed_val = abt.FileVal("seed.dat", "seed.dat", fmt=fmts[0])
    r1 = dynamics.evaluate_workflow(inferred.to_kernel(), {"inp": seed_val}, ArgsExec())
    r2 = dynamics.evaluate_workflow(reloaded.to_kernel(), {"inp": seed_val}, ArgsExec())
    assert isinstance(r1, dynamics.Ok) and r1 == r2


@pytest.mark.fast
@given(
    src_comps=st.frozensets(st.sampled_from(_COMPS)),
    dst_comps=st.frozensets(st.sampled_from(_COMPS)),
)
def test_companion_superset_law(src_comps: frozenset[str], dst_comps: frozenset[str]) -> None:
    """`File(fmt, companions=A)` feeds `File(fmt, companions=B)` iff `B <= A`."""
    fmt = "edam/format_1476"
    maker = _file_tool("mk", {}, {"bam": T.File(fmt, companions=sorted(src_comps))})
    user = _file_tool("use", {"bam": T.File(fmt, companions=sorted(dst_comps))}, {"done": T.File(fmt)})
    if dst_comps <= src_comps:
        wf = Workflow("ok", steps=[Step("a", maker), Step("b", user)], inputs=Inputs())
        assert statics.check_workflow(wf.to_kernel()).ok
    else:
        with pytest.raises(diagnostics.SophiosError) as exc:
            Workflow("bad", steps=[Step("a", maker), Step("b", user)], inputs=Inputs())
        assert exc.value.diagnostic.code is diagnostics.Code.E204


@pytest.mark.fast
def test_format_strictness_and_exactness_outranks_widening() -> None:
    """Untyped File never feeds File(fmt); exact types outrank untyped/widened matches regardless of recency."""
    untyped_mk = _file_tool("mk_raw", {}, {"raw": T.File})
    fmt_use = _file_tool("use_pdb", {"pdb": T.File("edam/format_1476")}, {"out": T.File("edam/format_1476")})
    with pytest.raises(diagnostics.SophiosError) as exc:
        Workflow("no_untyped", inputs=Inputs(), steps=[Step("a", untyped_mk), Step("b", fmt_use)])
    assert exc.value.diagnostic.code is diagnostics.Code.E204

    float_mk = _const_producer("mk_f", {"val": 1.5})
    int_mk = _const_producer("mk_i", {"val": 7})
    float_use = _scalar_consumer("use_f", {"val": T.Float})
    wf = Workflow("exact_beats_wide", inputs=Inputs(), steps=[
                  Step("a", float_mk), Step("b", int_mk), Step("c", float_use)])
    res = dynamics.evaluate_workflow(wf.to_kernel(), {}, ArgsExec())
    assert isinstance(res, dynamics.Ok)
    c_binding = next(b for b in wf.to_kernel().bindings if b.meta.step_id == "c")
    assert isinstance(c_binding.expr, abt.CallExpr)
    assert not isinstance(c_binding.expr.args[0][1], abt.WidenExpr)


@pytest.mark.fast
def test_recency_notes_and_strict_mode() -> None:
    """Nearest producer wins; earlier producer emits E208 NOTE, and strict mode turns it into E208 ERROR."""
    fmt = "edam/format_1476"
    mk1 = _file_tool("mk1", {}, {"out": T.File(fmt)})
    mk2 = _file_tool("mk2", {}, {"out": T.File(fmt)})
    use = _file_tool("use", {"inp": T.File(fmt)}, {"done": T.File(fmt)})

    lenient = Workflow("rec", inputs=Inputs(), steps=[Step("a", mk1), Step("b", mk2), Step("c", use)])
    assert [d.code for d in lenient.notes] == [diagnostics.Code.E208]
    assert lenient.notes[0].severity is diagnostics.Severity.NOTE
    assert "b.out" in lenient.notes[0].message

    with pytest.raises(diagnostics.SophiosError) as exc:
        Workflow("rec", inputs=Inputs(), steps=[Step("a", mk1), Step("b", mk2), Step("c", use)], strict_inference=True)
    assert exc.value.diagnostic.code is diagnostics.Code.E208
    assert exc.value.diagnostic.severity is diagnostics.Severity.ERROR


@pytest.mark.fast
def test_naming_conventions_and_untyped_generic_path_guard() -> None:
    """Specific names silence untyped sibling ties; generic path names (`file`, `dir`) keep E208 notes."""
    specific_mk = _file_tool("mk_spec", {}, {"output_coords": T.File, "output_log": T.File})
    specific_use = _file_tool("use_spec", {"input_coords": T.File}, {"done": T.File})
    wf_spec = Workflow("spec", inputs=Inputs(), steps=[Step("a", specific_mk), Step("b", specific_use)])
    assert wf_spec.notes == ()

    generic_mk = _file_tool("mk_gen", {}, {"output_file": T.File, "output_log": T.File})
    generic_use = _file_tool("use_gen", {"input_file": T.File}, {"done": T.File})
    wf_gen = Workflow("gen", inputs=Inputs(), steps=[Step("a", generic_mk), Step("b", generic_use)])
    assert [d.code for d in wf_gen.notes] == [diagnostics.Code.E208]
    assert "a.output_file" in wf_gen.notes[0].message

    with pytest.raises(diagnostics.SophiosError) as exc:
        Workflow("gen", inputs=Inputs(), steps=[Step("a", generic_mk), Step("b", generic_use)], strict_inference=True)
    assert exc.value.diagnostic.code is diagnostics.Code.E208

    rename_mk = _file_tool("mk_edr", {}, {"output_edr_path": T.File, "output_other": T.File})
    rename_use = _file_tool("use_energy", {"input_energy_path": T.File}, {"done": T.File})
    wic_src = """
workflow: rename_wf
steps:
  a: { run: mk_edr }
  b: { run: use_energy }
outputs:
  done: !* b_done
"""
    reg = {"mk_edr": rename_mk.to_kernel(), "use_energy": rename_use.to_kernel()}
    doc, pdiags = wic.parse_wic(wic_src.replace("!* b_done", "!* a_unused").split("outputs:")[0])
    assert doc is not None and not pdiags and isinstance(doc, wic.WorkflowWicDoc)
    policy = infer.InferencePolicy(renaming_conventions=(("energy_", "edr_"),))
    wf_ren, rdiags = wic.elaborate_workflow(doc, wic.syntax.DictResolver(reg), policy=policy)
    assert wf_ren is not None and rdiags == ()


@pytest.mark.fast
def test_bare_scalar_last_resort_and_strict_mode() -> None:
    """Bare scalars wire silently on matching names, emit E208 note on mismatch, and fail under strict."""
    mk = _const_producer("count_words", {"count": 42})
    same = _scalar_consumer("same_name", {"count": T.Int})
    diff = _scalar_consumer("diff_name", {"n": T.Int})

    wf_same = Workflow("same", inputs=Inputs(), steps=[Step("a", mk), Step("b", same)])
    assert wf_same.notes == ()

    wf_diff = Workflow("diff", inputs=Inputs(), steps=[Step("a", mk), Step("b", diff)])
    assert [d.code for d in wf_diff.notes] == [diagnostics.Code.E208]
    assert "bare scalar" in wf_diff.notes[0].message

    with pytest.raises(diagnostics.SophiosError) as exc:
        Workflow("diff", inputs=Inputs(), steps=[Step("a", mk), Step("b", diff)], strict_inference=True)
    assert exc.value.diagnostic.code is diagnostics.Code.E208


@pytest.mark.fast
def test_duplicate_sink_guard_refuses_untyped_and_allows_formatted() -> None:
    """Two inputs of one step cannot share an inferred untyped output, even if one edge is explicit."""
    raw_mk = _file_tool("mk", {}, {"out": T.File})
    raw_pair = _file_tool("pair", {"left": T.File, "right": T.File}, {"done": T.File})

    with pytest.raises(diagnostics.SophiosError) as exc1:
        Workflow("dup_both", inputs=Inputs(), steps=[Step("a", raw_mk), Step("b", raw_pair)])
    assert exc1.value.diagnostic.code is diagnostics.Code.E208

    s1 = Step("a", raw_mk)
    with pytest.raises(diagnostics.SophiosError) as exc2:
        Workflow("dup_mixed", inputs=Inputs(), steps=[s1, Step("b", raw_pair).bind(left=s1.outputs.out)])
    assert exc2.value.diagnostic.code is diagnostics.Code.E208

    fmt = "edam/format_1476"
    fmt_mk = _file_tool("mk_f", {}, {"out": T.File(fmt)})
    fmt_pair = _file_tool("pair_f", {"left": T.File(fmt), "right": T.File(fmt)}, {"done": T.File(fmt)})
    wf_ok = Workflow("dup_fmt_ok", inputs=Inputs(), steps=[Step("a", fmt_mk), Step("b", fmt_pair)])
    assert statics.check_workflow(wf_ok.to_kernel()).ok


@pytest.mark.fast
def test_depth_1_converters_multi_input_ties_and_breaks() -> None:
    """Depth-1 converters support multi-input + optional ports, never chain, note ties, and obey breaks."""
    f_a, f_b, f_m, f_c = _FMTS
    mk_a = _file_tool("mk_a", {}, {"a": T.File(f_a)})
    mk_b = _file_tool("mk_b", {}, {"b": T.File(f_b)})
    use_c = _file_tool("use_c", {"c": T.File(f_c)}, {"done": T.File(f_c)})

    conv_multi = _file_tool("conv_ab_c", {"a": T.File(f_a), "b": T.File(f_b),
                            "opt": T.Opt(T.String)}, {"c": T.File(f_c)})
    wf = Workflow(
        "with_conv",
        inputs=Inputs(),
        steps=[Step("s1", mk_a), Step("s2", mk_b), Step("s3", use_c)],
        converters=[conv_multi],
    )
    assert wf.notes == ()
    assert any(getattr(b.meta.origin, "synthesized", False) for b in wf.to_kernel().bindings)
    explicit_wf = Workflow.from_wic(wf.write(explicit=True), infer=False)
    assert abt.alpha_equiv(wf.to_kernel(), explicit_wf.to_kernel())

    # Depth-1 cap: two-hop A -> M -> C must NOT chain.
    conv_1 = _file_tool("c1", {"a": T.File(f_a)}, {"m": T.File(f_m)})
    conv_2 = _file_tool("c2", {"m": T.File(f_m)}, {"c": T.File(f_c)})
    with pytest.raises(diagnostics.SophiosError) as exc_depth:
        Workflow("no_chain", inputs=Inputs(), steps=[Step("s1", mk_a), Step("s2", use_c)], converters=[conv_1, conv_2])
    assert exc_depth.value.diagnostic.code is diagnostics.Code.E204

    # Two qualifying converters -> E208 note, and strict error.
    conv_alt = _file_tool("conv_ab_c_2", {"a": T.File(f_a), "b": T.File(f_b)}, {"c": T.File(f_c)})
    wf_tie = Workflow(
        "conv_tie",
        inputs=Inputs(),
        steps=[Step("s1", mk_a), Step("s2", mk_b), Step("s3", use_c)],
        converters=[conv_multi, conv_alt],
    )
    assert [d.code for d in wf_tie.notes] == [diagnostics.Code.E208]
    with pytest.raises(diagnostics.SophiosError) as exc_strict:
        Workflow(
            "conv_tie",
            inputs=Inputs(),
            steps=[Step("s1", mk_a), Step("s2", mk_b), Step("s3", use_c)],
            converters=[conv_multi, conv_alt],
            strict_inference=True,
        )
    assert exc_strict.value.diagnostic.code is diagnostics.Code.E208

    # Configured format break blocks upstream search.
    break_mk = _file_tool("breaker", {}, {"wall": T.File(f_m)})
    doc, _ = wic.parse_wic("workflow: brk\nsteps:\n  s1: { run: mk_a }\n  s2: { run: breaker }\n  s3: { run: use_c }\n")
    assert isinstance(doc, wic.WorkflowWicDoc)
    reg = {"mk_a": mk_a.to_kernel(), "breaker": break_mk.to_kernel(), "use_c": use_c.to_kernel()}
    brk_policy = infer.InferencePolicy(
        insert_steps_automatically=True,
        format_rules=((f_m, "break"),),
        converters=(_file_tool("c_ac", {"a": T.File(f_a)}, {"c": T.File(f_c)}).to_kernel(),),
    )
    wf_brk, brk_diags = wic.elaborate_workflow(doc, wic.syntax.DictResolver(reg), policy=brk_policy)
    assert wf_brk is None and any(d.code is diagnostics.Code.E204 for d in brk_diags)


@pytest.mark.fast
def test_each_when_and_draw_inferred_edges() -> None:
    """`each:` binds loop items & lifts outputs to List; `when:` guards Opt; `draw` styles inferred edges."""
    fmt = "edam/format_1476"
    t_one = _file_tool("one", {"inp": T.File(fmt)}, {"out": T.File(fmt)})
    t_gather = _file_tool("gather", {"items": T.List(T.File(fmt))}, {"summary": T.File(fmt)})

    wf_in = Inputs(ligands=T.List(T.File(fmt)), flag=T.Bool)
    s_map = Step("mapped", t_one).each(lig=wf_in.ligands)
    wf_map = Workflow("map_infer", inputs=wf_in, steps=[s_map, Step("collect", t_gather)])
    assert [d.code for d in wf_map.notes] == [diagnostics.Code.E208]
    assert "mapped.out" in wf_map.notes[0].message
    dot_inf = driver.draw_workflow(wf_map.to_kernel()).source
    assert "mapped -> collect [color=black]" in dot_inf
    wf_exp = Workflow("map_exp", inputs=wf_in, steps=[s_map, Step("collect", t_gather).bind(items=s_map.outputs.out)])
    dot_exp = driver.draw_workflow(wf_exp.to_kernel()).source
    assert "mapped -> collect [color=blue]" in dot_exp

    t_mk = _file_tool("mk_opt", {}, {"out": T.File(fmt)})
    s_when = Step("guarded", t_mk).when(wf_in.flag)
    t_req = _file_tool("req", {"inp": T.File(fmt)}, {"done": T.File(fmt)})
    with pytest.raises(diagnostics.SophiosError) as exc_opt:
        Workflow("opt_no_unwrap", inputs=Inputs(flag=T.Bool), steps=[s_when, Step("next", t_req)])
    assert exc_opt.value.diagnostic.code is diagnostics.Code.E204


@pytest.mark.fast
def test_wic_converters_key_and_config_loading(tmp_path: object) -> None:
    """Workflow-level `.wic` `converters:` and `sophios.toml` `[inference].converters` synthesize depth-1 steps."""
    from pathlib import Path

    from sophios import config as sophios_config

    root = Path(str(tmp_path))
    f_a, f_b = _FMTS[0], _FMTS[1]
    _file_tool("mk_a", {}, {"a": T.File(f_a)}).write(root / "mk_a.wic")
    _file_tool("conv_ab", {"a": T.File(f_a)}, {"b": T.File(f_b)}).write(root / "conv_ab.wic")
    _file_tool("use_b", {"b": T.File(f_b)}, {"done": T.File(f_b)}).write(root / "use_b.wic")

    wf_path = root / "pipe.wic"
    wf_path.write_text(
        "workflow: pipe\n"
        "converters:\n"
        "  - conv_ab.wic\n"
        "steps:\n"
        "  s1: { run: mk_a.wic }\n"
        "  s2: { run: use_b.wic }\n",
        encoding="utf-8",
    )
    res = driver.compile_workflow(wf_path, target="cwl")
    assert res.ok and res.workflow is not None, res.diagnostics
    assert any(getattr(b.meta.origin, "synthesized", False) for b in res.workflow.bindings)

    disabled = driver.compile_workflow(
        wf_path,
        target="cwl",
        inference_policy=infer.InferencePolicy(disabled=True),
    )
    assert not disabled.ok and any(d.code is diagnostics.Code.E204 for d in disabled.diagnostics)

    (root / "sophios.toml").write_text('[inference]\nconverters = ["conv_ab.wic"]\n', encoding="utf-8")
    loaded_cfg = sophios_config.load_config(wf_path)
    assert loaded_cfg["converters"] == [str((root / "conv_ab.wic").resolve())]


@pytest.mark.fast
def test_derived_outputs_resolve_whole_step_alias_reads() -> None:
    """When step 2 explicitly reads `step1.outputs.outDir`, step 1's `outDir` is consumed and does not clash."""
    t1 = _file_tool("dl", {}, {"outDir": T.Dir})
    t2 = _file_tool("mid", {"directory": T.Dir}, {"sub": T.Dir})
    t3 = _file_tool("ren", {"inpDir": T.Dir}, {"outDir": T.Dir})
    s1 = Step("s1", t1)
    s2 = Step("s2", t2).bind(directory=s1.outputs.outDir)
    s3 = Step("s3", t3).bind(inpDir=s2.outputs.sub)
    wf = Workflow("alias_read_ok", steps=[s1, s2, s3])
    assert [name for name, _ in wf.to_kernel().outputs] == ["outDir"]
