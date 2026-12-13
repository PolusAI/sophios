"""CWL documents compiled and run through the door."""
import tempfile
from collections.abc import Callable
from pathlib import Path

from hypothesis import given
import pytest

from core.budgets import budget
from core.helpers import REPO_ROOT
from properties.doors.conformance import FAILURE_BUILDERS, POSITIVE_BUILDERS, st_runnable_workflow
from properties.doors.harness import (
    CWL_ADAPTER,
    DOORS_FIXTURES,
    HAS_CWLTOOL,
    assert_no_proprietary_keys,
    assert_one_way_conformance,
    checkouts_root,
    dir_val,
    file_val,
    run_cwltool,
    validate_cwl,
)
from sophios import diagnostics, driver
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow
from sophios.api.python.types import String
from sophios.doors.cwl import CwlBackdoor, CwlImporter
from sophios.kernel import abt, dynamics, types

_CWL_FIX = DOORS_FIXTURES / "cwl"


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
@budget(6)
@given(case=st_runnable_workflow())
def test_cwl_generated_one_way_conformance(case: tuple[abt.Workflow, dict[str, abt.Val]]) -> None:
    """Generated runnable workflows conform one-way (`CWL <= kernel.dynamics`)."""
    wf, inputs = case
    with tempfile.TemporaryDirectory() as raw_tmp:
        assert isinstance(assert_one_way_conformance(CWL_ADAPTER, wf, inputs, Path(raw_tmp)), dynamics.Ok)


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
    adapters = REPO_ROOT / "cwl_adapters"
    for p in sorted(adapters.glob("*.cwl")):
        checked_any = True
        t, ds = imp.load(p, p.name)
        assert not ds and isinstance(t, (abt.ExecTask, abt.OpaqueTask)), (p, ds)
    assert checked_any
