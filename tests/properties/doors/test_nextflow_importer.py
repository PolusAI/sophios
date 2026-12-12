"""PR 3B-2 proof gates: nf-lang v1/v2 importer, Hypothesis re-import law, corpus parity, and verbatim third-party hybrids."""
from collections.abc import Callable, Mapping, Sequence
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
from typing import Any, Final
from hypothesis import Phase, given, settings
import pytest

from core.budgets import budget
from properties.kernel.gen import GeneratedWorkflow, st_typed_workflow
from sophios import diagnostics, driver
from sophios.doors import legacy, programs
from sophios.doors.nextflow import (
    NextflowBackdoor,
    NextflowImporter,
    decode_nextflow,
    dumps_nextflow_params,
    encode_nextflow,
    has_nextflow_jvm,
    split_nf_ref,
)
from sophios.doors.nextflow._jvm import extract_nf_ast
from sophios.doors.protocols import Lowered
from sophios.kernel import abt, dynamics, statics, types
from sophios.runners import Nextflow, RunPolicy, RunSettings, answer_policy
from sophios.runtime import backends
from sophios.runtime._bundle import lower_for_runtime
from .conformance import POSITIVE_BUILDERS
from .harness import (
    CWL_ADAPTER,
    DOORS_FIXTURES,
    HAS_CWLTOOL,
    LocalOracleExec,
    assert_one_way_conformance,
    checkouts_root,
    file_val,
    validate_cwl,
)
from .test_nextflow_door import NEXTFLOW_ADAPTER, _build_64bit_nested_opt_and_dir_wf, _run_nextflow

_NF_FIX = DOORS_FIXTURES / "nextflow"
_TP_FIX = DOORS_FIXTURES / "third_party"
_HAS_NF_JVM = has_nextflow_jvm()
_HAS_NF_CLI = NEXTFLOW_ADAPTER.is_available
_HAS_DOCKER = shutil.which("docker") is not None
_REIMPORT_BUDGET = budget(12)
_CHECKOUTS = checkouts_root()
_CORPUS_WICS = (
    "image-workflows/workflows/bbbc.wic",
    "mm-workflows/workflows/docking/molgan.wic",
    "mm-workflows/workflows/docking/load_trained_molgan.wic",
)


def _walk_expr_tasks(expr: abt.Expr, out: list[abt.Task]) -> None:
    match expr:
        case abt.CallExpr(target, args):
            if isinstance(target, abt.Workflow):
                out.extend(_leaf_tasks(target))
            else:
                out.append(target)
            for _, arg_e in args:
                _walk_expr_tasks(arg_e, out)
        case (
            abt.TolerateExpr(_, body)
            | abt.AfterExpr(_, body)
            | abt.FieldExpr(body, _)
            | abt.InjExpr(_, body, _)
            | abt.WidenExpr(body, _)
            | abt.BoxExpr(body)
            | abt.UnboxExpr(body, _)
            | abt.GuardExpr(_, body)
            | abt.FlattenExpr(body)
            | abt.GroupByExpr(body, _)
        ):
            _walk_expr_tasks(body, out)
        case abt.ChooseExpr(branches, default):
            for br in branches:
                _walk_expr_tasks(br.body, out)
            _walk_expr_tasks(default, out)
        case abt.CaseExpr(scrut, arms):
            _walk_expr_tasks(scrut, out)
            for arm in arms:
                _walk_expr_tasks(arm.body, out)
        case abt.MapExpr(_, body, over) | abt.JoinExpr(over, body, _, _) | abt.LoopExpr(over, _, _, _, body):
            _walk_expr_tasks(over, out)
            _walk_expr_tasks(body, out)
        case abt.RecordExpr(fields):
            for _, fe in fields:
                _walk_expr_tasks(fe, out)
        case abt.ListExpr(items, _) | abt.ZipExpr(items) | abt.ProductExpr(items):
            for it in items:
                _walk_expr_tasks(it, out)


def _leaf_tasks(wf: abt.Workflow) -> list[abt.Task]:
    tasks: list[abt.Task] = []
    for binding in wf.bindings:
        _walk_expr_tasks(binding.expr, tasks)
    for _, out_e in wf.outputs:
        _walk_expr_tasks(out_e, tasks)
    return tasks


def _with_defaults(wf: abt.Workflow, overrides: Mapping[str, abt.Val]) -> dict[str, abt.Val]:
    defaults = {p.name: p.default for p in wf.inputs if p.default is not None}
    return defaults | dict(overrides)


