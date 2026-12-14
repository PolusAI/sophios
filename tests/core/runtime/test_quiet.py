"""`--quiet` and `Cwltool(quiet=...)` hide cwltool's log without mutating compiled CWL or hiding step failures."""
from collections.abc import Iterator
from pathlib import Path
import shlex
import shutil
from typing import Any, Final

import pytest
from ruamel.yaml import YAML

from sophios.api.python import Outputs, Step, Tool, Workflow
from sophios.runners import build
from sophios.runtime import local
from sophios.runtime._bundle import inline_cwl_artifact, lower_for_runtime

from ..cases import DATA
from ..helpers import EACH_RUNNER, no_preflight, run_cli, run_local_process, search_config

ADDRESSES: Final = ("say", "local", "inline", "pair~say", "pair~local", "own")


@pytest.fixture(name="project")
def _project(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "project"
    shutil.copytree(DATA / "quiet", root)
    search_config(root / "sophios.toml", [root / "tools"], [root])
    no_preflight(monkeypatch)
    monkeypatch.chdir(root)
    return root


def _tools(document: dict[str, Any], address: str = "") -> Iterator[tuple[str, dict[str, Any]]]:
    steps = document["steps"]
    items = (
        [(str(sid), sdoc) for sid, sdoc in steps.items()]
        if isinstance(steps, dict)
        else [(str(sdoc["id"]), sdoc) for sdoc in steps]
    )
    for step_id, step in items:
        step_address = f"{address}~{step_id}" if address else step_id
        if step["run"]["class"] == "Workflow":
            yield from _tools(step["run"], step_address)
        else:
            yield step_address, step["run"]


def _read(path: Path) -> dict[str, Any]:
    loaded = YAML(typ="safe").load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


@pytest.mark.fast
@EACH_RUNNER
def test_quiet_changes_only_what_cwltool_is_told(project: Path, monkeypatch: pytest.MonkeyPatch, runner: str) -> None:
    """`--quiet` / `quiet=` adds `--quiet` only to `cwltool` and leaves compiled CWL tools and streams unchanged."""
    commands: list[str] = []
    monkeypatch.setattr(local, "generate_run_script", commands.append)
    say = Step("say", Tool.load(project / "tools" / "say.cwl"))
    own = Step("own", Tool.load(project / "tools" / "own.cwl"))
    inline = Step("inline", Tool.load(project / "local" / "local.cwl"))
    for quiet in (True, False):
        flags = ["--quiet"] if quiet else []
        for mode, base in (("--generate_cwl_workflow", "compiled"), ("--generate_run_script", "run")):
            assert (
                run_cli(
                    monkeypatch,
                    "--yaml",
                    "w.wic",
                    mode,
                    *flags,
                    "--cwl_runner",
                    runner,
                    "--basepath",
                    f"{base}_{quiet}",
                )
                is None
            )
        workflow = Workflow("w", steps=[say, own, inline], outputs=Outputs())
        workflow.run(basepath=f"py_{quiet}", runner=build("cwl", runner, (), quiet=quiet), generate_run_script=True)
        inlined_doc, _ = inline_cwl_artifact(lower_for_runtime(workflow.to_kernel(), target="cwl").artifact)
        assert _read(project / f"py_{quiet}" / "w.cwl") == inlined_doc
        assert {address: tool.get("stdout") for address, tool in _tools(_read(project / f"py_{quiet}" / "w.cwl"))} == {
            "say": None,
            "own": "own.txt",
            "inline": None,
        }
    trees = {
        base: {address: _read(project / base / f"w~{address}.cwl") for address in ADDRESSES}
        for base in ("compiled_True", "compiled_False", "run_True", "run_False")
    }
    assert all(tree == trees["compiled_False"] for tree in trees.values())
    assert {address: tool.get("stdout") for address, tool in trees["compiled_False"].items()} == {
        "say": None,
        "local": None,
        "inline": None,
        "pair~say": None,
        "pair~local": None,
        "own": "own.txt",
    }
    assert not any("stderr" in tool for tool in trees["compiled_False"].values())
    assert len(commands) == 4
    for cmdline, quiet in zip(commands, (True, True, False, False)):
        words = shlex.split(cmdline)
        assert ("--quiet" in words) is (quiet and runner == "cwltool") and "--log-dir" not in words


@pytest.mark.needs_cwltool
def test_a_quiet_run_prints_each_steps_messages_and_keeps_the_files_it_names(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A quiet run prints step stderr and reports failed step names, preserving files written directly by a tool."""
    monkeypatch.chdir(tmp_path)
    ran = run_local_process(DATA / "quiet" / "fail.wic", "--quiet", capture_output=True)
    assert ran.returncode != 0
    assert "boom err\n" in ran.stderr
    assert "Failure! step '" in ran.stderr and "exited with status 3." in ran.stderr

    ran = run_local_process(DATA / "quiet" / "probe.wic", "--quiet", "--basepath", "probe", capture_output=True)
    assert ran.returncode == 0, ran.stdout + ran.stderr
    (output,) = Path("probe").glob("outdir_*/**/system.pdb")
    assert output.read_text(encoding="utf-8") == "ATOM 1\n"
