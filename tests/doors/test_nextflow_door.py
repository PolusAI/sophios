"""PR 3B-1 proof gates: Nextflow Hypothesis codec/totality laws, one-way soundness, service form, and corpus."""
from collections.abc import Callable, Mapping
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any
from hypothesis import given, strategies as st
import pytest

from core.budgets import budget
from kernel.gen import GeneratedWorkflow, st_mixed_members, st_type, st_typed_workflow, st_val
from sophios import diagnostics, driver
from sophios.doors import legacy
from sophios.doors.nextflow import (
    NF_MAX_SAFE_INT,
    NextflowBackdoor,
    NfIntOverflowError,
    ServiceBundle,
    decode_nextflow,
    dumps_nextflow_params,
    encode_nextflow,
)
from sophios.doors.nextflow.audit import any_container, find_service_output_folders
from sophios.doors.nextflow.codec import check_nf_service_type
from sophios.doors.protocols import Lowered, Refused
from sophios.kernel import abt, dynamics, types
from .conformance import FAILURE_BUILDERS, POSITIVE_BUILDERS
from .harness import (
    DOORS_FIXTURES,
    TargetAdapter,
    assert_codec_laws,
    assert_one_way_conformance,
    assert_stage3_totality,
    checkouts_root,
    file_val,
    materialize_val,
)

FAST = budget(120)
_HAS_NEXTFLOW = sys.platform != "win32" and shutil.which("nextflow") is not None
_CHECKOUTS = checkouts_root()
_DOOR_FIX = DOORS_FIXTURES / "nextflow_door"
_CORPUS_WICS = (
    "image-workflows/workflows/bbbc.wic",
    "mm-workflows/examples/docking/molgan.wic",
    "mm-workflows/examples/docking/load_trained_molgan.wic",
)


def _corpus_search_dirs() -> list[Path]:
    candidates = (
        Path(__file__).resolve().parents[2] / "cwl_adapters",
        _CHECKOUTS / "image-workflows/cwl_adapters",
        _CHECKOUTS / "mm-workflows/cwl_adapters",
    )
    return [d for d in candidates if d.is_dir()]


def _load_wic_wf(rel: str) -> abt.Workflow:
    p = _DOOR_FIX / rel
    wf = driver.load(p.name, base_dir=p.parent).to_kernel()
    assert isinstance(wf, abt.Workflow)
    return wf


