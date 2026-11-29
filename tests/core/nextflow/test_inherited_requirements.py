"""Inherited requirements run under Nextflow as they run under cwltool: a workflow's requirements have no Python
spelling, so no example folder holds them.

Each case is a batch of small workflows in one root workflow, run once under each runner, and the outputs are
compared by name and contents. The inherited `DockerRequirement` cases and `greeting_if` run their tools in
containers, so they are a batch of their own, in a test that needs Docker.
"""


from collections.abc import Iterable
from dataclasses import dataclass, field
import io
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from sophios.runtime.backends import recorded_outputs
from sophios.cwl.io import write_artifacts_to_disk
from sophios.nextflow.render import write_nextflow_artifacts

from ..helpers import ADAPTERS
from ..hermetic import cwl_tree
from .testkit import assert_succeeded, compiled_case, execute_nextflow, lowered_case


def _adapter(name: str) -> dict[str, Any]:
    """A tool of cwl_adapters; one with no base command has an empty one, which a case's tool otherwise defaults."""
    document: dict[str, Any] = yaml.safe_load((ADAPTERS / f"{name}.cwl").read_text("utf-8"))
    return {"baseCommand": [], **document}


@dataclass
class _Part:
    """One workflow of a batch: its steps, the tools they run, its inputs and their values, its outputs, and the
    requirements it writes on the batch's root."""

    steps: list[dict[str, Any]] = field(default_factory=list)
    tools: list[dict[str, Any]] = field(default_factory=list)
    inputs: dict[str, Any] = field(default_factory=dict)
    job: dict[str, Any] = field(default_factory=dict)
    outputs: dict[str, Any] = field(default_factory=dict)
    requirements: dict[str, Any] = field(default_factory=dict)


def _batch(parts: Iterable[_Part]) -> dict[str, Any]:
    """The parts as one case: one root workflow holding every part's steps, inputs and outputs."""
    whole = _Part()
    for part in parts:
        whole.steps += part.steps
        whole.tools += part.tools
        for mine, theirs in ((whole.inputs, part.inputs), (whole.job, part.job), (whole.outputs, part.outputs),
                             (whole.requirements, part.requirements)):
            mine.update(theirs)
    workflow = {"steps": whole.steps, "inputs": whole.inputs, "outputs": whole.outputs}
    return {"workflow": {**workflow, "requirements": whole.requirements} if whole.requirements else workflow,
            "tools": whole.tools, "job": whole.job}


def _source(name: str) -> dict[str, Any]:
    """A step input the tool does not declare, written as CWL's WorkflowStepInput: `!cwl {source: name}`."""
    return {"wic_raw_cwl": {"source": name}}


def _greet(step: str) -> dict[str, Any]:
    """A host tool that prints `SOPHIOS_GREETING`."""
    return {"id": step, "class": "CommandLineTool", "cwlVersion": "v1.2",
            "baseCommand": ["sh", "-c", 'printf %s "$SOPHIOS_GREETING"'], "stdout": "greeting.txt", "inputs": {},
            "outputs": {"out": {"type": "File", "outputBinding": {"glob": "greeting.txt"}}}}


def _environment() -> _Part:
    """An `EnvVarRequirement` on the root reaches a tool at the root; a nested step's own reaches its tool instead,
    being the innermost."""
    own = {"EnvVarRequirement": {"envDef": {"SOPHIOS_GREETING": "from the step"}}}
    nested = {"id": "nested.wic", "subtree": {"steps": [{"id": "inner", "requirements": own}],
                                              "outputs": {"out": {"type": "File", "outputSource": "inner/out"}}}}
    return _Part([{"id": "outer"}, nested], [_greet("outer"), _greet("inner")],
                 outputs={"outer_greeting": {"type": "File", "outputSource": "outer/out"},
                          "inner_greeting": {"type": "File", "outputSource": "nested.wic/out"}},
                 requirements={"EnvVarRequirement": {"envDef": {"SOPHIOS_GREETING": "from the root"}}})


def _contents(value: Any) -> Any:
    """What a runner-independent observer sees of an output: a file's text, a captured text, or null."""
    return Path(value["path"]).read_bytes().decode("utf-8") if isinstance(value, dict) else value


def _under_nextflow(case: dict[str, Any], directory: Path) -> dict[str, Any]:
    write_nextflow_artifacts(lowered_case(case)[0], directory)
    result = execute_nextflow(directory, timeout=300)
    assert_succeeded(result)
    return {name: _contents(value) for name, value in recorded_outputs(result.stdout)}


