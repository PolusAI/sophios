"""PR 3A-1 proof gates: CWL Hypothesis codec/totality properties, one-way soundness, and corpus census."""
from collections.abc import Callable, Mapping
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from typing import Final
from hypothesis import given, strategies as st
import pytest
import yaml

from core.budgets import budget
from core.helpers import REPO_ROOT
from kernel.gen import GeneratedWorkflow, st_mixed_members, st_type, st_typed_workflow, st_val, st_variant
from sophios import diagnostics, driver, std
from sophios.doors.cwl import CWL_MAX_SAFE_INT, CwlBackdoor, CwlImporter, CwlIntOverflowError, decode_cwl, encode_cwl
from sophios.doors.nextflow import NextflowBackdoor
from sophios.doors.protocols import Lowered, Refused
from sophios.kernel import abt, dynamics, types
from sophios.runtime._bundle import coerce_runtime_val
from sophios.api.python import Step, Tool, Workflow
from sophios.api.python.types import Inputs, Outputs, String
from .conformance import FAILURE_BUILDERS, POSITIVE_BUILDERS
from .harness import (
    CWL_ADAPTER,
    DOORS_FIXTURES,
    HAS_CWLTOOL,
    assert_codec_laws,
    assert_no_proprietary_keys,
    assert_one_way_conformance,
    assert_stage3_totality,
    checkouts_root,
    dir_val,
    file_val,
    run_cwltool,
    validate_cwl,
)

FAST = budget(120)
_CWL_FIX = DOORS_FIXTURES / "cwl"


@pytest.mark.fast
@FAST
@given(data=st.data())
def test_cwl_codec_roundtrip_and_injectivity(data: st.DataObject) -> None:
    """Generated Kernel types either fail check_type with E303 or round-trip injectively on CWL; a Dyn value
    whose members differ at any depth is written as plain JSON; a File job input keeps its companions."""
    typ = data.draw(st_type(max_depth=2))
    v1 = data.draw(st_val(typ))
    v2 = data.draw(st_val(typ))
    with tempfile.TemporaryDirectory() as raw_tmp:
        assert_codec_laws(CWL_ADAPTER, typ, v1, v2, Path(raw_tmp))
    mixed_wire = encode_cwl(abt.DynVal(data.draw(st_mixed_members())), types.ANY)
    assert json.loads(json.dumps(mixed_wire)) == mixed_wire
    file_t = data.draw(st_variant(types.FileT()))
    file_v = data.draw(st_val(file_t))
    assert isinstance(file_t, types.FileT) and isinstance(file_v, abt.FileVal)
    unhashed = replace(file_v, sha256="", companions=tuple((s, replace(c, sha256="")) for s, c in file_v.companions))
    for job_value in (encode_cwl(file_v, file_t), file_v.loc):
        assert coerce_runtime_val(job_value, file_t, port_name="f") == unhashed


@pytest.mark.fast
@FAST
@given(gen=st_typed_workflow())
def test_cwl_stage3_totality(gen: GeneratedWorkflow) -> None:
    """CwlBackdoor.compile is total across arbitrary synthesized well-typed Kernel workflows."""
    assert_stage3_totality(CwlBackdoor(), gen.workflow)


@pytest.mark.fast
def test_cwl_injectivity_and_int_domain_boundaries() -> None:
    """Non-injective sums (including Int | Float), >53-bit ints, foreign Opaque, and Code/Loop fail loudly."""
    bd = CwlBackdoor()
    assert bd.check_type(types.SumT({"File": types.FileT(), "Dir": types.DirT()})) == ()
    for bad_t in (
        types.opt_t(types.opt_t(types.INT)),
        types.opt_t(types.SumT({"Unit": types.UNIT, "Int": types.INT})),
        types.SumT({"Alpha": types.INT, "Beta": types.FLOAT}),
        types.SumT({"String": types.STRING, "Enum": types.enum_t("A", "B")}),
        types.MapT(types.FileT()),
    ):
        ds = bd.check_type(bad_t)
        assert ds and ds[0].code is diagnostics.Code.E303

    assert decode_cwl(encode_cwl(abt.IntVal(CWL_MAX_SAFE_INT), types.INT), types.INT) == abt.IntVal(CWL_MAX_SAFE_INT)
    for bad_n in (CWL_MAX_SAFE_INT + 1, -(CWL_MAX_SAFE_INT + 1)):
        with pytest.raises(CwlIntOverflowError) as exc_info:
            encode_cwl(abt.IntVal(bad_n), types.INT)
        assert exc_info.value.diagnostic.code is diagnostics.Code.E504
        rep = bd.compile(abt.Workflow("big", (), (), (("y", abt.Lit(abt.IntVal(bad_n), types.INT)),)))
        assert isinstance(rep, Refused) and rep.diagnostics[0].code is diagnostics.Code.E303