def _corpus_search_dirs() -> list[Path]:
    candidates = (
        Path(__file__).resolve().parents[3] / "cwl_adapters",
        _CHECKOUTS / "image-workflows/cwl_adapters",
        _CHECKOUTS / "image-workflows/workflows",
        _CHECKOUTS / "mm-workflows/cwl_adapters",
    )
    return [d for d in candidates if d.is_dir()]


def _stage_rnaseq_nf(dest: Path) -> Path:
    shutil.copytree(_TP_FIX / "rnaseq_nf", dest)
    up_bin = dest / "bin/fastqc.sh.upstream"
    real_bin = dest / "bin/fastqc.sh"
    up_bin.rename(real_bin)
    real_bin.chmod(0o755)
    return dest / "main.nf"


def _build_hisat2_index_tar(ref_fa: Path, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ref_fa, out_dir / "genome.fa")
    img = "community.wave.seqera.io/library/hisat2_samtools:5e49f68a37dc010e"
    cmd = [
        "docker", "run", "--rm", "--platform", "linux/amd64",
        "-v", f"{out_dir}:/work", "-w", "/work", img,
        "bash", "-euo", "pipefail", "-c",
        "hisat2-build -q genome.fa genome && tar -czf genome.tgz genome.*.ht2",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    return out_dir / "genome.tgz"


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NF_JVM, reason="Nextflow 26 JVM one-jar required")
@settings(_REIMPORT_BUDGET, phases=[Phase.explicit, Phase.reuse, Phase.generate])
@given(gen=st_typed_workflow())
def test_nf_reimport_roundtrip_property(gen: GeneratedWorkflow) -> None:
    """Every synthesized Kernel workflow lowered by NextflowBackdoor re-imports with exact port types and re-lowers."""
    bd = NextflowBackdoor()
    rep = bd.compile(gen.workflow)
    if not isinstance(rep, Lowered):
        return
    orig_checked = statics.check_workflow(gen.workflow)
    with tempfile.TemporaryDirectory() as td:
        pkg = Path(td)
        for rel, txt in rep.artifact.files.items():
            target = pkg / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(txt, encoding="utf-8")
        wf_reimp, diags = NextflowImporter().load(pkg / "workflow.nf", "workflow.nf")
        assert not diags and isinstance(wf_reimp, abt.Workflow)
        reimp_checked = statics.check_workflow(wf_reimp)
        assert reimp_checked.ok, reimp_checked.errors
        assert [(p.name, p.typ) for p in wf_reimp.inputs] == [(p.name, p.typ) for p in gen.workflow.inputs]
        assert reimp_checked.output_types == orig_checked.output_types
        assert isinstance(bd.compile(wf_reimp), Lowered)


@pytest.mark.nextflow
@pytest.mark.skipif(not (_HAS_NF_JVM and _HAS_NF_CLI), reason="Nextflow 26 CLI and JVM required")
@pytest.mark.parametrize(
    "rel_ref",
    ("v1_modular/main.nf", "v1_scatter/scatter_pipe.nf", "v2_typed/typed_pipe.nf", "call_from_wic/hybrid.wic"),
)
def test_nf_portable_import_and_cwl_cross_compilation(rel_ref: str, tmp_path: Path) -> None:
    """Declarative DSL2 v1, typed v2, and `.wic`->`.nf` workflows lower to portable tasks and conform on Nextflow and CWL."""
    inputs: dict[str, abt.Val] = {}
    if rel_ref == "v2_typed/typed_pipe.nf":
        seed = tmp_path / "seed.txt"
        seed.write_text("payload", encoding="utf-8")
        inputs["input_file"] = file_val(seed)
    wf = driver.load(_NF_FIX / rel_ref).to_kernel()
    assert isinstance(wf, abt.Workflow)
    assert all(isinstance(t, (abt.ExecTask, abt.ScriptTask)) for t in _leaf_tasks(wf))
    full_inputs = _with_defaults(wf, inputs)
    assert isinstance(assert_one_way_conformance(NEXTFLOW_ADAPTER, wf, full_inputs, tmp_path / "nf"), dynamics.Ok)
    assert isinstance(assert_one_way_conformance(CWL_ADAPTER, wf, full_inputs, tmp_path / "cwl"), dynamics.Ok)


