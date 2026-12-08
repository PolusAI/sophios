"""Shared test helpers for directory fixtures, CLI execution, local runs, and 0.2.0 Python SDK workflows."""
from collections.abc import Callable, Iterable, Mapping
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import ModuleType
from typing import Any, Final
from urllib.parse import unquote, urlsplit

import pytest
import yaml

import sophios
from sophios.api.python import Step, Tool, Workflow, types
from sophios.api.python.legacy import (
    CommandLineTool,
    Input as LegacyInput,
    Inputs as LegacyInputs,
    Output as LegacyOutput,
    Outputs as LegacyOutputs,
    cwl,
)
from sophios.main import main
from sophios.runtime import preflight
from sophios.runtime._bundle import lower_for_runtime, write_cwl_bundle

REPO_ROOT: Final = Path(__file__).resolve().parents[2]
ADAPTERS: Final = REPO_ROOT / "cwl_adapters"
HELLOWORLD: Final = REPO_ROOT / "docs" / "tutorials" / "helloworld.wic"
EACH_RUNNER: Final = pytest.mark.parametrize("runner", ["cwltool", "toil-cwl-runner"])


def write_tree(root: Path, files: Mapping[str, str]) -> Path:
    """Write each `relative path: text` entry under `root`, creating parent directories, and return `root`."""
    for relative, text in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return root


def import_python_file(name: str, path: Path) -> ModuleType:
    """Import and execute the Python file at `path` under module name `name`."""
    spec = importlib.util.spec_from_file_location(name, path.absolute())
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def search_config(path: Path, cwl: Iterable[Path | str], wic: Iterable[Path | str] = (), **extra: Any) -> Path:
    """Write a `sophios.toml` config naming CWL and `.wic` search paths and return its path."""
    target = path / "sophios.toml" if path.is_dir() or path.suffix != ".toml" else path
    lines: list[str] = []
    if "renaming_conventions" in extra:
        pairs = ", ".join(json.dumps(list(pair)) for pair in extra["renaming_conventions"])
        lines.append(f"renaming_conventions = [{pairs}]")
    lines.append("[search_paths_cwl]")
    lines.append(f"global = {json.dumps([str(p) for p in cwl])}")
    lines.append("[search_paths_wic]")
    lines.append(f"global = {json.dumps([str(p) for p in wic])}")
    if "inference_rules" in extra:
        lines.append("[inference_rules]")
        for key, value in extra["inference_rules"].items():
            lines.append(f"{json.dumps(str(key))} = {json.dumps(str(value))}")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def run_cli(monkeypatch: pytest.MonkeyPatch, *argv: str | Path) -> int | str | None:
    """Run the `sophios` CLI in-process and return its exit code (or `None` on normal return)."""
    monkeypatch.setattr(sys, "argv", ["sophios", *map(str, argv)])
    try:
        main()
    except SystemExit as exit_:
        return exit_.code
    return None


def adapter_step(tool: str, name: str | None = None, **values: Any) -> Step:
    """Create a 0.2.0 `Step` wrapping shipped `cwl_adapters/<tool>.cwl` with `values` bound on its inputs."""
    loaded = Tool.load(ADAPTERS / f"{tool}.cwl")
    return Step(loaded(**values), name=name or tool)


def echo_workflow(name: str = "wf") -> Workflow:
    """Return a single-step `Workflow` running shipped `echo.cwl`."""
    return Workflow(name, steps=[adapter_step("echo", message="hello")])


def live_workflow_wic(
    directory: Path,
    name: str,
    cwl_tool: str = "touch",
    config: Any = None,
) -> Path:
    """Write a legacy `.wic` workflow with `touch` and a `cwl_subinterpreter` real-time analysis declaration."""
    cfg = config if config is not None else {"in": {"filename": "again.txt"}}
    lines = [
        "steps:",
        "  - id: touch",
        "    in:",
        "      filename: !ii empty.txt",
        "  - id: cwl_subinterpreter",
        "    in:",
        "      file_pattern: !ii empty.txt",
        f"      cwl_tool: !ii {json.dumps(cwl_tool)}",
        "      max_times: !ii 2",
        f"      config: !ii {json.dumps(cfg)}",
    ]
    wic_path = directory / f"{name}.wic"
    wic_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return wic_path


def no_preflight(monkeypatch: pytest.MonkeyPatch) -> list[list[Path]]:
    """Replace container-engine preflight pulls with a recorder of the documents requested."""
    prepared: list[list[Path]] = []
    ready = preflight.ready

    def recorder(documents: Iterable[Path], *run_and_jobs: Any, pulling: bool = True, **kwargs: Any) -> None:
        if pulling:
            prepared.append(list(documents))
        else:
            ready(list(documents), *run_and_jobs, pulling=False, **kwargs)

    monkeypatch.setattr(preflight, "ready", recorder)
    return prepared


def python_process(*argv: str | Path, check: bool = False, **options: Any) -> subprocess.CompletedProcess[str]:
    """Run `python <argv>` in a subprocess that imports the `sophios` checkout under test."""
    package = str(Path(sophios.__file__).resolve().parents[1])
    path = os.pathsep.join(filter(None, (package, os.environ.get("PYTHONPATH"))))
    return subprocess.run(
        [sys.executable, *map(str, argv)],
        env={**os.environ, "PYTHONPATH": path},
        text=True,
        check=check,
        **options,
    )