@pytest.mark.fast
def test_cwl_stage3_capability_and_cycle_refusals(tmp_path: Path) -> None:
    """Foreign Opaque yields E301, CodeTask/LoopExpr yield E302, and .wic mutual recursion yields E102."""
    bd = CwlBackdoor()
    nf_op = abt.OpaqueTask("nf_p", "nextflow", {}, (), ())
    rep_nf = bd.compile(abt.Workflow("w1", (), (abt.Binding("s", abt.CallExpr(nf_op, ()), abt.StepMeta("s")),), ()))
    assert isinstance(rep_nf, Refused) and rep_nf.diagnostics[0].code is diagnostics.Code.E301

    ct = abt.CodeTask("py_f", "python", "m:f", (), (abt.OutputDecl("y", types.INT),))
    rep_ct = bd.compile(abt.Workflow("w2", (), (abt.Binding("s", abt.CallExpr(ct, ()), abt.StepMeta("s")),), ()))
    assert isinstance(rep_ct, Refused) and rep_ct.diagnostics[0].code is diagnostics.Code.E302

    loop = abt.LoopExpr(abt.Lit(abt.IntVal(0)), 2, "i", abt.PLit(abt.BoolVal(True)), abt.Var("i"))
    rep_lp = bd.compile(abt.Workflow("w3", (), (abt.Binding("s", loop, abt.StepMeta("s")),), (("y", abt.Var("s")),)))
    assert isinstance(rep_lp, Refused) and rep_lp.diagnostics[0].code is diagnostics.Code.E302

    z_op = abt.OpaqueTask(
        "z_op", "cwl", {"text": "cwlVersion: v1.2\nclass: CommandLineTool\ninputs: []\noutputs: []\n"}, (), ())
    rep_after = bd.compile(
        abt.Workflow(
            "w4", (),
            (
                abt.Binding("a", abt.CallExpr(z_op, ()), abt.StepMeta("a")),
                abt.Binding("b", abt.AfterExpr(("a",), abt.Lit(abt.IntVal(1))), abt.StepMeta("b")),
            ),
            (("y", abt.Var("b")),),
        )
    )
    assert isinstance(rep_after, Refused) and rep_after.diagnostics[0].code is diagnostics.Code.E303

    cyc = driver.compile_workflow(_CWL_FIX / "cycle/a.wic", target="cwl")
    assert not cyc.ok and any(d.code is diagnostics.Code.E102 for d in cyc.diagnostics)
    for name in sorted(std.STD_TOOLS):
        assert isinstance(driver.load(name, base_dir=tmp_path).to_kernel(), (abt.ExecTask, abt.ScriptTask))