@pytest.mark.nextflow
@pytest.mark.skipif(not (_HAS_NF_JVM and _HAS_NF_CLI), reason="Nextflow 26 CLI and JVM required")
@pytest.mark.parametrize(
    ("ref", "payload"),
    (
        ("seqera_training/trim_galore.nf#TRIM_GALORE", {}),
        ("nf_core/modules/nf-core/fastqc/main.nf#FASTQC", {"scatter_safe": True, "has_container": True}),
    ),
)
def test_verbatim_groovy_and_brace_glob_processes_stay_nextflow_only(ref: str, payload: dict[str, bool]) -> None:
    """A Groovy preamble or a `{a,b}` brace glob keeps a verbatim third-party process as a Nextflow-only task."""
    task = driver.load(f"{_TP_FIX / ref}").to_kernel()
    assert isinstance(task, abt.OpaqueTask) and isinstance(task.payload, Mapping)
    assert {key: task.payload[key] for key in payload} == payload


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NF_JVM, reason="Nextflow 26 JVM one-jar required")
@pytest.mark.parametrize(
    ("case_id", "builder"),
    (*POSITIVE_BUILDERS, ("nf_64bit_nested_opt_and_dir", _build_64bit_nested_opt_and_dir_wf)),
)
def test_nf_reimport_behavioral_equivalence(
    case_id: str,
    builder: Callable[[Path], tuple[abt.Workflow, dict[str, abt.Val]]],
    tmp_path: Path,
) -> None:
    """A NextflowBackdoor bundle re-imports to a workflow that lowers again and evaluates on the oracle as the original."""
    _ = case_id
    build_dir = tmp_path / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    wf_orig, inputs = builder(build_dir)
    emitted = driver.compile_workflow(wf_orig, target="nextflow", out_dir=tmp_path / "pkg")
    assert emitted.ok and emitted.root_path is not None
    wf_reimp, diags = NextflowImporter().load(emitted.root_path, "workflow.nf")
    assert not diags and isinstance(wf_reimp, abt.Workflow) and statics.check_workflow(wf_reimp).ok
    assert driver.compile_workflow(wf_reimp, target="nextflow", out_dir=tmp_path / "pkg_again").ok
    ora_orig = dynamics.evaluate_workflow(wf_orig, inputs, LocalOracleExec(tmp_path / "ora"))
    ora_reimp = dynamics.evaluate_workflow(wf_reimp, inputs, LocalOracleExec(tmp_path / "reimp"))
    assert isinstance(ora_orig, dynamics.Ok) and isinstance(ora_reimp, dynamics.Ok)
    assert dynamics.observable_equiv(ora_reimp.value, ora_orig.value)


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NF_JVM, reason="Nextflow 26 JVM one-jar required")
@pytest.mark.parametrize("rel_wic", _CORPUS_WICS)
def test_nf_corpus_full_roundtrip(rel_wic: str, tmp_path: Path) -> None:
    """Each corpus `.wic` workflow compiles to Nextflow, re-imports cleanly via NextflowImporter, and re-compiles."""
    wic_path = _CHECKOUTS / rel_wic
    if not wic_path.is_file():
        pytest.skip(f"Sibling corpus checkout not present: {wic_path}")
    emitted = driver.compile_workflow(
        wic_path,
        target="nextflow",
        search_dirs=_corpus_search_dirs(),
        legacy_policy=legacy.InferencePolicy(),
        out_dir=tmp_path / "pkg1",
    )
    assert emitted.ok and emitted.root_path is not None and emitted.workflow is not None, emitted.diagnostics
    wf_reimp, diags = NextflowImporter().load(emitted.root_path, "workflow.nf")
    assert not diags and isinstance(wf_reimp, abt.Workflow)
    assert statics.check_workflow(wf_reimp).ok
    assert len(_leaf_tasks(wf_reimp)) == len(_leaf_tasks(emitted.workflow))
    re_emitted = driver.compile_workflow(wf_reimp, target="nextflow", out_dir=tmp_path / "pkg2")
    assert re_emitted.ok, re_emitted.diagnostics


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NF_JVM, reason="Nextflow 26 JVM one-jar required")
@pytest.mark.parametrize(
    ("source", "cwl_refusal", "reimports"),
    (
        ("hybrid_portable_rnaseq.wic", None, False),
        ("hybrid_nfcore_bam_qc.wic", diagnostics.Code.E301, True),
        ("rnaseq_nf", diagnostics.Code.E301, False),
    ),
)
def test_verbatim_third_party_compiles_validates_and_roundtrips(
    source: str, cwl_refusal: diagnostics.Code | None, reimports: bool, tmp_path: Path
) -> None:
    """Verbatim BioCWL+Seqera, BioCWL+nf-core and Seqera rnaseq-nf compile for Nextflow; CWL takes only the portable one."""
    path = _stage_rnaseq_nf(tmp_path / "rnaseq_src") if source == "rnaseq_nf" else _TP_FIX / source
    wf = driver.load(path).to_kernel()
    assert isinstance(wf, abt.Workflow)
    on_cwl = driver.compile_workflow(wf, target="cwl", out_dir=tmp_path / "cwl")
    if cwl_refusal is None:
        assert on_cwl.ok and on_cwl.root_path is not None, on_cwl.diagnostics
        validate_cwl(on_cwl.root_path)
    else:
        assert not on_cwl.ok and any(d.code is cwl_refusal for d in on_cwl.diagnostics)
    on_nextflow = driver.compile_workflow(wf, target="nextflow", out_dir=tmp_path / "nf")
    assert on_nextflow.ok and on_nextflow.root_path is not None, on_nextflow.diagnostics
    bundle, _ = extract_nf_ast(on_nextflow.root_path)
    assert bundle is not None and not bundle["errors"]
    if reimports:
        again, again_diags = NextflowImporter().load(on_nextflow.root_path, "workflow.nf")
        assert not again_diags and isinstance(again, abt.Workflow) and statics.check_workflow(again).ok


