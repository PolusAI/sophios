"""The 0.0.1 corpus, compiled through the legacy door."""
from pathlib import Path

import pytest

from core.helpers import REPO_ROOT
from properties.doors.harness import assert_no_proprietary_keys, checkouts_root, validate_cwl
from sophios import driver
from sophios.doors import legacy

_REPO_ROOT = REPO_ROOT


def _legacy_corpus_targets(axle: Path) -> list[Path]:
    targets: list[Path] = []
    if (iw := axle / "image-workflows/workflows").is_dir():
        targets.extend(sorted(iw.rglob("*.wic")))
    if (mm := axle / "mm-workflows/examples").is_dir():
        for rel in (
            "docking/molgan.wic", "docking/load_trained_molgan.wic", "docking/download_smiles_ligand_db.wic",
            "diffdock/run_diffdock.wic", "diffdock/run_diffdock_weekly.wic",
            "rescoring/docking_rescoring.wic", "rescoring/docking_rescoring_weekly.wic",
            "gromacs/setup.wic", "gromacs/npt.wic", "gromacs/stability.wic",
        ):
            if (cand := mm / rel).is_file():
                targets.append(cand)
    return [p for p in targets if legacy.peek_wic_dialect(p.read_text(encoding="utf-8"), str(p)) != "0.2.0"]


@pytest.mark.cwl_corpus
def test_legacy_corpus_gate(tmp_path: Path) -> None:
    """Compile and cwltool-validate image-workflows and standalone/MD mm-workflows through doors/legacy."""
    axle = checkouts_root()
    targets = _legacy_corpus_targets(axle)
    if not targets:
        pytest.skip("Sibling image-workflows / mm-workflows repos not checked out")
    search_dirs = [
        _REPO_ROOT / "cwl_adapters",
        axle / "image-workflows/cwl_adapters",
        axle / "image-workflows/workflows",
        axle / "biobb_adapters/biobb_adapters",
        axle / "mm-workflows/cwl_adapters",
        axle / "mm-workflows/examples",
    ]
    policy = legacy.InferencePolicy(
        insert_steps_automatically=True,
        format_rules=(
            ("edam:format_3881", "continue"), ("edam:format_3987", "continue"),
            ("edam:format_3878", "break"), ("edam:format_2033", "break"),
        ),
    )
    for wf in targets:
        res = driver.compile_workflow(
            wf, search_dirs=search_dirs, namespace_dirs={"gpu": [axle / "mm-workflows/gpu"]},
            legacy_policy=policy, out_dir=tmp_path / wf.stem,
        )
        assert res.ok and res.root_path is not None and res.artifact is not None, (wf.name, res.diagnostics)
        assert_no_proprietary_keys(res.artifact.files)
        validate_cwl(res.root_path)