@pytest.mark.fast
def test_cwl_importer_allowlist_and_bindings(tmp_path: Path) -> None:
    """Unsupported CWL bindings/features fall back to OpaqueTask; lifted ExecTask honors sort order and precedence."""
    imp = CwlImporter()
    opaque_cases: dict[str, str] = {
        "arr_pref": "inputs: {xs: {type: 'string[]', inputBinding: {prefix: --in}}}\n",
        "opt_arr_pref": "inputs: {xs: {type: 'string[]?', inputBinding: {prefix: --in}}}\n",
        "arr_vf": "inputs: {xs: {type: 'string[]', inputBinding: {valueFrom: K}}}\n",
        "arr_item_ib": "inputs: {xs: {type: {type: array, items: string, inputBinding: {prefix: -I}}, inputBinding: {}}}\n",
        "rec_fld_ib": "inputs: {r: {type: {type: record, fields: [{name: a, type: string, inputBinding: {prefix: -a}}]}, inputBinding: {}}}\n",
        "stdin_t": "inputs: {i: stdin}\n",
        "succ_codes": "successCodes: [0, 3]\ninputs: []\n",
        "esc_expr": "arguments: ['\\$(inputs.x)']\ninputs: {x: string}\n",
        "expr_pos": "inputs: {x: {type: string, inputBinding: {position: '$(1+1)'}}}\n",
    }
    for name, body in opaque_cases.items():
        p = tmp_path / f"{name}.cwl"
        p.write_text(
            f"cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [echo]\n{body}outputs: []\n", encoding="utf-8")
        t, ds = imp.load(p, p.name)
        assert not ds and isinstance(t, abt.OpaqueTask), (name, type(t).__name__, ds)
        if name == "stdin_t":
            assert isinstance(t.inputs[0].typ, types.FileT)

    # Path-based File default stays portable ExecTask (resolving relative location); inline contents stays OpaqueTask.
    (tmp_path / "a.txt").write_text("hi\n", encoding="utf-8")
    fdef = tmp_path / "fdef.cwl"
    fdef.write_text(
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [cat]\n"
        "inputs: {f: {type: File, default: {class: File, location: a.txt}}}\noutputs: []\n",
        encoding="utf-8",
    )
    ft, fds = imp.load(fdef, fdef.name)
    assert not fds and isinstance(ft, abt.ExecTask) and isinstance(ft.inputs[0].default, abt.FileVal)
    assert Path(ft.inputs[0].default.loc) == (tmp_path / "a.txt").resolve()

    fcontents = tmp_path / "fcontents.cwl"
    fcontents.write_text(
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [cat]\n"
        "inputs: {f: {type: File, default: {class: File, contents: hi, basename: a.txt}}}\noutputs: []\n",
        encoding="utf-8",
    )
    fc, fcds = imp.load(fcontents, fcontents.name)
    assert not fcds and isinstance(fc, abt.OpaqueTask)

    # Bare array lifts to RepeatWord; same-position inputs sort by name; requirements override hints.
    lifted = tmp_path / "lifted.cwl"
    lifted.write_text(
        "cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: [echo]\n"
        "requirements: {ResourceRequirement: {coresMin: 1}}\n"
        "hints: {ResourceRequirement: {coresMin: 3}}\n"
        "inputs:\n"
        "  - {id: zeta, type: string, inputBinding: {position: 1}}\n"
        "  - {id: alpha, type: string, inputBinding: {position: 1}}\n"
        "  - {id: xs, type: 'string[]', inputBinding: {position: 2}}\n"
        "outputs: []\n",
        encoding="utf-8",
    )
    lt, lds = imp.load(lifted, lifted.name)
    assert not lds and isinstance(lt, abt.ExecTask) and isinstance(lt.cmd, abt.Command)
    assert lt.needs.cores == 1
    assert [lt.cmd.args[0], lt.cmd.args[1]] == [abt.HoleWord(abt.PortRef("alpha")), abt.HoleWord(abt.PortRef("zeta"))]
    assert isinstance(lt.cmd.args[2], abt.RepeatWord)


def test_cwl_opaque_include_packing_and_errors(tmp_path: Path) -> None:
    """Opaque CommandLineTool with $include packs cleanly (and broken $include yields Stage 3 E303)."""
    (tmp_path / "lib.js").write_text("function greet(x) { return 'hi:' + x; }\n", encoding="utf-8")
    tool = tmp_path / "with_inc.cwl"
    tool.write_text(
        "cwlVersion: v1.2\nclass: CommandLineTool\n"
        "requirements:\n  InlineJavascriptRequirement:\n    expressionLib: [{$include: lib.js}]\n"
        "baseCommand: [printf, '%s']\n"
        "arguments: [{valueFrom: '$(greet(inputs.x))'}]\n"
        "inputs: {x: string}\noutputs: {out: {type: string, outputBinding: {glob: out.txt, loadContents: true, outputEval: '$(self[0].contents)'}}}\n"
        "stdout: out.txt\n",
        encoding="utf-8",
    )
    t = Tool.load(tool, base_dir=tmp_path)
    wf_in = Inputs(x=String)
    s = Step("s", t).bind(x=wf_in.x)
    wf = Workflow("inc_wf", inputs=wf_in, steps=[s], outputs=Outputs(out=s.outputs.out))
    res = driver.compile_workflow(wf.to_kernel(), target="cwl", out_dir=tmp_path / "out")
    assert res.ok and res.root_path is not None, res.diagnostics
    if HAS_CWLTOOL:
        rc, out, logs = run_cwltool(res.root_path, {"x": "world"}, tmp_path / "run")
        assert rc == 0 and out is not None and out["out"] == "hi:world", logs

    (tmp_path / "lib.js").unlink()
    res_bad = driver.compile_workflow(wf.to_kernel(), target="cwl", out_dir=tmp_path / "out_bad")
    assert not res_bad.ok and any(d.code is diagnostics.Code.E303 for d in res_bad.diagnostics)