def _under_cwltool(case: dict[str, Any], directory: Path) -> dict[str, Any]:
    import cwltool.main

    artifact = cwl_tree(compiled_case(case))
    write_artifacts_to_disk(artifact, directory, output_targets=())
    jobs = directory / f"{artifact.name}_inputs.yml"
    jobs.write_text(json.dumps({**(yaml.safe_load(jobs.read_text("utf-8")) or {}), **case["job"]}), "utf-8")
    stdout, stderr = io.StringIO(), io.StringIO()
    code = cwltool.main.main(
        ["--quiet", "--outdir", str(directory / "out"), "--tmpdir-prefix", f"{directory}/tmp/",
         "--tmp-outdir-prefix", f"{directory}/tmp_out/", str(directory / f"{artifact.name}.cwl"), str(jobs)],
        stdout=stdout, stderr=stderr)
    assert code == 0, stderr.getvalue()
    # The CWL target writes each step's outputs too; the case declares the ones it keeps.
    return {name: _contents(value) for name, value in json.loads(stdout.getvalue()).items()
            if name in case["workflow"]["outputs"]}


def _alike(case: dict[str, Any], root: Path) -> None:
    """The case's outputs under Nextflow are its outputs under cwltool, each by name and contents."""
    nextflow, cwltool = _under_nextflow(case, root / "nextflow"), _under_cwltool(case, root / "cwltool")
    assert nextflow == cwltool, yaml.safe_dump(case, sort_keys=False)


@pytest.mark.nextflow
@pytest.mark.serial
@pytest.mark.needs_cwltool
def test_an_inherited_environment_runs_as_under_cwltool(tmp_path: Path) -> None:
    _alike(_batch([_environment()]), tmp_path)


def _docker_case(index: int, outside: str, tool: str) -> _Part:
    """A nested workflow whose `outside` section and whose tool's `tool` section each name a DockerRequirement: the
    tool's requirement wins over the workflow's hint, and the workflow's requirement over the tool's hint. The one
    that wins names Debian, whose name the tool prints; the other an image that does not exist."""
    images = dict.fromkeys((outside, tool), "sophios.invalid/never:1")
    images[tool if tool == "requirements" else outside] = "docker.io/library/debian:bookworm-slim"
    step = f"distro{index}"
    run = {"id": step, "class": "CommandLineTool", "cwlVersion": "v1.2",
           "baseCommand": ["sh", "-c", '. /etc/os-release && printf %s "$ID"'], "stdout": "distro.txt", "inputs": {},
           "outputs": {"out": {"type": "File", "outputBinding": {"glob": "distro.txt"}}},
           tool: {"DockerRequirement": {"dockerPull": images[tool]}}}
    nested = {"id": f"call{index}.wic", "subtree": {
        "steps": [{"id": step}], outside: {"DockerRequirement": {"dockerPull": images[outside]}},
        "outputs": {"out": {"type": "File", "outputSource": f"{step}/out"}}}}
    return _Part([nested], [run], outputs={f"distro{index}": {"type": "File", "outputSource": f"call{index}.wic/out"}})


def _greeting_if(index: int, show: bool) -> _Part:
    """The cookbook's `greeting_if` (docs/cookbook/greeting_if.wic): cat reads the greeting back only when `show`."""
    names = [f"touch{index}", f"append{index}", f"cat{index}"]
    steps: list[dict[str, Any]] = [
        {"id": names[0], "in": {"filename": {"wic_inline_input": "greeting.txt"}},
         "out": [{"file": {"wic_anchor": f"empty{index}"}}]},
        {"id": names[1], "in": {"file": {"wic_alias": f"empty{index}"}, "str": {"wic_inline_input": "Hello, Sophios"}},
         "out": [{"file": {"wic_anchor": f"greeting{index}"}}]},
        {"id": names[2], "when": "$(inputs.show)",
         "in": {"file": {"wic_alias": f"greeting{index}"}, "show": _source(f"show{index}")}},
    ]
    tools = [{**_adapter(tool), "id": name} for tool, name in zip(("touch", "append", "cat"), names)]
    return _Part(steps, tools, {f"show{index}": "boolean"}, {f"show{index}": show},
                 {f"read_back{index}": {"type": "string?", "outputSource": f"{names[2]}/output"}})


@pytest.mark.nextflow
@pytest.mark.docker
@pytest.mark.serial
@pytest.mark.needs_cwltool
def test_inherited_docker_requirements_and_greeting_if_run_as_under_cwltool(tmp_path: Path) -> None:
    _alike(_batch([_docker_case(0, "hints", "requirements"), _docker_case(1, "requirements", "hints"),
                   _greeting_if(0, True), _greeting_if(1, False)]), tmp_path)
