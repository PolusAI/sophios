"""PR 3A-2 proof gates: quarantined 0.0.1 legacy door, 46-case inference benchmark, and corpus compilation."""
from collections.abc import Mapping
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any
import jsonschema
import pytest
from ruamel.yaml import YAML

from sophios import diagnostics, driver
from sophios.doors import legacy
from sophios.kernel import statics

_HAS_CWLTOOL = sys.platform != "win32" and shutil.which("cwltool") is not None


def _write_synth_tools(dest: Path) -> None:
    """Materialize the 4 minimal CWL v1.2 tools shared by tests/core/data/infer/."""
    dest.mkdir(parents=True, exist_ok=True)
    ns = {"edam": "https://edamontology.org/"}
    txt = "edam:format_2330"
    specs: dict[str, dict[str, Any]] = {
        "mk_file": {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "baseCommand": "true",
            "$namespaces": ns,
            "inputs": {"name": {"type": "string", "inputBinding": {"position": 1}}},
            "outputs": {"file": {"type": "File", "format": txt, "outputBinding": {"glob": "$(inputs.name)"}}},
        },
        "xform": {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "baseCommand": "true",
            "$namespaces": ns,
            "inputs": {
                "file": {"type": "File", "inputBinding": {"position": 1}},
                "name": {"type": "string", "inputBinding": {"position": 2}},
            },
            "outputs": {"file": {"type": "File", "format": txt, "outputBinding": {"glob": "$(inputs.name)"}}},
        },
        "join": {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "baseCommand": "true",
            "$namespaces": ns,
            "inputs": {
                "left": {"type": "File", "inputBinding": {"position": 1}},
                "right": {"type": "File", "inputBinding": {"position": 2}},
                "name": {"type": "string", "inputBinding": {"position": 3}},
            },
            "outputs": {"file": {"type": "File", "format": txt, "outputBinding": {"glob": "$(inputs.name)"}}},
        },
        "count": {
            "cwlVersion": "v1.2",
            "class": "CommandLineTool",
            "baseCommand": "true",
            "requirements": {"InlineJavascriptRequirement": {}},
            "inputs": {"file": {"type": "File", "inputBinding": {"position": 1}}},
            "outputs": {"n": {"type": "int", "outputBinding": {"outputEval": "$(1)"}}},
        },
    }
    for stem, doc in specs.items():
        (dest / f"{stem}.cwl").write_text(json.dumps(doc, indent=2), encoding="utf-8")