@pytest.mark.fast
def test_cwl_mixed_targets_and_step_default_folding(tmp_path: Path) -> None:
    """Mixed portable/opaque CWL tools, CWL subworkflows, and default:null folding validate without lit_/null_ tools."""
    t1 = Tool.load("v1/my-tool.cwl", base_dir=_CWL_FIX)
    t2 = Tool.load("v2/my-tool.cwl", base_dir=_CWL_FIX)
    cat_t = Tool.load("cat", base_dir=_CWL_FIX)
    assert isinstance(t1.to_kernel(), abt.ExecTask) and isinstance(t2.to_kernel(), abt.OpaqueTask)

    wf_in = Inputs(msg=String)
    s1 = Step("step_v1", t1).bind(msg=wf_in.msg)
    s2 = Step("read_it", cat_t).bind(file=s1.outputs["out-file"])
    s3 = Step("step_v2", t2).bind(x=s2.outputs.stdout)
    wf_py = Workflow("mixed_py", inputs=wf_in, steps=[s1, s2, s3], outputs=Outputs(res=s3.outputs.y))
    res_py = driver.compile_workflow(wf_py.to_kernel(), target="cwl", out_dir=tmp_path / "out_py")
    assert res_py.ok and res_py.root_path is not None and res_py.artifact is not None
    assert_no_proprietary_keys(res_py.artifact.files)
    validate_cwl(res_py.root_path)

    res_sub = driver.compile_workflow(_CWL_FIX / "v1/call_sub.wic", target="cwl", out_dir=tmp_path / "out_sub")
    assert res_sub.ok and res_sub.root_path is not None
    validate_cwl(res_sub.root_path)

    res_def = driver.compile_workflow(_CWL_FIX / "defaults/call_def.wic", target="cwl", out_dir=tmp_path / "out_def")
    assert res_def.ok and res_def.artifact is not None and res_def.root_path is not None
    assert not any(k.startswith(("_tools/lit_", "_tools/null_")) for k in res_def.artifact.files)
    validate_cwl(res_def.root_path)
    if HAS_CWLTOOL:
        rc, out, logs = run_cwltool(res_def.root_path, {}, tmp_path / "run_def")
        assert rc == 0 and out is not None and out["res"] == "N:ok", logs


def test_cwl_opaque_narrow_numeric_bridge(tmp_path: Path) -> None:
    """Calling an Opaque('cwl') tool with int?/float ports passes cwltool --validate and executes."""
    res = driver.compile_workflow(_CWL_FIX / "scale/use_scale.wic", target="cwl", out_dir=tmp_path / "out")
    assert res.ok and res.root_path is not None and res.artifact is not None
    assert_no_proprietary_keys(res.artifact.files)
    validate_cwl(res.root_path)
    if HAS_CWLTOOL:
        rc, out, logs = run_cwltool(res.root_path, {"n": 4}, tmp_path / "run")
        assert rc == 0 and out is not None and out["score"] == pytest.approx(6.0), logs


_LOOPS: Final = ("tests/surface/fixtures/forms/each_items.wic", "tests/core/scattering_scaling.wic")