@pytest.mark.nextflow
@pytest.mark.docker
@pytest.mark.skipif(not (_HAS_NF_JVM and _HAS_NF_CLI and HAS_CWLTOOL and _HAS_DOCKER), reason="Nextflow, cwltool, and Docker required")
def test_verbatim_portable_hybrid_executes_on_cwl_and_nextflow(tmp_path: Path) -> None:
    """Verbatim `cutadapt-paired.cwl` -> `hisat2_align_pe.nf` -> `fastqc_2.cwl` executes on both `cwltool` and `nextflow`."""
    idx_tar = _build_hisat2_index_tar(_TP_FIX / "data/ggal_ref.fa", tmp_path / "idx")
    r1 = _TP_FIX / "data/ggal_gut_1.fq"
    r2 = _TP_FIX / "data/ggal_gut_2.fq"

    cwl_pkg = driver.compile_workflow(_TP_FIX / "hybrid_portable_rnaseq.wic",
                                      target="cwl", out_dir=tmp_path / "cwl_pkg")
    assert cwl_pkg.ok and cwl_pkg.root_path is not None
    cwl_job = tmp_path / "cwl_job.json"
    cwl_job.write_text(
        json.dumps({
            "reads_1": {"class": "File", "path": str(r1)},
            "reads_2": {"class": "File", "path": str(r2)},
            "index_zip": {"class": "File", "path": str(idx_tar)},
        }),
        encoding="utf-8",
    )
    cwl_run = subprocess.run(
        ["cwltool", "--quiet", "--outdir", str(tmp_path / "cwl_out"), str(cwl_pkg.root_path), str(cwl_job)],
        capture_output=True, text=True, check=False,
    )
    assert cwl_run.returncode == 0, f"STDOUT:\n{cwl_run.stdout}\nSTDERR:\n{cwl_run.stderr}"
    cwl_outputs = json.loads(cwl_run.stdout)
    assert all(Path(cwl_outputs[k]["path"]).stat().st_size >
               0 for k in ("aligned_bam", "fastqc_html", "fastqc_summary"))

    nf_pkg = driver.compile_workflow(_TP_FIX / "hybrid_portable_rnaseq.wic",
                                     target="nextflow", out_dir=tmp_path / "nf_pkg")
    assert nf_pkg.ok and nf_pkg.root_path is not None and nf_pkg.workflow is not None
    nf_job = {
        "reads_1": encode_nextflow(file_val(r1), types.FileT()),
        "reads_2": encode_nextflow(file_val(r2), types.FileT()),
        "index_zip": encode_nextflow(file_val(idx_tar), types.FileT()),
    }
    params_p = tmp_path / "nf_params.json"
    params_p.write_text(dumps_nextflow_params(nf_job), encoding="utf-8")
    limits_cfg = tmp_path / "ci_limits.config"
    limits_cfg.write_text("process.resourceLimits = [ cpus: 2, memory: 4.GB ]\n", encoding="utf-8")
    nf_run = subprocess.run(
        ["nextflow", "run", str(nf_pkg.root_path), "-c", str(limits_cfg), "-params-file", str(params_p),
         "-output-dir", str(tmp_path / "nf_out"), "-w", str(tmp_path / "nf_w")],
        cwd=nf_pkg.root_path.parent, env=os.environ | {"NXF_ANSI_LOG": "false"}, capture_output=True, text=True, check=False,
    )
    assert nf_run.returncode == 0, f"STDOUT:\n{nf_run.stdout}\nSTDERR:\n{nf_run.stderr}"
    nf_outputs = json.loads((tmp_path / "nf_out/_sophios_outputs.json").read_text(encoding="utf-8"))
    assert all(Path(nf_outputs[k]["path"]).stat().st_size > 0 for k in ("aligned_bam", "fastqc_html", "fastqc_summary"))