def _run_nextflow(
    root_path: Path, _wf: abt.Workflow, job: Mapping[str, Any], run_dir: Path
) -> tuple[int, Mapping[str, Any] | None, str]:
    run_dir.mkdir(parents=True, exist_ok=True)
    params_path = run_dir / "params.json"
    params_path.write_text(dumps_nextflow_params(job), encoding="utf-8")
    out_dir = run_dir / "out"
    proc = subprocess.run(
        [
            "nextflow", "run", str(root_path),
            "-params-file", str(params_path),
            "-output-dir", str(out_dir),
            "-w", str(run_dir / "work"),
        ],
        cwd=root_path.parent,
        env=os.environ | {"NXF_ANSI_LOG": "false", "NXF_OFFLINE": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    logs = f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    out_json = out_dir / "_sophios_outputs.json"
    if proc.returncode != 0 or not out_json.is_file():
        return (proc.returncode or 1), None, logs
    return 0, dict(json.loads(out_json.read_text(encoding="utf-8"))), logs


NEXTFLOW_ADAPTER = TargetAdapter(
    target="nextflow",
    backdoor=NextflowBackdoor(),
    max_safe_int=NF_MAX_SAFE_INT,
    overflow_exc=NfIntOverflowError,
    encode=encode_nextflow,
    decode=decode_nextflow,
    is_available=_HAS_NEXTFLOW,
    execute=_run_nextflow,
)


def _build_64bit_nested_opt_and_dir_wf(tmp_dir: Path) -> tuple[abt.Workflow, dict[str, abt.Val]]:
    """Load the 60-bit signed Long, `-0.0`, `Opt(Opt(Int))`, and writable `Dir` conformance fixture."""
    _ = tmp_dir
    inputs: dict[str, abt.Val] = {
        "big": abt.IntVal((1 << 60) + 7),
        "nz": abt.FloatVal(-0.0),
        "nested": abt.InjVal("Some", abt.InjVal("Null", abt.UNIT_VAL)),
        "target_dir": abt.DirVal("fresh.outDir"),
    }
    return _load_wic_wf("nf64/nf_64_wf.wic"), inputs


@pytest.mark.fast
@FAST
@given(data=st.data(), raw_str=st.text())
def test_nextflow_codec_roundtrip_injectivity_and_params_escape(data: st.DataObject, raw_str: str) -> None:
    """Every Kernel type round-trips losslessly; a Dyn value whose members differ at any depth round-trips or
    is refused; service-injective types and `$`-escaped params round-trip."""
    typ = data.draw(st_type(max_depth=2))
    v1 = data.draw(st_val(typ))
    v2 = data.draw(st_val(typ))
    assert NEXTFLOW_ADAPTER.backdoor.check_type(typ) == ()
    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp_root = Path(raw_tmp)
        assert_codec_laws(NEXTFLOW_ADAPTER, typ, v1, v2, tmp_root)
        mixed = abt.DynVal(materialize_val(data.draw(st_mixed_members()), tmp_root / "dyn"))
        try:
            mixed_back = decode_nextflow(encode_nextflow(mixed, types.ANY), types.ANY)
        except ValueError:
            mixed_back = mixed  # members that share no type are refused, as a typed value would be
        assert dynamics.observable_equiv(mixed_back, mixed)
        if check_nf_service_type(typ) == ():
            mv1 = materialize_val(v1, tmp_root / "svc")
            svc_raw = encode_nextflow(mv1, typ, service=True)
            assert dynamics.observable_equiv(decode_nextflow(svc_raw, typ), mv1)
    dumped = dumps_nextflow_params({"s": f"${{baseDir}}/{raw_str}", "v": encode_nextflow(v1, typ)})
    assert "$" not in dumped
    assert json.loads(dumped)["s"] == f"${{baseDir}}/{raw_str}"


@pytest.mark.fast
@FAST
@given(gen=st_typed_workflow())
def test_nextflow_stage3_and_service_totality(gen: GeneratedWorkflow) -> None:
    """`compile` and `compile_service` are total across arbitrary well-typed workflows; service folders are Dir inputs."""
    bd = NextflowBackdoor()
    assert_stage3_totality(bd, gen.workflow)
    svc = bd.compile_service(gen.workflow)
    assert isinstance(svc, (ServiceBundle, Refused))
    dir_inputs = {
        p.name
        for p in gen.workflow.inputs
        if isinstance(p.typ, types.DirT) or (isinstance(p.typ, types.ListT) and isinstance(p.typ.elem, types.DirT))
    }
    assert find_service_output_folders(gen.workflow) <= dir_inputs


@pytest.mark.fast
def test_nextflow_64bit_bounds_and_capability_refusals() -> None:
    """64-bit signed Long bounds and Stage-3 E301/E302/E303 refusals hold across foreign, gated, and unsafe-map tasks."""
    bd = NextflowBackdoor()
    assert NF_MAX_SAFE_INT == (1 << 63) - 1
    for bad in (NF_MAX_SAFE_INT + 1, -NF_MAX_SAFE_INT - 1):
        with pytest.raises(NfIntOverflowError) as exc_info:
            encode_nextflow(abt.IntVal(bad), types.INT)
        assert exc_info.value.diagnostic.code is diagnostics.Code.E504
        rep = bd.compile(abt.Workflow("wb", (), (), (("x", abt.Lit(abt.IntVal(bad))),)))
        assert isinstance(rep, Refused) and rep.diagnostics[0].code is diagnostics.Code.E303

    cwl_op = abt.OpaqueTask("foreign", "cwl", {"text": "class: CommandLineTool"}, (), ())
    ct = abt.CodeTask("pyfn", "python", "mod:fn", (), (abt.OutputDecl("y", types.INT),))
    no_cap = abt.ExecTask("nocap", (), (abt.OutputDecl("y", types.INT),), abt.Command(abt.LitWord("true")))
    for task, code in ((cwl_op, diagnostics.Code.E301), (ct, diagnostics.Code.E302), (no_cap, diagnostics.Code.E303)):
        rep = bd.compile(abt.Workflow("wt", (), (abt.Binding("s", abt.CallExpr(task, ()), abt.StepMeta("s")),), ()))
        assert isinstance(rep, Refused) and rep.diagnostics[0].code is code and rep.diagnostics[0].target == "nextflow"

    nf_zero = abt.OpaqueTask(
        "zero_op", "nextflow", {"text": "process zero_op {\n  script:\n  'true'\n}", "scatter_safe": False}, (), ()
    )
    gated = abt.GuardExpr(abt.PLit(abt.BoolVal(False)), abt.CallExpr(nf_zero, ()))
    mapped = abt.MapExpr("x", abt.CallExpr(nf_zero, ()), abt.Lit(abt.ListVal(()), types.ListT(types.INT)))
    for expr in (gated, mapped):
        rep_e = bd.compile(abt.Workflow("wg", (), (abt.Binding("g", expr, abt.StepMeta("g")),), ()))
        assert isinstance(rep_e, Refused) and rep_e.diagnostics[0].code is diagnostics.Code.E303


@pytest.mark.fast
def test_nextflow_service_bundle_contracts() -> None:
    """Service mode detects writable output folders (including lockstep zip) and refuses non-injective service types."""
    bd = NextflowBackdoor()
    autoseg_wf = _load_wic_wf("service/autoseg_wf.wic")
    svc = bd.compile_service(
        autoseg_wf,
        {
            "autoseg_input": abt.DirVal("input_directory"),
            "autoseg_output": abt.ListVal((abt.DirVal("segmentation-a"), abt.DirVal("segmentation-b"))),
        },
    )
    assert isinstance(svc, ServiceBundle) and svc.output_folders == frozenset({"autoseg_output"})
    assert svc.params["autoseg_output"] == [
        {"class": "Directory", "path": "segmentation-a"},
        {"class": "Directory", "path": "segmentation-b"},
    ]
    assert find_service_output_folders(_load_wic_wf("service/zip_seg.wic")) == frozenset({"outs"})

    bad_out = abt.Workflow("bad_id", autoseg_wf.inputs, autoseg_wf.bindings,
                           (("step~output", autoseg_wf.outputs[0][1]),))
    assert isinstance(bd.compile_service(bad_out), Refused)
    for bad_t in (types.opt_t(types.opt_t(types.INT)), types.FileT(companions=frozenset({".bai"}))):
        wf_bad = abt.Workflow("svc_bad", (abt.PortDecl("x", bad_t),), (), (("y", abt.Var("x")),))
        rep_bad = bd.compile_service(wf_bad)
        assert isinstance(rep_bad, Refused) and rep_bad.diagnostics[0].code is diagnostics.Code.E303

    # A guarded step holds an `Opt(Sum)` that never crosses the params or outputs boundary, so service mode accepts it.
    choice = types.SumT({"A": types.INT, "B": types.STRING})
    guarded = abt.Binding("g", abt.GuardExpr(abt.PVar("flag"), abt.Var("x")), abt.StepMeta("g"))
    inner_only = abt.Workflow(
        "svc_inner", (abt.PortDecl("x", choice), abt.PortDecl("flag", types.BOOL)), (guarded,), (("out", abt.Var("x")),)
    )
    assert isinstance(bd.compile_service(inner_only), ServiceBundle)


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NEXTFLOW, reason="nextflow CLI required")
@pytest.mark.parametrize(
    ("case_id", "builder"),
    (*POSITIVE_BUILDERS, ("nf_64bit_nested_opt_and_dir", _build_64bit_nested_opt_and_dir_wf)),
)
def test_nextflow_one_way_positive_conformance(
    case_id: str,
    builder: Callable[[Path], tuple[abt.Workflow, dict[str, abt.Val]]],
    tmp_path: Path,
) -> None:
    """Nextflow target conforms one-way to kernel.dynamics across std, Words, ABT constructors, and 64-bit types."""
    _ = case_id
    wf, inputs = builder(tmp_path)
    assert isinstance(assert_one_way_conformance(NEXTFLOW_ADAPTER, wf, inputs, tmp_path), dynamics.Ok)


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NEXTFLOW, reason="nextflow CLI required")
@pytest.mark.parametrize(("case_id", "builder", "expected_cls"), FAILURE_BUILDERS)
def test_nextflow_one_way_failure_conformance(
    case_id: str,
    builder: Callable[[], tuple[abt.Workflow, dict[str, abt.Val]]],
    expected_cls: type[dynamics.RuntimeFailure],
    tmp_path: Path,
) -> None:
    """When kernel.dynamics returns Fail (TaskFailed | CaptureFailed | EvalError), Nextflow exits non-zero."""
    _ = case_id
    wf, inputs = builder()
    ora = assert_one_way_conformance(NEXTFLOW_ADAPTER, wf, inputs, tmp_path)
    assert isinstance(ora, dynamics.Fail) and isinstance(ora.error, expected_cls)


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NEXTFLOW, reason="nextflow CLI required")
@pytest.mark.parametrize("rel_wic", ("impls/root.wic", "scatter/sc.wic"))
def test_nextflow_legacy_001_one_way_conformance(rel_wic: str, tmp_path: Path) -> None:
    """Elaborated 0.0.1 workflows (implementations/overrides + flat_crossproduct scatter) conform one-way on Nextflow."""
    leg_fix = DOORS_FIXTURES / "legacy"
    res = driver.compile_workflow(leg_fix / rel_wic, search_dirs=[leg_fix / "unix_tools"])
    assert res.ok and res.workflow is not None, res.diagnostics
    assert isinstance(assert_one_way_conformance(NEXTFLOW_ADAPTER, res.workflow, {}, tmp_path), dynamics.Ok)


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NEXTFLOW, reason="nextflow CLI required")
def test_nextflow_service_mode_real_execution(tmp_path: Path) -> None:
    """Single-file `compile_service` script executes under `nextflow run` and distinguishes `Some([])` from `Null`."""
    wf = _load_wic_wf("service/service_exec.wic")
    svc = NextflowBackdoor().compile_service(
        wf,
        {
            "opt_xs": abt.InjVal("Some", abt.ListVal(())),
            "out_dirs": abt.ListVal((abt.DirVal("seg_a"), abt.DirVal("seg_b"))),
        },
    )
    assert isinstance(svc, ServiceBundle) and svc.output_folders == frozenset(
        {"out_dirs"}) and svc.params["opt_xs"] == []
    nf_file = tmp_path / "service.nf"
    params_file = tmp_path / "service_params.json"
    out_dir = tmp_path / "svc_out"
    nf_file.write_text(svc.script, encoding="utf-8")
    params_file.write_text(dumps_nextflow_params(svc.params), encoding="utf-8")
    proc = subprocess.run(
        [
            "nextflow", "run", str(nf_file),
            "-params-file", str(params_file),
            "-output-dir", str(out_dir),
            "-w", str(tmp_path / "svc_work"),
        ],
        cwd=tmp_path,
        env=os.environ | {"NXF_ANSI_LOG": "false", "NXF_OFFLINE": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert not (out_dir / "_sophios_outputs.json").exists()
    assert (out_dir / "seg_a/note.txt").read_text(encoding="utf-8") == "some"
    assert (out_dir / "seg_b/note.txt").read_text(encoding="utf-8") == "some"


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NEXTFLOW, reason="nextflow CLI required")
def test_nextflow_fixture_edge_cases_and_scattered_companions(tmp_path: Path) -> None:
    """Fixture workflows for scattered companions, `${baseDir}`, `-0.0` predicates, and non-BMP globs conform to oracle."""
    comp_wf = _load_wic_wf("companions/comp_scatter_wf.wic")
    comp_in: dict[str, abt.Val] = {
        "tags": abt.ListVal((abt.StringVal("A"), abt.StringVal("B"))),
        "raw": abt.StringVal("${baseDir}/x"),
    }
    ora_c = assert_one_way_conformance(NEXTFLOW_ADAPTER, comp_wf, comp_in, tmp_path / "comp")
    assert isinstance(ora_c, dynamics.Ok) and isinstance(ora_c.value, abt.RecordVal)
    assert ora_c.value.fields["echoed"] == abt.StringVal("${baseDir}/x")
    out_json = json.loads((tmp_path / "comp/run_nextflow/out/_sophios_outputs.json").read_text(encoding="utf-8"))
    paths = [Path(item["path"]) for item in out_json["bams"]]
    assert [p.read_text(encoding="utf-8") for p in paths] == ["bam:A", "bam:B"]
    assert [(p.parent / "out.bam.bai").read_text(encoding="utf-8") for p in paths] == ["bai:A", "bai:B"]
    late_paths = [Path(item["path"]) for item in out_json["lates"]]
    assert [(p.parent / "late.bam.bai").read_text(encoding="utf-8") for p in late_paths] == ["lbai:A", "lbai:B"]
    solo_paths = [Path(item["path"]) for item in out_json["solos"]]
    assert [(p.parent / "solo.bam.bai").read_text(encoding="utf-8") for p in solo_paths] == ["sbai:A", "sbai:B"]

    edge_wf = _load_wic_wf("edge/edge_semantics.wic")
    ora_e = assert_one_way_conformance(NEXTFLOW_ADAPTER, edge_wf, {"z": abt.FloatVal(-0.0)}, tmp_path / "edge")
    assert isinstance(ora_e, dynamics.Ok) and isinstance(ora_e.value, abt.RecordVal)
    assert ora_e.value.fields["eq_zero"] == abt.InjVal("Some", abt.StringVal("1"))
    assert ora_e.value.fields["ge_zero"] == abt.StringVal("ge")


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NEXTFLOW, reason="nextflow CLI required")
def test_nextflow_readonly_dir_failure_and_resume_caching(tmp_path: Path) -> None:
    """Missing read-only `Dir` fails with `MissingInputPath`; `-resume` caches `map` gather and writable `Dir` tasks."""
    ro_wf = _load_wic_wf("resume/ro_dir_wf.wic")
    ro_res = driver.compile_workflow(ro_wf, target="nextflow", out_dir=tmp_path / "ro_pkg")
    assert ro_res.ok and ro_res.root_path is not None
    rc, _, logs = _run_nextflow(
        ro_res.root_path, ro_wf, {"d": encode_nextflow(abt.DirVal(
            str(tmp_path / "missing")), types.DirT())}, tmp_path / "ro_run"
    )
    assert rc != 0 and "MissingInputPath" in logs

    res_wf = _load_wic_wf("resume/resume_wf.wic")
    compiled = driver.compile_workflow(res_wf, target="nextflow", out_dir=tmp_path / "pkg")
    assert compiled.ok and compiled.root_path is not None
    params_path = tmp_path / "params.json"
    params_path.write_text(
        dumps_nextflow_params({"xs": ["a", "b"], "target_dir": {"class": "Directory",
                              "path": "fresh_out", "basename": "fresh_out"}}),
        encoding="utf-8",
    )
    cmd = [
        "nextflow", "run", str(compiled.root_path), "-params-file", str(params_path),
        "-output-dir", str(tmp_path / "out"), "-w", str(tmp_path / "work"),
    ]
    env = os.environ | {"NXF_ANSI_LOG": "false", "NXF_OFFLINE": "true"}
    assert subprocess.run(cmd, cwd=tmp_path / "pkg", env=env, capture_output=True,
                          text=True, check=False).returncode == 0
    trace_path = tmp_path / "trace.tsv"
    r2 = subprocess.run([*cmd, "-resume", "-with-trace", str(trace_path)], cwd=tmp_path /
                        "pkg", env=env, capture_output=True, text=True, check=False)
    assert r2.returncode == 0, r2.stderr
    rows = [ln.split("\t") for ln in trace_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert [row[rows[0].index("status")] for row in rows[1:]] == ["CACHED", "CACHED", "CACHED"]


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NEXTFLOW, reason="nextflow CLI required")
def test_nextflow_bundled_opaque_tuple_abi_and_scatter(tmp_path: Path) -> None:
    """Bundled `opaque_nf/` + `bin/` processes marshal `tuple(val(meta), path, opt_path)`, `optional`, `eval`, and scatter."""
    bnd_dir = _DOOR_FIX / "opaque_bundle"
    mod_txt = (bnd_dir / "modules/meta_proc.nf").read_text(encoding="utf-8")
    bin_txt = (bnd_dir / "bin/helper_upper.sh").read_text(encoding="utf-8")
    meta_t = types.MapT(types.STRING)
    rep_t = types.RecordT({"meta": meta_t, "report": types.FileT()})
    ver_t = types.RecordT({"process": types.STRING, "tool": types.STRING, "version": types.STRING})
    op_single = abt.OpaqueTask(
        "META_PROC",
        "nextflow",
        {
            "entry_name": "META_PROC",
            "entry_rel": "opaque_nf/modules/meta_proc.nf",
            "module_files": {"opaque_nf/modules/meta_proc.nf": mod_txt},
            "bin_files": {"bin/helper_upper.sh": bin_txt},
            "has_container": True,
            "scatter_safe": False,
            "total_nf_outputs": 3,
            "in_abi": [
                {"k": "tuple", "items": [{"k": "val", "port": "meta"}, {
                    "k": "path", "port": "src"}, {"k": "path", "port": "opt_cfg"}]}
            ],
            "out_abi": [
                {"k": "tuple", "emit": "report", "optional": False, "items": [
                    {"name": "meta", "k": "val"}, {"name": "report", "k": "path"}]},
                {"k": "path", "emit": "extra", "optional": True},
                {"k": "tuple", "emit": "versions", "optional": False, "items": [
                    {"name": "process", "k": "val"}, {"name": "tool", "k": "val"}, {"name": "version", "k": "eval"}]},
            ],
        },
        (abt.PortDecl("meta", meta_t), abt.PortDecl("src", types.FileT()),
         abt.PortDecl("opt_cfg", types.opt_t(types.FileT()))),
        (abt.OutputDecl("report", rep_t), abt.OutputDecl("extra", types.opt_t(types.FileT())), abt.OutputDecl("versions", ver_t)),
    )
    op_scatter = abt.OpaqueTask(
        "CUSTOM_UPPER",
        "nextflow",
        {"text": (DOORS_FIXTURES / "custom_upper.nf").read_text(encoding="utf-8")},
        (abt.PortDecl("src", types.FileT()), abt.PortDecl("suffix", types.STRING)),
        (abt.OutputDecl("result", types.FileT()),),
    )
    wf = abt.Workflow(
        "opaque_abi_wf",
        (abt.PortDecl("src", types.FileT()), abt.PortDecl("tags", types.ListT(types.STRING))),
        (
            abt.Binding(
                "m",
                abt.CallExpr(
                    op_single,
                    (
                        ("meta", abt.Lit(abt.MapVal({"id": abt.StringVal("s1")}), meta_t)),
                        ("src", abt.Var("src")),
                        ("opt_cfg", abt.InjExpr("Null", abt.Lit(abt.UNIT_VAL), types.opt_t(types.FileT()))),
                    ),
                ),
                abt.StepMeta("m"),
            ),
            abt.Binding(
                "sc",
                abt.MapExpr(
                    "t",
                    abt.FieldExpr(abt.CallExpr(op_scatter, (("src", abt.FieldExpr(abt.FieldExpr(
                        abt.Var("m"), "report"), "report")), ("suffix", abt.Var("t")))), "result"),
                    abt.Var("tags"),
                ),
                abt.StepMeta("sc"),
            ),
        ),
        (("extra", abt.FieldExpr(abt.Var("m"), "extra")), ("ver", abt.FieldExpr(
            abt.FieldExpr(abt.Var("m"), "versions"), "version")), ("outs", abt.Var("sc"))),
    )
    assert any_container(wf)
    assert isinstance(NextflowBackdoor().compile_service(wf), Refused)
    lowered = NextflowBackdoor().compile(wf)
    assert isinstance(lowered, Lowered) and "docker.enabled = true" in lowered.artifact.files["nextflow.config"]
    res = driver.compile_workflow(wf, target="nextflow", out_dir=tmp_path / "pkg")
    assert res.ok and res.root_path is not None
    src_f = tmp_path / "in.txt"
    src_f.write_text("hello", encoding="utf-8")
    job = {"src": encode_nextflow(file_val(src_f), types.FileT()), "tags": ["1", "2"]}
    rc, raw_out, logs = _run_nextflow(res.root_path, wf, job, tmp_path / "run")
    assert rc == 0 and raw_out is not None, logs
    assert decode_nextflow(raw_out["extra"], types.opt_t(types.FileT())) == abt.InjVal("Null", abt.UNIT_VAL)
    assert raw_out["ver"] == "1.0"
    assert [Path(x["path"]).read_text(encoding="utf-8") for x in raw_out["outs"]] == ["HELLO:1", "HELLO:2"]