def _loops_over_tools(wf: abt.Workflow) -> int:
    """How many bindings call a tool inside one or more loops."""
    count = 0
    for binding in wf.bindings:
        body = binding.expr
        while isinstance(body, abt.MapExpr):
            body = body.body
        count += isinstance(binding.expr, abt.MapExpr) and isinstance(body, abt.CallExpr)
    return count


@pytest.mark.fast
@pytest.mark.parametrize("source", _LOOPS)
def test_a_loop_runs_only_the_tool_it_calls_per_item(source: str) -> None:
    """Per item, the CWL runs only the tools its loops call: one scattered tool step per loop, none for an output."""
    path = REPO_ROOT / source
    res = driver.compile_workflow(path, target="cwl", search_dirs=(path.parent, REPO_ROOT / "cwl_adapters"))
    assert res.ok and res.artifact is not None and res.workflow is not None, res.diagnostics
    files = res.artifact.files
    scattered = [step for step in yaml.safe_load(files[res.artifact.root_file])["steps"].values() if "scatter" in step]
    runs = [yaml.safe_load(files.get(step["run"]) or files[f"_tools/{step['run']}"])["class"] for step in scattered]
    assert runs == ["CommandLineTool"] * _loops_over_tools(res.workflow)


@pytest.mark.skipif(not HAS_CWLTOOL, reason="cwltool unavailable on this platform")
@pytest.mark.parametrize(("case_id", "builder"), POSITIVE_BUILDERS)
def test_cwl_one_way_positive_conformance(
    case_id: str,
    builder: Callable[[Path], tuple[abt.Workflow, dict[str, abt.Val]]],
    tmp_path: Path,
) -> None:
    """CWL target conforms one-way to kernel.dynamics across std, Word binders, and all portable ABT constructors."""
    wf, inputs = builder(tmp_path)
    ora = assert_one_way_conformance(CWL_ADAPTER, wf, inputs, tmp_path)
    assert isinstance(ora, dynamics.Ok)
    if case_id == "std_and_staging":
        assert isinstance(ora.value, abt.RecordVal)
        loc_f = ora.value.fields["located"]
        assert isinstance(loc_f, abt.FileVal) and loc_f.basename == "a.txt"


@pytest.mark.skipif(not HAS_CWLTOOL, reason="cwltool unavailable on this platform")
def test_cwl_lit_file_and_dir_values(tmp_path: Path) -> None:
    """Lit(FileVal)/Lit(DirVal) in direct calls, standalone bindings, and lists validate and run under cwltool."""
    cat_t = driver.load("cat", base_dir=tmp_path).to_kernel()
    locate_t = driver.load("locate", base_dir=tmp_path).to_kernel()
    assert isinstance(cat_t, abt.ExecTask) and isinstance(locate_t, abt.ScriptTask)
    f = tmp_path / "greeting.txt"
    f.write_text("hello literal\n", encoding="utf-8")
    d = tmp_path / "docs"
    d.mkdir()
    (d / "report.csv").write_text("k,v\n1,2\n", encoding="utf-8")
    fv = file_val(f)
    dv = dir_val(d)
    wf = abt.Workflow(
        "lit_fd",
        (),
        (
            abt.Binding("direct", abt.CallExpr(cat_t, (("file", abt.Lit(fv)),)), abt.StepMeta("direct")),
            abt.Binding("bound_f", abt.Lit(fv), abt.StepMeta("bound_f")),
            abt.Binding("via_var", abt.CallExpr(cat_t, (("file", abt.Var("bound_f")),)), abt.StepMeta("via_var")),
            abt.Binding(
                "found",
                abt.CallExpr(locate_t, (("dir", abt.Lit(dv)), ("pattern", abt.Lit(abt.StringVal("*.csv"))))),
                abt.StepMeta("found"),
            ),
            abt.Binding(
                "file_list",
                abt.Lit(abt.ListVal((fv,)), types.ListT(types.FileT())),
                abt.StepMeta("file_list"),
            ),
        ),
        (
            ("direct_txt", abt.FieldExpr(abt.Var("direct"), "stdout")),
            ("var_txt", abt.FieldExpr(abt.Var("via_var"), "stdout")),
            ("located", abt.FieldExpr(abt.Var("found"), "file")),
            ("files", abt.Var("file_list")),
        ),
    )
    ora = assert_one_way_conformance(CWL_ADAPTER, wf, {}, tmp_path)
    assert isinstance(ora, dynamics.Ok) and isinstance(ora.value, abt.RecordVal)
    assert ora.value.fields["direct_txt"] == abt.StringVal("hello literal\n")
    assert ora.value.fields["var_txt"] == abt.StringVal("hello literal\n")
    loc_f = ora.value.fields["located"]
    assert isinstance(loc_f, abt.FileVal) and loc_f.basename == "report.csv"