_KEPT_AS_NEXTFLOW: Final = ("nextflow_cases/decline_python_calls_bin/main.nf", "third_party/rnaseq_nf/main.nf")


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NF_JVM, reason="Java 17+ and Nextflow 26+ required to import")
@pytest.mark.parametrize("pipeline", _KEPT_AS_NEXTFLOW)
def test_a_nextflow_run_writes_the_compiled_pipeline_as_it_is(tmp_path: Path, pipeline: str) -> None:
    """A run writes every file the back door compiled, unchanged and with `bin/` runnable; its policy lines follow."""
    source = DOORS_FIXTURES / pipeline
    pipeline_wf = driver.load(source).kernel
    assert isinstance(pipeline_wf, abt.Workflow)
    lowered = lower_for_runtime(pipeline_wf, target="nextflow", root_dir=source.parent)
    policy = answer_policy(RunPolicy(retries=1), Nextflow.name)
    written = backends.NextflowBackend().write(lowered, tmp_path, run=RunSettings(Nextflow(), config=policy.config))
    folder = written.documents[0].parent
    on_disk = {path.relative_to(folder).as_posix(): path for path in folder.rglob("*") if path.is_file()}
    compiled = dict(lowered.artifact.files)
    compiled["nextflow.config"] += "".join(f"{line}\n" for line in policy.config)
    assert {rel: path.read_text(encoding="utf-8") for rel, path in on_disk.items()} == compiled
    assert all(os.access(path, os.X_OK) for rel, path in on_disk.items() if rel.startswith("bin/"))