def _validate_cwl(cwl_path: Path) -> None:
    if not _HAS_CWLTOOL:
        return
    proc = subprocess.run(["cwltool", "--validate", str(cwl_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"cwltool --validate failed on {cwl_path}:\n{proc.stdout}\n{proc.stderr}"


def _run_cwltool(cwl_path: Path, job: Mapping[str, Any], tmp_path: Path) -> dict[str, Any]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    job_path = tmp_path / f"{cwl_path.stem}_job.json"
    job_path.write_text(json.dumps(dict(job)), encoding="utf-8")
    out_dir = tmp_path / f"{cwl_path.stem}_out"
    out_dir.mkdir(exist_ok=True)
    proc = subprocess.run(
        ["cwltool", "--no-container", "--quiet", "--outdir", str(out_dir), str(cwl_path), str(job_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"cwltool failed ({proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
    return dict(json.loads(proc.stdout))


def _assert_no_sophios_keys(files: Mapping[str, str]) -> None:
    for rel, text in files.items():
        assert "sophios:" not in text, f"Proprietary sophios: key leaked into {rel}"


def _find_axle_root() -> Path:
    axle = Path(__file__).resolve().parents[3]
    if axle.name == "sophios-worktrees":
        return axle.parent
    if axle.parent.name == "sophios-worktrees":
        return axle.parent.parent
    return axle


def test_version_direction_and_dropped_constructs(tmp_path: Path) -> None:
    """0.2.0->0.0.1 works; 0.0.1->0.2.0 is E207; !cwl/when/requirements/0.1.0 are E102."""
    sub_v01 = tmp_path / "legacy_sub.wic"
    sub_v01.write_text(
        "inputs:\n  msg: string\nsteps:\n  echo:\n    in:\n      message: msg\n",
        encoding="utf-8",
    )
    caller_v02 = tmp_path / "caller_v02.wic"
    caller_v02.write_text(
        "workflow: caller\n"
        "inputs:\n  text: String\n"
        "steps:\n"
        "  s:\n"
        "    run: legacy_sub.wic\n"
        "    in:\n      msg: !* text\n"
        "    out:\n      s1_echo_stdout: !& out_f\n"
        "outputs:\n  out: !* out_f\n",
        encoding="utf-8",
    )
    ok_res = driver.compile_workflow(caller_v02, out_dir=tmp_path / "ok_out")
    assert ok_res.ok and ok_res.root_path is not None and ok_res.artifact is not None
    _assert_no_sophios_keys(ok_res.artifact.files)
    _validate_cwl(ok_res.root_path)

    bad_caller = tmp_path / "legacy_calls_v02.wic"
    bad_caller.write_text("steps:\n  caller_v02.wic:\n    in:\n      text: !ii hi\n", encoding="utf-8")
    e207 = driver.compile_workflow(bad_caller)
    assert not e207.ok and any(d.code is diagnostics.Code.E207 for d in e207.diagnostics)

    for fname, body in (
        ("cwl_tag.wic", "steps:\n  echo:\n    in:\n      message: !cwl {source: x}\n"),
        ("when_js.wic", "steps:\n  echo:\n    when: $(inputs.ok)\n    in:\n      message: !ii hi\n"),
        ("reqs.wic", "requirements:\n  InlineJavascriptRequirement: {}\nsteps:\n  echo:\n    in:\n      message: !ii hi\n"),
        ("v010.wic", "command: echo {x}\ninputs: {x: string}\noutputs: {}\n"),
    ):
        p = tmp_path / fname
        p.write_text(body, encoding="utf-8")
        res = driver.compile_workflow(p)
        assert not res.ok and any(d.code is diagnostics.Code.E102 for d in res.diagnostics), fname


def test_implementations_overrides_anchors_and_outputs(tmp_path: Path) -> None:
    """wic: implementations, deep wic: steps: overrides, cross-call anchors, and mangled outputSource."""
    (tmp_path / "impl_a.wic").write_text(
        "steps:\n"
        "  touch:\n"
        "    in:\n      filename: !ii a.txt\n"
        "  append:\n"
        "    in:\n      str: !ii from_a\n",
        encoding="utf-8",
    )
    (tmp_path / "impl_b.wic").write_text(
        "steps:\n"
        "  touch:\n"
        "    in:\n      filename: !ii b.txt\n"
        "  append:\n"
        "    in:\n      str: !ii from_b\n",
        encoding="utf-8",
    )
    (tmp_path / "dispatch.wic").write_text(
        "wic:\n"
        "  default_implementation: a\n"
        "  implementations:\n"
        "    a:\n      steps:\n        impl_a.wic:\n"
        "    b:\n      steps:\n        impl_b.wic:\n",
        encoding="utf-8",
    )
    root_wf = tmp_path / "root.wic"
    root_wf.write_text(
        "outputs:\n"
        "  final_text:\n"
        "    type: string\n"
        "    outputSource: root__step__2__cat/stdout\n"
        "steps:\n"
        "  dispatch.wic:\n"
        "  cat:\n"
        "    in:\n      file: !* chosen_file\n"
        "wic:\n"
        "  steps:\n"
        "    (1, dispatch.wic):\n"
        "      wic:\n"
        "        implementation: b\n"
        "        steps:\n"
        "          (1, impl_b.wic):\n"
        "            wic:\n"
        "              steps:\n"
        "                (2, append):\n"
        "                  out:\n"
        "                  - file: !& chosen_file\n",
        encoding="utf-8",
    )
    res = driver.compile_workflow(root_wf, out_dir=tmp_path / "out")
    assert res.ok and res.root_path is not None and res.artifact is not None
    _assert_no_sophios_keys(res.artifact.files)
    _validate_cwl(res.root_path)
    if _HAS_CWLTOOL:
        out = _run_cwltool(res.root_path, {}, tmp_path / "run")
        assert out["final_text"].strip() == "from_b"


def test_legacy_scatter_execution_and_schema(tmp_path: Path) -> None:
    """0.0.1 flat_crossproduct scatter runs in cwltool, and legacy_schema() validates Draft-07."""
    wf_path = tmp_path / "sc.wic"
    wf_path.write_text(
        "steps:\n"
        "  touch:\n"
        "    scatter: [filename]\n"
        "    in:\n"
        "      filename: !ii [x.txt, y.txt]\n"
        "  cat:\n"
        "    scatter: [file]\n",
        encoding="utf-8",
    )
    res = driver.compile_workflow(wf_path, out_dir=tmp_path / "out")
    assert res.ok and res.root_path is not None
    _validate_cwl(res.root_path)
    if _HAS_CWLTOOL:
        out = _run_cwltool(res.root_path, {}, tmp_path / "run")
        assert len(out["s2_cat_stdout"]) == 2

    schema = legacy.legacy_schema()
    jsonschema.Draft7Validator.check_schema(schema)
    validator = jsonschema.Draft7Validator(schema)
    assert validator.is_valid({"steps": [{"id": "echo"}]})
    assert validator.is_valid({"wic": {"default_implementation": "a", "implementations": {}}})
    assert not validator.is_valid({"workflow": "v02", "steps": {}})
    assert not validator.is_valid({"requirements": {}, "steps": []})


def test_legacy_inference_benchmark_suite(tmp_path: Path) -> None:
    """All 46 0.0.1 cases in tests/core/data/infer/ match expected edges, insertions, E208, and Kernel statics."""
    repo_root = Path(__file__).resolve().parents[2]
    infer_root = repo_root / "tests/core/data/infer"
    synth_dir = tmp_path / "synth"
    _write_synth_tools(synth_dir)

    yaml = YAML(typ="safe")
    checked = 0
    for suite_dir in sorted(p for p in infer_root.iterdir() if p.is_dir()):
        exp_file = suite_dir / "expected.yaml"
        if not exp_file.exists():
            continue
        suite_shared = tmp_path / f"shared_{suite_dir.name}"
        suite_shared.mkdir()
        for cwl in suite_dir.glob("*.cwl"):
            shutil.copy2(cwl, suite_shared / cwl.name)
        cases = yaml.load(exp_file.read_text(encoding="utf-8")) or {}
        for case_name, spec in cases.items():
            wf_path = suite_dir / case_name / "workflow.wic"
            if not wf_path.exists() or case_name == "a_converter_written_in_wic":
                continue
            checked += 1
            raw_pol = spec.get("policy") or {}
            pol = legacy.InferencePolicy(
                disabled=bool(raw_pol.get("disabled", False)),
                use_naming_conventions=bool(raw_pol.get("use_naming_conventions", True)),
                renaming_conventions=tuple(tuple(p) for p in raw_pol.get("renaming_conventions", ())),
                insert_steps_automatically=bool(raw_pol.get("insert_steps_automatically", False)),
                format_rules=tuple((str(k), str(v)) for k, v in (raw_pol.get("format_rules") or {}).items()),
                strict=bool(raw_pol.get("strict", False)),
            )
            resolver = driver.CompositeResolver(
                base_dir=wf_path.parent,
                search_dirs=[wf_path.parent, suite_shared, synth_dir],
                legacy_policy=pol,
            )
            lres = legacy.load_legacy_wic(
                wf_path.read_text(encoding="utf-8"), str(wf_path), resolver, policy=pol, is_root=True
            )
            has_err = any(d.severity is diagnostics.Severity.ERROR for d in lres.diagnostics)
            expect_refused = bool(spec.get("refused", False))
            assert has_err is expect_refused, (suite_dir.name, case_name, lres.diagnostics)
            if not expect_refused:
                assert lres.workflow is not None and statics.check_workflow(lres.workflow).ok
                assert lres.graph is not None
                _assert_infer_case(lres.graph, lres.diagnostics, spec, f"{suite_dir.name}/{case_name}")
    assert checked == 46


def _assert_infer_case(
    graph: legacy.LegacyGraph,
    diags: tuple[diagnostics.Diagnostic, ...],
    spec: Mapping[str, Any],
    label: str,
) -> None:
    if "inserted" in spec:
        assert sum(1 for s in graph.steps if s.synthesized) == spec["inserted"], label
    if "edges" in spec:
        step_by_idx = {s.index: s for s in graph.steps}
        actual: dict[str, str] = {}
        for e in graph.inferred_edges:
            s_dst = step_by_idx[e.dst_index]
            s_src = step_by_idx[e.src_index]
            p_dst = next(p for p in s_dst.inputs if p.name == e.dst_port)
            p_src = next(p for p in s_src.outputs if p.name == e.src_port)
            chain = "".join(f"{name}~" for name, _ in p_src.leaf_steps)
            actual[f"{s_dst.step_id}@{s_dst.index}.{p_dst.origin_port}"] = (
                f"{s_src.step_id}@{s_src.index}.{chain}{p_src.origin_port}"
            )
        want = spec["edges"]
        if isinstance(want, Mapping) and "exact" in want:
            assert actual == (want["exact"] or {}), (label, actual, want["exact"])
        elif isinstance(want, Mapping):
            for k, v in want.items():
                assert actual.get(k) == v, (label, k, actual.get(k), v)
    if "diagnostics" in spec:
        want_diags = spec["diagnostics"]
        if not want_diags:
            assert not any(d.code is diagnostics.Code.E208 for d in diags), (label, diags)
        for wd in want_diags:
            if wd.get("code") in ("INFERENCE_GUESS", "INFERENCE_DUPLICATE"):
                sev = diagnostics.Severity.ERROR if wd.get("severity") == "error" else diagnostics.Severity.NOTE
                assert any(d.severity is sev and d.code is diagnostics.Code.E208 for d in diags), (label, diags)


def test_cookbook_001_compile_and_validate(tmp_path: Path) -> None:
    """Every active 0.0.1 cookbook workflow compiles to standard CWL v1.2; intentional error/dropped cases fail cleanly."""
    repo_root = Path(__file__).resolve().parents[2]
    cookbook_dir = repo_root / "docs/cookbook"
    dropped_e102 = {"greeting_if.wic", "raw_cwl.wic", "record.wic", "when.wic", "tally_words.wic", "tool_document.wic"}
    search_dirs = [repo_root / "cwl_adapters", cookbook_dir]

    compiled = 0
    for wf in sorted(cookbook_dir.glob("*.wic")):
        res = driver.compile_workflow(wf, search_dirs=search_dirs, out_dir=tmp_path / wf.stem)
        if wf.name == "greeting_graph_inferred.wic":
            assert not res.ok and any(d.code is diagnostics.Code.E208 for d in res.diagnostics)
        elif wf.name in dropped_e102:
            assert not res.ok and any(d.code is diagnostics.Code.E102 for d in res.diagnostics)
        else:
            assert res.ok and res.root_path is not None and res.artifact is not None, (wf.name, res.diagnostics)
            _assert_no_sophios_keys(res.artifact.files)
            _validate_cwl(res.root_path)
            compiled += 1
    assert compiled >= 20


@pytest.mark.cwl_corpus
def test_legacy_corpus_gate(tmp_path: Path) -> None:
    """Compile and cwltool-validate image-workflows and standalone/MD mm-workflows through doors/legacy."""
    repo_root = Path(__file__).resolve().parents[2]
    axle = _find_axle_root()
    search_dirs = [
        repo_root / "cwl_adapters",
        axle / "image-workflows/cwl_adapters",
        axle / "image-workflows/workflows",
        axle / "biobb_adapters/biobb_adapters",
        axle / "mm-workflows/cwl_adapters",
        axle / "mm-workflows/examples",
    ]
    ns_dirs = {"gpu": [axle / "mm-workflows/gpu"]}
    policy = legacy.InferencePolicy(
        insert_steps_automatically=True,
        format_rules=(
            ("edam:format_3881", "continue"),
            ("edam:format_3987", "continue"),
            ("edam:format_3878", "break"),
            ("edam:format_2033", "break"),
        ),
    )

    targets: list[Path] = []
    if (iw := axle / "image-workflows/workflows").is_dir():
        targets.extend(sorted(iw.rglob("*.wic")))
    if (mm := axle / "mm-workflows/examples").is_dir():
        for rel in (
            "docking/molgan.wic",
            "docking/load_trained_molgan.wic",
            "docking/download_smiles_ligand_db.wic",
            "diffdock/run_diffdock.wic",
            "diffdock/run_diffdock_weekly.wic",
            "rescoring/docking_rescoring.wic",
            "rescoring/docking_rescoring_weekly.wic",
            "gromacs/setup.wic",
            "gromacs/npt.wic",
            "gromacs/stability.wic",
        ):
            cand = mm / rel
            if cand.is_file():
                targets.append(cand)
    if not targets:
        pytest.skip("Sibling image-workflows / mm-workflows repos not checked out")

    for wf in targets:
        res = driver.compile_workflow(
            wf,
            search_dirs=search_dirs,
            namespace_dirs=ns_dirs,
            legacy_policy=policy,
            out_dir=tmp_path / wf.stem,
        )
        assert res.ok and res.root_path is not None and res.artifact is not None, (wf.name, res.diagnostics)
        _assert_no_sophios_keys(res.artifact.files)
        _validate_cwl(res.root_path)