@pytest.mark.skipif(not HAS_CWLTOOL, reason="cwltool unavailable on this platform")
@pytest.mark.parametrize("mode", ("Fast", "Full", "Off"))
def test_cwl_runs_the_tool_a_match_case_names(mode: str, tmp_path: Path) -> None:
    """Each case runs its own tool, and a null case runs nothing, so the result is `Opt`."""
    res = driver.compile_workflow(_CWL_FIX / "cases/said.wic", target="cwl")
    assert res.ok and res.workflow is not None, res.diagnostics
    ora = assert_one_way_conformance(CWL_ADAPTER, res.workflow, {"mode": abt.InjVal(mode, abt.UNIT_VAL)}, tmp_path)
    assert isinstance(ora, dynamics.Ok)


@pytest.mark.skipif(not HAS_CWLTOOL, reason="cwltool unavailable on this platform")
@pytest.mark.parametrize(("case_id", "builder", "expected_cls"), FAILURE_BUILDERS)
def test_cwl_one_way_failure_conformance(
    case_id: str,
    builder: Callable[[], tuple[abt.Workflow, dict[str, abt.Val]]],
    expected_cls: type[dynamics.RuntimeFailure],
    tmp_path: Path,
) -> None:
    """When kernel.dynamics returns Fail (TaskFailed | CaptureFailed | EvalError), cwltool exits non-zero."""
    _ = case_id
    wf, inputs = builder()
    ora = assert_one_way_conformance(CWL_ADAPTER, wf, inputs, tmp_path)
    assert isinstance(ora, dynamics.Fail) and isinstance(ora.error, expected_cls)


@pytest.mark.cwl_corpus
def test_cwl_corpus_import_census() -> None:
    """Import every valid .cwl file across sophios, image-workflows, mm-workflows, and biobb_adapters."""
    imp = CwlImporter()
    bd = CwlBackdoor()
    axle = checkouts_root()
    checked_any = False
    for repo, expect_all_exec in (("image-workflows", True), ("biobb_adapters", True), ("mm-workflows", False)):
        root = axle / repo
        if not root.is_dir():
            continue
        checked_any = True
        cwls = [p for p in sorted(root.rglob("*.cwl")) if ".git" not in p.parts and "autogenerated" not in p.parts]
        assert cwls
        for p in cwls:
            t, ds = imp.load(p, p.name)
            assert not ds and t is not None, (p, ds)
            if expect_all_exec:
                assert isinstance(t, abt.ExecTask), (p, type(t).__name__)
            if p.name == "config_tag_pdb.cwl":
                assert all(bd.check_type(port.typ) == () for port in t.inputs)
            if p.name == "preprocess_molgan_database.cwl":
                assert isinstance(t, abt.ExecTask)
    adapters = Path(__file__).resolve().parents[2] / "cwl_adapters"
    for p in sorted(adapters.glob("*.cwl")):
        checked_any = True
        t, ds = imp.load(p, p.name)
        assert not ds and isinstance(t, (abt.ExecTask, abt.OpaqueTask)), (p, ds)
    assert checked_any