@pytest.mark.nextflow
@pytest.mark.docker
@pytest.mark.skipif(not (_HAS_NF_JVM and _HAS_NF_CLI and _HAS_DOCKER), reason="Nextflow and Docker required")
def test_verbatim_nfcore_subworkflow_hybrid_and_rnaseq_nf_execute(tmp_path: Path) -> None:
    """Verbatim BioCWL -> nf-core `BAM_SORT_STATS_SAMTOOLS` + `MULTIQC` -> BioCWL and Seqera `rnaseq-nf` execute under Docker."""
    ref_fa = _TP_FIX / "data/ggal_ref.fa"
    r1 = _TP_FIX / "data/ggal_gut_1.fq"
    r2 = _TP_FIX / "data/ggal_gut_2.fq"
    idx_tar = _build_hisat2_index_tar(ref_fa, tmp_path / "idx")

    nfc_pkg = driver.compile_workflow(_TP_FIX / "hybrid_nfcore_bam_qc.wic",
                                      target="nextflow", out_dir=tmp_path / "nfc_pkg")
    assert nfc_pkg.ok and nfc_pkg.root_path is not None
    nfc_params = tmp_path / "nfc_params.json"
    nfc_params.write_text(
        dumps_nextflow_params({
            "ref_fasta": encode_nextflow(file_val(ref_fa, fmt="bio/fasta"), types.FileT(fmt="bio/fasta")),
            "reads_1": encode_nextflow(file_val(r1), types.FileT()),
            "reads_2": encode_nextflow(file_val(r2), types.FileT()),
            "index_zip": encode_nextflow(file_val(idx_tar), types.FileT()),
        }),
        encoding="utf-8",
    )
    limits_cfg = tmp_path / "ci_limits.config"
    limits_cfg.write_text("process.resourceLimits = [ cpus: 2, memory: 4.GB ]\n", encoding="utf-8")
    nfc_run = subprocess.run(
        ["nextflow", "run", str(nfc_pkg.root_path), "-c", str(limits_cfg), "-params-file", str(nfc_params),
         "-output-dir", str(tmp_path / "nfc_out"), "-w", str(tmp_path / "nfc_w")],
        cwd=nfc_pkg.root_path.parent, env=os.environ | {"NXF_ANSI_LOG": "false"}, capture_output=True, text=True, check=False,
    )
    assert nfc_run.returncode == 0, f"STDOUT:\n{nfc_run.stdout[-4000:]}\nSTDERR:\n{nfc_run.stderr[-4000:]}"
    nfc_out = json.loads((tmp_path / "nfc_out/_sophios_outputs.json").read_text(encoding="utf-8"))
    for key in ("flagstat", "stats", "idxstats", "coverage_png", "coverage_tsv", "multiqc_html"):
        assert Path(nfc_out[key]["path"]).stat().st_size > 0, key

    rna_main = _stage_rnaseq_nf(tmp_path / "rnaseq_src")
    rna_pkg = driver.compile_workflow(rna_main, target="nextflow", out_dir=tmp_path / "rna_pkg")
    assert rna_pkg.ok and rna_pkg.root_path is not None
    rna_params = tmp_path / "rna_params.json"
    rna_params.write_text(
        dumps_nextflow_params({
            "reads": str(_TP_FIX / "data/ggal_gut_{1,2}.fq"),
            "transcriptome": str(ref_fa),
            "multiqc": str(rna_main.parent / "multiqc"),
        }),
        encoding="utf-8",
    )
    docker_env = os.environ | {"NXF_ANSI_LOG": "false"}
    if platform.machine() in ("arm64", "aarch64"):
        docker_env["DOCKER_DEFAULT_PLATFORM"] = "linux/amd64"
    rna_run = subprocess.run(
        ["nextflow", "run", str(rna_pkg.root_path), "-c", str(limits_cfg), "-params-file", str(rna_params),
         "-output-dir", str(tmp_path / "rna_out"), "-w", str(tmp_path / "rna_w")],
        cwd=rna_pkg.root_path.parent, env=docker_env, capture_output=True, text=True, check=False,
    )
    assert rna_run.returncode == 0, f"STDOUT:\n{rna_run.stdout[-4000:]}\nSTDERR:\n{rna_run.stderr[-4000:]}"
    rna_out = json.loads((tmp_path / "rna_out/_sophios_outputs.json").read_text(encoding="utf-8"))
    assert Path(rna_out["multiqc_report"]["path"]).stat().st_size > 0


_CASES = DOORS_FIXTURES / "nextflow_cases"
_LIFT_CASES = sorted(_CASES.glob("lift_*"))
_OTHER_CASES = sorted(case for case in _CASES.iterdir() if case not in _LIFT_CASES)
_LIFT_OUTPUTS = [
    pytest.param(case, output, id=f"{case.name}-{output}")
    for case in _LIFT_CASES
    for output in json.loads((case / "expect.json").read_text(encoding="utf-8"))["outputs"]
]
_LiftRun = tuple[dict[str, dict[str, str]], dict[str, str]]


