"""Shared builders for the Nextflow suites: thin, removing repetition, never behavior."""

import copy
import subprocess
from typing import Any

from sophios.compiler import CompileSettings
from sophios.targets import compile_source
from sophios.ir.artifacts import CompilationResult
from sophios.ir.policy import RunPolicy
from sophios.lang.aliases import Yaml
from sophios.wic_types import StepId, Tool

from ..hermetic import bundle
from ..synthetic_tools import SYNTHETIC_NS


def tool(
    name: str,
    *,
    inputs: Yaml | None = None,
    outputs: Yaml | None = None,
    **extra: Any,
) -> Yaml:
    """Return a compact CommandLineTool dictionary."""
    return {
        "id": name,
        "class": "CommandLineTool",
        "cwlVersion": "v1.2",
        "baseCommand": name,
        "inputs": inputs or {},
        "outputs": outputs or {},
        **extra,
    }


def _case_document(data: Yaml) -> tuple[Yaml, list[Yaml]]:
    """A case as a Sophios document, and the tool each of its steps runs, in step order.

    `{tool, out, job}` is the tool as a workflow's only step, each input wired from a same-named workflow input
    and each of `out` a same-named workflow output; `{workflow, tools, job}` is a
    document and its steps' tools. A `tool` without an `id` is named `make`. Each tool takes tool()'s value only
    for a key it leaves out.
    """
    if "tool" in data:
        run = {"id": "make", **data["tool"]}
        run = {**tool(run["id"]), **run}
        name = run["id"]
        document = {
            "inputs": {port: {"type": definition["type"]} for port, definition in run["inputs"].items()},
            "outputs": {port: {"type": run["outputs"][port]["type"], "outputSource": f"{name}/{port}"}
                        for port in data.get("out", ())},
            "steps": [{"id": name, "in": {port: port for port in run["inputs"]}}],
        }
        return document, [run]
    return data["workflow"], [{**tool(run["id"]), **run} for run in data.get("tools", [])]


def compiled_case(data: Yaml, policy: RunPolicy = RunPolicy()) -> CompilationResult:
    """A case compiled through `compile_source`, against a registry of its tools, as `hermetic` compiles a document.

    Each tool is registered under its `id`, as the file door registers a tool by its stem, and a step runs the tool
    its id names. A step holding a `subtree` calls that nested workflow, as `hermetic.subworkflow_step` writes it.
    """
    document, tools = _case_document(data)
    registry = {StepId(run["id"], SYNTHETIC_NS): Tool(f"{run['id']}.cwl", copy.deepcopy(run)) for run in tools}
    return compile_source(bundle(document, "wf", registry), CompileSettings(policy=policy))


def assert_succeeded(result: "subprocess.CompletedProcess[str]") -> None:
    """Fail with the process's whole output unless it exited 0."""
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