@pytest.mark.fast
def test_cwl_importer_coerces_string_file_dir_defaults(tmp_path: Path) -> None:
    """Legacy CWL v1.0 string defaults on File/Dir coerce into typed FileVal/DirVal and keep the tool portable."""
    cwl = tmp_path / "str_defaults.cwl"
    cwl.write_text(
        "cwlVersion: v1.0\nclass: CommandLineTool\nbaseCommand: [echo]\n"
        "$namespaces:\n  edam: https://edamontology.org/\n"
        "inputs:\n"
        "  sdf:\n    type: File\n    format: [edam:format_3814]\n    default: system.sdf\n"
        "    inputBinding: {prefix: --sdf}\n"
        "  work:\n    type: Directory\n    default: out_dir\n"
        "    inputBinding: {prefix: --work}\n"
        "outputs:\n  out: {type: stdout}\nstdout: out.txt\n",
        encoding="utf-8",
    )
    task, ds = CwlImporter().load(cwl, cwl.name)
    assert not ds and isinstance(task, abt.ExecTask)
    in_map = {p.name: p for p in task.inputs}
    assert in_map["sdf"].default == abt.FileVal(loc="system.sdf", basename="system.sdf", fmt="chem/sdf")
    assert in_map["work"].default == abt.DirVal(loc="out_dir")
    wf = abt.Workflow(
        "str_def_wf",
        (abt.PortDecl("sdf", in_map["sdf"].typ), abt.PortDecl("work", in_map["work"].typ)),
        (abt.Binding("s", abt.CallExpr(task, (("sdf", abt.Var("sdf")), ("work", abt.Var("work")))), abt.StepMeta("s")),),
        (("out", abt.FieldExpr(abt.Var("s"), "out")),),
    )
    res = driver.compile_workflow(wf, target="cwl", out_dir=tmp_path / "out")
    assert res.ok and res.root_path is not None, res.diagnostics
    validate_cwl(res.root_path)

    spaced = tmp_path / "a b.txt"
    spaced.write_text("uri ok", encoding="utf-8")
    dec = decode_cwl({"class": "File", "location": spaced.resolve().as_uri()}, types.FileT())
    assert isinstance(dec, abt.FileVal) and Path(dec.loc) == spaced.resolve() and dec.sha256


_CUDA = DOORS_FIXTURES / "cwl" / "cuda"


def _cuda_hints(files: Mapping[str, str]) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    for text in files.values():
        loaded = yaml.safe_load(text)
        if not isinstance(loaded, dict):
            continue
        entries = list(loaded.get("hints") or []) + list(loaded.get("requirements") or [])
        for entry in entries:
            if isinstance(entry, dict) and str(entry.get("class", "")).endswith("CUDARequirement"):
                found.append(dict(entry))
    return found


@pytest.mark.fast
@pytest.mark.parametrize(
    ("name", "kind", "gpus", "runtime", "capability"),
    [
        ("count_and_strings.cwl", abt.ExecTask, 2, "12.6", "8.0"),
        ("count_only.cwl", abt.ExecTask, 4, None, None),
        ("absent_count.cwl", abt.ExecTask, 1, "12.6", "3.0"),
        ("blank_version.cwl", abt.ExecTask, 1, None, "3.0"),
        ("js_count.cwl", abt.OpaqueTask, None, "12.6", "3.0"),
        ("cap_list.cwl", abt.OpaqueTask, 1, "12.6", None),
        ("req_overrides_hint.cwl", abt.ExecTask, 3, "12.6", "8.0"),
    ],
)
def test_cwl_cuda_requirement_fills_needs(
    name: str,
    kind: type[abt.Task],
    gpus: int | None,
    runtime: str | None,
    capability: str | None,
) -> None:
    """A CUDA requirement fills Needs, and a list or a non-numeric count stays foreign."""
    path = _CUDA / name
    task, ds = CwlImporter().load(path, path.name)
    assert not ds and isinstance(task, kind)
    assert (task.needs.gpus, task.needs.gpu_runtime, task.needs.gpu_capability) == (gpus, runtime, capability)