def _nextflow_published_files(project: Path, out_dir: Path) -> dict[str, str]:
    """Run `nextflow run main.nf` in `project` and return each published file's text by name."""
    proc = subprocess.run(
        ["nextflow", "run", "main.nf", "-output-dir", str(out_dir), "-w", str(out_dir.parent / "nf_work")],
        cwd=project,
        env=os.environ | {"NXF_ANSI_LOG": "false", "NXF_OFFLINE": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    return {p.name: p.read_text(encoding="utf-8") for p in out_dir.iterdir() if p.is_file()}


def _file_texts(val: abt.Val) -> dict[str, str]:
    """The text of each file in `val`, a file or a list of files, by name."""
    members = val.items if isinstance(val, abt.ListVal) else (val,)
    return {m.basename: Path(m.loc).read_text(encoding="utf-8") for m in members if isinstance(m, abt.FileVal)}


def _oracle_files(wf: abt.Workflow, tmp_path: Path) -> dict[str, dict[str, str]]:
    """Evaluate `wf` on the local oracle and return each output's files as text by name."""
    result = dynamics.evaluate_workflow(wf, _with_defaults(wf, {}), LocalOracleExec(tmp_path / "oracle"))
    assert isinstance(result, dynamics.Ok) and isinstance(result.value, abt.RecordVal), result
    return {name: _file_texts(val) for name, val in result.value.items}


def _lift_and_run(case: Path, tmp_path: Path) -> _LiftRun:
    """Import a lift project and run it: the oracle's files by output, and the files `nextflow run` published."""
    expect = json.loads((case / "expect.json").read_text(encoding="utf-8"))
    project = tmp_path / "project"
    shutil.copytree(case, project)
    obj, _ = NextflowImporter().load(project / "main.nf", "main.nf")
    assert isinstance(obj, abt.Workflow)
    leaves = _leaf_tasks(obj)
    assert [t.name for t in leaves if not isinstance(t, (abt.ExecTask, abt.ScriptTask))] == []
    images = {t.name: t.container for t in leaves if isinstance(t, abt.ScriptTask) and t.container is not None}
    assert images == expect.get("containers", {})
    limits = {t.name: t.needs.time_seconds for t in leaves if t.needs.time_seconds is not None}
    assert limits == expect.get("time_seconds", {})
    oracle = _oracle_files(obj, tmp_path)
    published = _nextflow_published_files(project, tmp_path / "nf_out")
    assert sorted(oracle) == sorted(expect["outputs"])
    assert {name for files in oracle.values() for name in files} == set(published)
    return oracle, published


@pytest.fixture(scope="module", name="lift_run")
def _lift_run(tmp_path_factory: pytest.TempPathFactory) -> Callable[[Path], _LiftRun]:
    """Import and run each lift project once for the module; a project that fails, fails each of its outputs."""
    runs: dict[Path, _LiftRun | AssertionError] = {}

    def run_once(case: Path) -> _LiftRun:
        if case not in runs:
            try:
                runs[case] = _lift_and_run(case, tmp_path_factory.mktemp(case.name))
            except AssertionError as failure:
                runs[case] = failure
        run = runs[case]
        if isinstance(run, AssertionError):
            raise run
        return run

    return run_once


@pytest.mark.nextflow
@pytest.mark.skipif(not (_HAS_NF_JVM and _HAS_NF_CLI), reason="Nextflow 26 CLI and JVM required")
@pytest.mark.parametrize(("case", "output"), _LIFT_OUTPUTS)
def test_nf_lifted_output_equals_nextflow_run(case: Path, output: str, lift_run: Callable[[Path], _LiftRun]) -> None:
    """Lift dir = `main.nf` + `expect.json` {"outputs", "containers"}; an output holds what `nextflow run` publishes."""
    oracle, published = lift_run(case)
    assert oracle[output] and oracle[output] == {name: published[name] for name in oracle[output]}


def _check_bundle(obj: abt.Workflow, expect: dict[str, Any], project: Path, tmp_path: Path) -> None:
    """The Nextflow bundle of a declined import publishes what the project does, and re-imports."""
    compiled = driver.compile_workflow(obj, target="nextflow", out_dir=tmp_path / "pkg")
    assert compiled.ok and compiled.root_path is not None
    if expect.get("bundle_runs"):
        returncode, raw_out, logs = _run_nextflow(compiled.root_path, obj, {}, tmp_path / "bundle_run")
        assert returncode == 0 and raw_out is not None, logs[-2000:]
        bundle_files: dict[str, str] = {}
        for name, typ in statics.check_workflow(obj).output_types.items():
            bundle_files |= _file_texts(decode_nextflow(raw_out[name], typ))
        assert bundle_files == _nextflow_published_files(project, tmp_path / "nf_out")
    if expect.get("bundle_reimports"):
        again, again_diags = NextflowImporter().load(compiled.root_path, compiled.root_path.name)
        assert isinstance(again, abt.Workflow)
        assert not any(d.severity is diagnostics.Severity.ERROR for d in again_diags)


def _check_declined(
    obj: Any, diags: Sequence[diagnostics.Diagnostic], expect: dict[str, Any], project: Path, tmp_path: Path
) -> None:
    """A declined import keeps a Nextflow-only task, says why in a NOTE, and is refused by the CWL target."""
    assert isinstance(obj, abt.Workflow)
    leaves = _leaf_tasks(obj)
    assert any(isinstance(t, abt.OpaqueTask) for t in leaves)
    assert any(d.severity is diagnostics.Severity.NOTE for d in diags)
    if expect.get("keeps_script_task"):
        assert any(isinstance(t, abt.ScriptTask) for t in leaves)
    on_cwl = driver.compile_workflow(obj, target="cwl")
    assert not on_cwl.ok and any(d.code is diagnostics.Code.E301 and d.target == "cwl" for d in on_cwl.diagnostics)
    if expect.get("bundle_runs") or expect.get("bundle_reimports"):
        _check_bundle(obj, expect, project, tmp_path)


@pytest.mark.nextflow
@pytest.mark.skipif(not (_HAS_NF_JVM and _HAS_NF_CLI), reason="Nextflow 26 CLI and JVM required")
@pytest.mark.parametrize("case", _OTHER_CASES, ids=lambda case: case.name)
def test_nf_import_case(case: Path, tmp_path: Path) -> None:
    """Case dir = `main.nf` + `expect.json` {"expect": "decline" | "refuse"; "code" and an optional "line" for refuse}."""
    expect = json.loads((case / "expect.json").read_text(encoding="utf-8"))
    project = tmp_path / "project"
    shutil.copytree(case, project)
    obj, diags = NextflowImporter().load(project / "main.nf", "main.nf")
    if expect["expect"] == "decline":
        _check_declined(obj, diags, expect, project, tmp_path)
        return
    assert obj is None and (diags[0].code.name, diags[0].target) == (expect["code"], "nextflow")
    if "line" in expect:
        assert diags[0].span is not None and diags[0].span.line == expect["line"]


@pytest.mark.fast
def test_an_import_without_nextflow_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The importer uses the `nextflow` a run uses; without one it stops instead of skipping the config."""
    monkeypatch.setattr(programs, "runner_program", lambda _name: None)
    project = tmp_path / "project"
    shutil.copytree(_CASES / "lift_config", project)
    obj, diags = NextflowImporter().load(project / "main.nf", "main.nf")
    assert obj is None and [(diag.code, diag.target) for diag in diags] == [(diagnostics.Code.E103, "nextflow")]


@pytest.mark.fast
@pytest.mark.parametrize(
    ("ref", "parts"),
    (
        ("a.nf#P", ("a.nf", "P")),
        ("run#1/main.nf", ("run#1/main.nf", "")),
        ("run#1/main.nf#P", ("run#1/main.nf", "P")),
        ("tool.cwl#x", ("tool.cwl#x", "")),
    ),
)
def test_a_hash_names_a_process_only_after_nf(ref: str, parts: tuple[str, str]) -> None:
    """A `#` names a process only after `.nf`; elsewhere it is part of the path and is never dropped."""
    assert split_nf_ref(ref) == parts


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NF_JVM, reason="Nextflow 26 JVM required")
@pytest.mark.parametrize(
    ("ref", "expected"),
    (
        ("{nf}/main.nf", abt.Workflow),
        ("{nf}/modules/text_ops.nf#MAKE_MSG", abt.ScriptTask),
        ("{nf}/modules/text_ops.nf#UPPER_FILE", abt.ScriptTask),
        ("{nf}/modules/text_ops.nf", (diagnostics.Code.E102, "nextflow")),
        ("{nf}/modules/text_ops.nf#NO_SUCH_PROC", (diagnostics.Code.E104, "nextflow")),
        ("{nf}/missing.nf", (diagnostics.Code.E104, None)),
        ("{cwl}/v1/my-tool.cwl#nope", (diagnostics.Code.E104, None)),
    ),
)
def test_a_reference_loads_the_file_or_the_process_it_names(
    ref: str, expected: type | tuple[diagnostics.Code, str | None], tmp_path: Path
) -> None:
    """`FILE.nf` loads its workflow and `FILE.nf#NAME` that process, under a folder named with a `#` too; the rest is refused."""
    folder = tmp_path / "run#1"
    shutil.copytree(_NF_FIX / "v1_modular", folder)
    full_ref = ref.format(nf=folder, cwl=DOORS_FIXTURES / "cwl")
    if isinstance(expected, type):
        assert isinstance(driver.load(full_ref).to_kernel(), expected)
        return
    with pytest.raises(diagnostics.SophiosError) as refused:
        driver.load(full_ref)
    assert (refused.value.diagnostic.code, refused.value.diagnostic.target) == expected


_UNICODE_SCRIPT = DOORS_FIXTURES / "nextflow_unicode" / "main.nf"


@pytest.mark.nextflow
@pytest.mark.skipif(not _HAS_NF_JVM, reason="Nextflow 26 JVM required")
def test_ast_keeps_non_ascii_script_text_under_the_c_locale(monkeypatch: pytest.MonkeyPatch) -> None:
    """The parser must read UTF-8 whatever the locale."""
    monkeypatch.setenv("LC_ALL", "C")
    ast, ast_diags = extract_nf_ast(_UNICODE_SCRIPT)
    assert ast is not None and not ast_diags
    assert not ast["errors"]
    assert "�" not in json.dumps(ast, ensure_ascii=False)