def run_local_process(workflow: Path, *flags: str, **options: Any) -> subprocess.CompletedProcess[str]:
    """Run `sophios --run_local` on `workflow` in a fresh subprocess."""
    return python_process(
        "-m",
        "sophios.main",
        "--yaml",
        workflow,
        "--run_local",
        "--ignore_docker_install",
        "--ignore_docker_processes",
        *flags,
        **options,
    )


def tree(path: Path) -> Any:
    """Read a file's UTF-8 text (or SHA-256 hex digest) or a directory's relative-file mapping."""
    if path.is_dir():
        return {str(item.relative_to(path)): tree(item) for item in sorted(path.rglob("*")) if item.is_file()}
    data = path.read_bytes()
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return hashlib.sha256(data).hexdigest()


def observed(value: Any) -> Any:
    """Project a CWL runner output object to `(class, basename, contents)` independent of host temp paths."""
    if isinstance(value, list):
        return [observed(item) for item in value]
    if not isinstance(value, dict):
        return value
    path = Path(value["path"] if "path" in value else unquote(urlsplit(value["location"]).path))
    return {"class": value["class"], "basename": value.get("basename", path.name), "contents": tree(path)}


def files_beside(directory: Path) -> dict[str, Any]:
    """Return `{name: tree(path)}` for every immediate entry in `directory`."""
    return {path.name: tree(path) for path in directory.iterdir()}


def cwltool_run(
    cwltool_main: Callable[..., int],
    workflow: Workflow,
    directory: Path,
    inputs: Mapping[str, Any] | None = None,
) -> tuple[int, str, str]:
    """Compile `workflow` to CWL in `directory` and invoke `cwltool_main` in-process."""
    lowered = lower_for_runtime(
        workflow.to_kernel(),
        target="cwl",
        inputs=inputs,
        root_dir=directory,
        resolve_relative=True,
    )
    document = write_cwl_bundle(lowered, directory)
    job = directory / f"{document.stem}_inputs.yml"
    stdout = io.StringIO()
    stderr = io.StringIO()
    code = cwltool_main(
        [
            "--quiet",
            "--leave-outputs",
            "--leave-tmpdir",
            "--tmpdir-prefix",
            f"{directory}/tmp/",
            "--tmp-outdir-prefix",
            f"{directory}/tmp_out/",
            str(document),
            str(job),
        ],
        stdout=stdout,
        stderr=stderr,
    )
    return code, stdout.getvalue(), stderr.getvalue()


def cwltool_outputs(
    cwltool_main: Callable[..., int],
    workflow: Workflow,
    directory: Path,
    inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the parsed JSON output dictionary of a successful `cwltool_run`."""
    code, outputs, messages = cwltool_run(cwltool_main, workflow, directory, inputs=inputs)
    assert code == 0, messages
    return dict(json.loads(outputs))


def autoseg(
    plate: str,
    folder: str | list[str],
    models: str,
    on_workflow: bool,
    gpu: bool = True,
) -> tuple[Workflow, dict[str, Any]]:
    """Build the segmentation workflow shape (container, writable output dir, staged `./models`, optional GPU/scatter)."""
    in_ports = LegacyInputs(
        input=LegacyInput(cwl.directory, flag="--inpDir", position=1),
        output=LegacyInput(cwl.directory, flag="--outDir", position=2),
        model=LegacyInput(cwl.directory),
    )
    out_ports = LegacyOutputs(output=LegacyOutput(cwl.directory, glob="$(inputs.output.basename)"))
    clt = (
        CommandLineTool("ichnaea_segmentation", in_ports, out_ports)
        .docker("vjaganat90/ichnaea-segmentation-plugin:devn")
        .stage(in_ports.output, writable=True)
        .stage(in_ports.model, entryname="models")
        .resources(cores=4, ram=64000)
    )
    if gpu:
        clt = clt.gpu(cuda_version_min="12.6", compute_capability="3.0", device_count_min=1)
    tool = Tool.from_clt(clt)

    del on_workflow
    if isinstance(folder, list):
        inp = types.Inputs(
            input=types.Dir(),
            output=types.List(types.Dir()),
            model=types.Dir(),
        )
        job: dict[str, Any] = {"input": plate, "output": folder, "model": models}
        mapped = Step.map(
            inp.output,
            lambda item: Step(tool(input=inp.input, output=item, model=inp.model), name="autoseg"),
            name="autoseg_map",
        )
        wf = Workflow(
            "autoseg",
            inputs=inp,
            steps=[mapped],
            outputs=types.Outputs(segmentation=mapped.outputs.output),
        )
    else:
        inp = types.Inputs(
            input=types.Dir(),
            output=types.Dir(),
            model=types.Dir(),
        )
        job = {"input": plate, "output": folder, "model": models}
        step = Step(tool(input=inp.input, output=inp.output, model=inp.model), name="autoseg")
        wf = Workflow(
            "autoseg",
            inputs=inp,
            steps=[step],
            outputs=types.Outputs(segmentation=step.outputs.output),
        )
    return wf, job