@pytest.mark.fast
@pytest.mark.parametrize("rel_wic", _CORPUS_WICS)
def test_legacy_corpus_compiles_to_nextflow(rel_wic: str) -> None:
    """Legacy 0.0.1 corpus workflows compile through driver.compile_workflow(target='nextflow')."""
    wic_path = _CHECKOUTS / rel_wic
    if not wic_path.is_file():
        pytest.skip(f"Sibling corpus checkout not present: {wic_path}")
    res = driver.compile_workflow(
        wic_path, target="nextflow", search_dirs=_corpus_search_dirs(), legacy_policy=legacy.InferencePolicy()
    )
    assert res.ok and res.artifact is not None, res.diagnostics
    assert "workflow.nf" in res.artifact.files and "nextflow.config" in res.artifact.files


@pytest.mark.nextflow
@pytest.mark.docker
@pytest.mark.nextflow_corpus
@pytest.mark.parametrize("rel_wic", _CORPUS_WICS)
def test_nextflow_corpus_runs_through_new_driver(rel_wic: str, tmp_path: Path) -> None:
    """Corpus workflows compile through driver.compile_workflow(target='nextflow') and run to completion under Docker."""
    wic_path = _CHECKOUTS / rel_wic
    if not wic_path.is_file():
        pytest.skip(f"Sibling corpus checkout not present: {wic_path}")
    pkg_dir = tmp_path / "pkg"
    res = driver.compile_workflow(
        wic_path, target="nextflow", search_dirs=_corpus_search_dirs(), legacy_policy=legacy.InferencePolicy(), out_dir=pkg_dir
    )
    assert res.ok and res.root_path is not None, res.diagnostics
    out_dir = tmp_path / "out"
    proc = subprocess.run(
        [
            "nextflow", "run", str(res.root_path),
            "-params-file", str(pkg_dir / "nextflow_params.json"),
            "-output-dir", str(out_dir),
            "-w", str(tmp_path / "work"),
        ],
        cwd=pkg_dir,
        env=os.environ | {"NXF_ANSI_LOG": "false"},
        capture_output=True,
        text=True,
        timeout=3600,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout[-4000:]}\nSTDERR:\n{proc.stderr[-4000:]}"
    assert (out_dir / "_sophios_outputs.json").is_file()


