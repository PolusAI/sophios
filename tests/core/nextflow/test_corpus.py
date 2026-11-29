"""The corpus workflows the Nextflow target runs, run under Nextflow with Docker as a user runs them. Only
`.github/workflows/run_workflows.yml` collects these, on a push, with mm-workflows and image-workflows alongside."""
import json
from pathlib import Path
from typing import Any

import pytest

import sophios.plugins

from ..helpers import REPO_ROOT, python_process, python_workflow, search_config
from ..test_setup import corpus_config

CHECKOUTS = REPO_ROOT.parent

# Every standalone workflow of image-workflows, and the standalone mm-workflows ones the target compiles.
WORKFLOWS = [
    "image-workflows/workflows/bbbc.wic",
    "image-workflows/workflows/bbbc.py",
    "image-workflows/workflows/bbbc_sub.py",
    "mm-workflows/examples/docking/molgan.wic",
    "mm-workflows/examples/docking/load_trained_molgan.wic",
]


def _run(source: Path, basepath: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The outputs of one corpus workflow run under Nextflow, from the command line or the Python API."""
    cfg = corpus_config()
    if source.suffix == ".wic":
        search_config(
            basepath.parent / "sophios.toml",
            cfg["search_paths_cwl"].get("global", []),
            cfg["search_paths_wic"].get("global", []),
            inference_rules=cfg.get("inference_rules", {}),
            renaming_conventions=cfg.get("renaming_conventions", []),
        )
        result = python_process("-m", "sophios.main", "--yaml", source, "--target", "nextflow", "--run_local",
                                "--basepath", basepath, cwd=basepath.parent, capture_output=True, timeout=3600)
        assert result.returncode == 0, f"stdout:\n{result.stdout[-6000:]}\nstderr:\n{result.stderr[-6000:]}"
        return json.loads((basepath / f"output_{source.stem}.json").read_text(encoding="utf-8"))
    # A Python workflow names its tools relative to its repository, as run_workflows.yml compiles it.
    tools = sophios.plugins.get_tools_cwl(cfg)
    monkeypatch.chdir(source.parents[1])
    ran = python_workflow(source, tools).run(target="nextflow", tool_registry=tools, basepath=str(basepath))
    assert ran is not None and ran.outputs is not None
    return ran.outputs


def _paths(value: Any) -> list[dict[str, str]]:
    """Each File or Directory an output names, at any depth; a null or a value names none."""
    if isinstance(value, list):
        return [item for element in value for item in _paths(element)]
    if isinstance(value, dict):
        return [value]
    return []


@pytest.mark.nextflow
@pytest.mark.docker
@pytest.mark.nextflow_corpus
@pytest.mark.parametrize("workflow", WORKFLOWS)
def test_a_corpus_workflow_runs_under_nextflow(workflow: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The run succeeds, every file an output names exists, and every directory it names holds something."""
    outputs = _run(CHECKOUTS / workflow, tmp_path / "pipeline", monkeypatch)
    for name, value in outputs.items():
        paths = _paths(value)
        assert all(Path(path["path"]).exists() for path in paths), f"{name}: {paths}"
        assert all(any(Path(path["path"]).iterdir()) for path in paths if path["class"] == "Directory"), \
            f"{name} holds an empty folder: {paths}"
