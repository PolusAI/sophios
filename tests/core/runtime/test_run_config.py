"""One `RunConfig` for local runs, sites, and compute services, validated uniformly by `runners.read_config`."""
from collections.abc import Callable
from dataclasses import FrozenInstanceError, fields
import inspect
from pathlib import Path
import sys
from typing import Any, Final

from hypothesis import given, strategies as st
from jsonschema import Draft202012Validator
import pytest

from sophios import compute, runners, sites
import sophios.api.python as api
from sophios.diagnostics import SophiosError
from sophios.runners import RunConfig, SlurmSettings
from sophios.runtime import preflight

from ..budgets import FAST
from ..cases import cases
from ..helpers import echo_workflow


@pytest.mark.fast
def test_one_run_config_serves_every_place_and_says_only_what_its_setters_set() -> None:
    """`RunConfig` and `SlurmSettings` are identical across `compute` and `runners`, while `api.python` stays pure."""
    assert compute.RunConfig is runners.RunConfig
    assert compute.SlurmSettings is runners.SlurmSettings
    assert set(api.__all__) == {
        "Inputs", "Needs", "Outputs", "Runtime", "Stage", "StageData", "StageText",
        "Step", "Tool", "Workflow", "glob", "path", "read", "stderr", "stdout", "task",
    }
    public = {name for name in dir(RunConfig) if not name.startswith("_")}
    assert public == {"relative_to", "slurm_settings", "log_level", "watch", "policy"}
    assert list(inspect.signature(RunConfig).parameters) == ["workflow_out_dir"]
    config = RunConfig("results")
    assert config.relative_to("/lab").slurm_settings(SlurmSettings()).log_level("INFO") is config
    assert config.policy(runners.RunPolicy()) is config
    assert [(field.name, field.default) for field in fields(SlurmSettings)] == [
        (name, None) for name in ("partition", "time", "memory", "steps_partition", "steps_time", "gpu_partition")
    ]
    with pytest.raises(TypeError):
        SlurmSettings("normal")  # type: ignore[call-arg]
    with pytest.raises(FrozenInstanceError):
        SlurmSettings().time = "1:00:00"  # type: ignore[misc]


def _local(config: RunConfig) -> list[str]:
    try:
        echo_workflow().check(config=config)
    except ValueError as refused:
        return str(refused).splitlines()
    return []


def _compute(config: RunConfig) -> list[str]:
    try:
        compute.request_for("r1", {"class": "Workflow", "cwlVersion": "v1.2"}, {}, config)
    except compute.RequestRefused as refused:
        return list(refused.messages)
    return []


def _site(config: RunConfig) -> list[str]:
    if sys.platform == "win32":
        pytest.skip("a site's paths are POSIX, so Sophios makes none on Windows itself")
    try:
        sites.Machine("ssh://pairs", runs="/runs", bin="/bin").check(echo_workflow(), config)
    except ValueError as refused:
        return str(refused).splitlines()
    except SophiosError as unreachable:
        assert "sophios-no-such-ssh" in str(unreachable), unreachable
    return []


DOORS: Final[dict[str, tuple[bool, Callable[[RunConfig], list[str]]]]] = {
    "local": (False, _local),
    "site": (True, _site),
    "compute": (True, _compute),
}


@pytest.mark.fast
@pytest.mark.skipif(sys.platform == "win32", reason="the pairs' folders are POSIX paths")
@pytest.mark.parametrize("door", list(DOORS))
@pytest.mark.parametrize(
    "case",
    cases("run-config-pairs.yaml", "folder", "relative_to", "refused", "remote_only", "site_refused"),
)
def test_every_door_refuses_the_pairs_of_folder_and_relative_to_the_rules_refuse(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    door: str,
    case: dict[str, Any],
) -> None:
    """Every execution door enforces identical `workflow_out_dir` / `relative_to` pairing rules."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(preflight, "ready", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(sites._ssh, "_transport", lambda url: ["sophios-no-such-ssh"])
    remote, refusal = DOORS[door]
    config = RunConfig(case["folder"])
    if case["relative_to"] is not None:
        config.relative_to(case["relative_to"])
    refused = case["refused"] if remote or not case.get("remote_only", False) else []
    assert refusal(config) == [*refused, *(case.get("site_refused", []) if door == "site" else [])]


@pytest.mark.fast
@pytest.mark.parametrize("door", list(DOORS))
def test_every_door_refuses_a_config_that_is_not_a_run_config(door: str) -> None:
    """Passing a bare folder string instead of `RunConfig(...)` raises a clear `ValueError` at every door."""
    folder: Any = "results"
    assert DOORS[door][1](folder) == ["config='results' is not a RunConfig: make one, as RunConfig('results')"]


_SPELLINGS: Final = st.none() | st.lists(
    st.sampled_from(["/", "file:", "FILE:", "//", "lab", ".", "~", "$HOME", ":", "C:", " "]),
    max_size=4,
).map("".join)


@pytest.mark.fast
@FAST
@given(_SPELLINGS, _SPELLINGS)
def test_the_pair_rules_the_vendored_schema_also_holds_refuse_exactly_what_it_refuses(
    folder: str | None,
    relative_to: str | None,
) -> None:
    """`runners.read_config` agrees with the vendored compute-service JSON Schema on `basepath`/`workflowOutDir`."""
    config = RunConfig(folder) if relative_to is None else RunConfig(folder).relative_to(relative_to)
    ours = [
        line
        for line in runners.read_config(config, local=False).problems
        if "is given with no outputs folder" in line or "is not an absolute path" in line
    ]
    sent = {"workflowOutDir": folder, "basepath": relative_to}
    request = {
        "id": "r1",
        "workflow": {"class": "Workflow", "cwlVersion": "v1.2"},
        "inputs": {},
        **{field: value for field, value in sent.items() if value is not None},
    }
    assert len(ours) == len(list(Draft202012Validator(compute.SCHEMA).iter_errors(request))), (ours, request)
