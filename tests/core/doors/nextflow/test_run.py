"""Nextflow documents compiled and run through the door."""
from collections.abc import Callable
import json
import os
from pathlib import Path
import subprocess
import tempfile

from hypothesis import example, given, strategies as st
import pytest

from core.budgets import budget
from core.helpers import REPO_ROOT
from properties.doors.conformance import FAILURE_BUILDERS, POSITIVE_BUILDERS, st_runnable_workflow
from properties.doors.harness import DOORS_FIXTURES, assert_one_way_conformance, checkouts_root, file_val
from properties.doors.test_nextflow_door import (
    NEXTFLOW_ADAPTER,
    _CHECKOUTS,
    _CORPUS_WICS,
    _DOOR_FIX,
    _HAS_NEXTFLOW,
    _build_64bit_nested_opt_and_dir_wf,
    _corpus_search_dirs,
    _load_wic_wf,
    _run_nextflow,
)
from sophios import diagnostics, driver
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow, stdout, text
from sophios.api.python import types as T
from sophios.doors import legacy
from sophios.doors.nextflow import (
    NextflowBackdoor,
    ServiceBundle,
    decode_nextflow,
    dumps_nextflow_params,
    encode_nextflow,
)
from sophios.doors.nextflow.audit import any_container, find_service_output_folders
from sophios.doors.protocols import Lowered, Refused
from sophios.kernel import abt, dynamics, types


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
@budget(3)
@given(case=st_runnable_workflow())
def test_nextflow_generated_one_way_conformance(case: tuple[abt.Workflow, dict[str, abt.Val]]) -> None:
    """Generated runnable workflows conform one-way (`Nextflow <= kernel.dynamics`)."""
    wf, inputs = case
    with tempfile.TemporaryDirectory() as raw_tmp:
        assert isinstance(assert_one_way_conformance(NEXTFLOW_ADAPTER, wf, inputs, Path(raw_tmp)), dynamics.Ok)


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
    assert ora_c.value.fields["peeked"] == abt.ListVal((abt.StringVal("bai:A"), abt.StringVal("bai:B")))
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


_BACKENDS = REPO_ROOT / "tests" / "core" / "data" / "backends"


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


_TOKEN_ST = st.text("abcxyz012", min_size=1, max_size=5)


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NEXTFLOW, reason="nextflow CLI required")
@budget(3)
@example(prefix="p", items=[])
@example(prefix="p", items=["solo"])
@given(prefix=_TOKEN_ST, items=st.lists(_TOKEN_ST, min_size=0, max_size=3))
def test_nextflow_layer2_scatter_order_and_rank_erasure_law(prefix: str, items: list[str]) -> None:
    """Layer-2 Laws 1, 2, 6 + Keyed Bridge: empty `each`, reversed-delay order, and Rank-1 singleton == Rank-0."""
    t_in = Inputs(prefix=T.String, item=T.String, delay=T.String)
    t_out = Outputs(out=text(stdout))
    tool = Tool(
        "delay_tag",
        inputs=t_in,
        outputs=t_out,
        command=["sh", "-c", 'sleep "$1"; printf "%s:%s" "$2" "$3"', "--", t_in.delay, t_in.prefix, t_in.item],
    )
    wf_in = Inputs(prefix=T.String, rows=T.List(T.Record(item=T.String, delay=T.String)))
    mapped = Step("run", tool).each(row=wf_in.rows).bind(
        prefix=wf_in.prefix, item=lambda row: row.item, delay=lambda row: row.delay
    )
    wf_r1 = Workflow("layer2_order", inputs=wf_in, steps=[mapped], outputs=Outputs(outs=mapped.outputs.out)).to_kernel()
    rows = tuple(
        abt.RecordVal({"item": abt.StringVal(it), "delay": abt.StringVal(f"{0.08 * (len(items) - 1 - i):.2f}")})
        for i, it in enumerate(items)
    )
    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = Path(raw_tmp)
        ora1 = assert_one_way_conformance(
            NEXTFLOW_ADAPTER, wf_r1, {"prefix": abt.StringVal(prefix), "rows": abt.ListVal(rows)}, tmp / "r1"
        )
        assert isinstance(ora1, dynamics.Ok) and isinstance(ora1.value, abt.RecordVal)
        if len(items) == 1:
            s_in = Inputs(prefix=T.String, item=T.String, delay=T.String)
            s0 = Step("run", tool).bind(prefix=s_in.prefix, item=s_in.item, delay=s_in.delay)
            wf_r0 = Workflow("layer2_r0", inputs=s_in, steps=[s0], outputs=Outputs(out=s0.outputs.out)).to_kernel()
            r0_vals: dict[str, abt.Val] = {
                "prefix": abt.StringVal(prefix), "item": abt.StringVal(items[0]), "delay": abt.StringVal("0")
            }
            ora0 = assert_one_way_conformance(NEXTFLOW_ADAPTER, wf_r0, r0_vals, tmp / "r0")
            assert isinstance(ora0, dynamics.Ok) and isinstance(ora0.value, abt.RecordVal)
            assert ora1.value.fields["outs"] == abt.ListVal((ora0.value.fields["out"],))