_BACKENDS = Path(__file__).resolve().parents[1] / "core" / "data" / "backends"


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NEXTFLOW, reason="nextflow CLI required")
@pytest.mark.parametrize("wic", ["write_in_place.wic", "write_in_place_v2.wic"])
def test_a_compiled_nextflow_script_runs_a_folder_written_in_place(wic: str, tmp_path: Path) -> None:
    """Nextflow runs the compiled script with its params file and the workflow's own input, nothing more."""
    (tmp_path / "source.txt").write_text("", encoding="utf-8")
    pkg_dir = tmp_path / "pkg"
    res = driver.compile_workflow(_BACKENDS / wic, target="nextflow", search_dirs=[_BACKENDS], out_dir=pkg_dir)
    assert res.ok and res.root_path is not None, res.diagnostics
    params_path = pkg_dir / "nextflow_params.json"
    params = json.loads(params_path.read_text(encoding="utf-8"))
    params["source"] = {"class": "File", "path": str(tmp_path / "source.txt"), "basename": "source.txt"}
    params_path.write_text(json.dumps(params), encoding="utf-8")
    proc = subprocess.run(
        ["nextflow", "run", str(res.root_path), "-params-file", str(params_path),
         "-output-dir", str(tmp_path / "out"), "-w", str(tmp_path / "work")],
        cwd=pkg_dir,
        env=os.environ | {"NXF_ANSI_LOG": "false", "NXF_OFFLINE": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout[-2000:]