@pytest.mark.fast
@pytest.mark.parametrize(
    ("name", "hint", "noted"),
    [
        (
            "count_and_strings.cwl",
            {
                "class": "cwltool:CUDARequirement",
                "cudaVersionMin": "12.6",
                "cudaComputeCapability": "8.0",
                "cudaDeviceCountMin": 2,
            },
            True,
        ),
        (
            "count_only.cwl",
            {"class": "cwltool:CUDARequirement", "cudaDeviceCountMin": 4},
            False,
        ),
    ],
)
def test_gpu_scheduler_strings_lower_on_cwl_and_note_on_nextflow(
    name: str, hint: dict[str, object], noted: bool
) -> None:
    """CWL emits the author's CUDA fields. Nextflow notes runtime and capability and still requests the count."""
    path = _CUDA / name
    task, ds = CwlImporter().load(path, path.name)
    assert not ds and isinstance(task, abt.ExecTask)
    wf = abt.Workflow("gpu", (), (abt.Binding("s", abt.CallExpr(task, ()), abt.StepMeta("s")),), ())
    cwl = CwlBackdoor().compile(wf)
    assert isinstance(cwl, Lowered) and _cuda_hints(cwl.artifact.files) == [hint]
    nf = NextflowBackdoor().compile(wf)
    assert isinstance(nf, Lowered)
    notes = [d for d in nf.notes if d.severity is diagnostics.Severity.NOTE]
    assert [d.code for d in notes] == ([diagnostics.Code.E303] if noted else [])
    assert f"accelerator {hint['cudaDeviceCountMin']}" in nf.artifact.files["workflow.nf"]


@pytest.mark.fast
def test_cwl_v10_tool_keeps_network_access() -> None:
    """A v1.0 tool had network with no NetworkAccess, as cwltool's upgrade keeps it; a v1.2 tool does not."""
    old = Tool.load("network/fetch_v10.cwl", base_dir=_CWL_FIX).to_kernel()
    new = Tool.load("legacy/synth/mk_file.cwl", base_dir=DOORS_FIXTURES).to_kernel()
    assert isinstance(old, abt.ExecTask) and old.needs.network is True
    assert isinstance(new, abt.ExecTask) and new.needs.network is None


@pytest.mark.fast
def test_cwl_edam_format_compiles_to_the_iri_the_tool_declared(tmp_path: Path) -> None:
    """An output format declared under the https EDAM namespace is written back as that same IRI."""
    mk_file = Tool.load("legacy/synth/mk_file.cwl", base_dir=DOORS_FIXTURES)
    wf_in = Inputs(name=String)
    step = Step("mk", mk_file).bind(name=wf_in.name)
    wf = Workflow("edam_wf", inputs=wf_in, steps=[step], outputs=Outputs(file=step.outputs.file))
    res = driver.compile_workflow(wf.to_kernel(), target="cwl", out_dir=tmp_path / "out")
    assert res.ok and res.artifact is not None, res.diagnostics
    tool = yaml.safe_load(res.artifact.files["_tools/mk_file.cwl"])
    assert tool["outputs"]["file"]["format"] == "https://edamontology.org/format_2330"


@pytest.mark.fast
def test_cwl_pack_handles_schema_dict_and_reports_errors() -> None:
    """Packing accepts dict-form SchemaDefRequirement $import and turns malformed $import failures into E303."""
    pack_dir = _CWL_FIX / "pack"
    good, ds = CwlImporter().load(pack_dir / "schema_dict.cwl", "schema_dict.cwl")
    assert not ds and isinstance(good, abt.OpaqueTask)
    good_wf = abt.Workflow(
        "pack_ok",
        (abt.PortDecl("msg", types.STRING),),
        (abt.Binding("s", abt.CallExpr(good, (("msg", abt.Var("msg")),)), abt.StepMeta("s")),),
        (("out", abt.FieldExpr(abt.Var("s"), "out")),),
    )
    assert isinstance(CwlBackdoor().compile(good_wf), Lowered)

    bad = abt.OpaqueTask(
        "bad_import",
        "cwl",
        {"text": (pack_dir / "bad_import.cwl").read_text(encoding="utf-8"), "path": str(pack_dir / "bad_import.cwl")},
        (abt.PortDecl("msg", types.STRING),),
        (abt.OutputDecl("out", types.FileT()),),
    )
    bad_wf = abt.Workflow(
        "pack_bad",
        (abt.PortDecl("msg", types.STRING),),
        (abt.Binding("s", abt.CallExpr(bad, (("msg", abt.Var("msg")),)), abt.StepMeta("s")),),
        (("out", abt.FieldExpr(abt.Var("s"), "out")),),
    )
    refused = CwlBackdoor().compile(bad_wf)
    assert isinstance(refused, Refused)
    assert [d.code for d in refused.diagnostics] == [diagnostics.Code.E303]
