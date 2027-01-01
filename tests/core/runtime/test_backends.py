"""What each backend gives a run: the runner's command line, and what it reads back from the runner."""
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Final
from unittest import mock

from hypothesis import example, given, strategies as st
import pytest
from ruamel.yaml import YAML

from sophios import driver
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow, read, types
from sophios.diagnostics import Code, Diagnostic, Severity, SophiosError
from sophios.runners import RUNNERS, Cwltool, Nextflow, PolicyAnswer, Runner, RunPolicy, RunSettings, Toil, answer_policy, build
from sophios.runtime import backends, local, preflight, setup
from sophios.runtime._bundle import PreparedLowered, lower_for_runtime
from sophios.runtime.backends import RunRequest
from sophios.runtime.status import WorkflowRunError

from ..budgets import budget
from ..cases import DATA
from ..helpers import echo_workflow, write_tree


class _Frozen(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> "_Frozen":
        del tz
        return cls(2026, 10, 9, 12, 2, 16)


_PASSTHROUGH: dict[str, list[tuple[tuple[str, ...], str, Any]]] = {
    "cwltool": [
        (("--parallel",), "parallel", True),
        (("--timestamps",), "timestamps", True),
        (("--no-read-only",), "no_read_only", True),
    ],
    "toil-cwl-runner": [
        (("--maxCores", "2"), "maxCores", 2),
        (("--retryCount", "3"), "retryCount", 3),
        (("--logLevel", "DEBUG"), "logLevel", "DEBUG"),
        (("--clean", "always"), "clean", "always"),
        (("--batchSystem", "slurm"), "batchSystem", "slurm"),
        (("--batchSystem=slurm",), "batchSystem", "slurm"),
    ],
}
_DEFAULTS: dict[str, Any] = {
    "outdir": "",
    "cache_dir": "",
    "quiet": True,
    "provenance": True,
    "keep_going": False,
    "container_engine": "docker",
    "documents": None,
}
_PATHS = st.builds(
    lambda root, parts: str(Path(root, *parts)),
    st.sampled_from(["", "/tmp"]),
    st.lists(st.from_regex("[a-z_]{1,6}", fullmatch=True), min_size=1, max_size=2),
)
_REQUESTS = st.tuples(
    st.from_regex("[A-Za-z0-9_][A-Za-z0-9_.-]{0,11}", fullmatch=True),
    _PATHS,
    st.sampled_from(sorted(_PASSTHROUGH)).flatmap(
        lambda runner: st.tuples(st.just(runner), st.lists(st.sampled_from(_PASSTHROUGH[runner]), unique=True))
    ),
    st.fixed_dictionaries(
        {},
        optional={
            "outdir": st.one_of(st.just(""), _PATHS),
            "cache_dir": st.one_of(st.just(""), _PATHS),
            "quiet": st.booleans(),
            "provenance": st.booleans(),
            "keep_going": st.booleans(),
            "container_engine": st.sampled_from(["docker", "singularity", "podman", "udocker"]),
            "documents": st.lists(_PATHS, min_size=1, max_size=2).map(tuple),
            "env": st.dictionaries(
                st.sampled_from(["SOPHIOS_TEST_KEPT", "SOPHIOS_TEST_ADDED"]),
                st.text("ab", max_size=2),
            ),
        },
    ),
)


@pytest.mark.fast
@pytest.mark.needs_cwltool
@budget(50)
@given(_REQUESTS)
@example(("wf", "exec", ("cwltool", []), {"outdir": "workflow_output"}))
@example(("wf", "exec", ("toil-cwl-runner", []), {"outdir": "workflow_output"}))
@example(("bbbc", "base", ("cwltool", []), {}))
@example(("bbbc", "base", ("toil-cwl-runner", []), {}))
@example(("wf", "base", ("cwltool", []), {"quiet": False, "cache_dir": "cache"}))
@example(("wf", "base", ("toil-cwl-runner", [(("--batchSystem", "slurm"), "batchSystem", "slurm")]), {}))
@example(("wf", "base", ("toil-cwl-runner", [(("--batchSystem=slurm",), "batchSystem", "slurm")]), {}))
@example(("wf", "base", ("cwltool", []), {"env": {"SOPHIOS_TEST_KEPT": "new"}, "container_engine": "podman"}))
@example(("wf", "base", ("toil-cwl-runner", []), {"container_engine": "singularity"}))
def test_each_cwl_runner_reads_its_command_line_as_the_request_says(
    drawn: tuple[str, str, tuple[str, list[Any]], dict[str, Any]],
) -> None:
    """`local.launch` builds CLI arguments that `cwltool` and `toil-cwl-runner` parsers accept accurately."""
    name, basepath, (runner, passthrough), fields = drawn
    asked = _DEFAULTS | fields
    arguments = tuple(argument for given, _, _ in passthrough for argument in given)
    with mock.patch.object(local, "datetime", _Frozen), mock.patch.dict(
        os.environ, {"SOPHIOS_TEST_KEPT": "kept", "SOPHIOS_TEST_ELSE": "else"}
    ):
        settings = {key: fields[key]
                    for key in ("container_engine", "provenance", "cache_dir", "quiet", "keep_going") if key in fields}
        run = RunSettings(build("cwl", runner, arguments, **settings), fields.get("outdir", ""))
        request = RunRequest(name, Path(basepath), run, fields.get("documents"), fields.get("env", {}))
        launch = local.launch(request, backends.backend(run.runner))
        assert launch.env == {**os.environ, **fields.get("env", {})}
    argv = list(launch.argv)
    import cwltool.argparser
    from toil.cwl.cwltoil import get_options

    read = {"cwltool": cwltool.argparser.arg_parser().parse_args, "toil-cwl-runner": get_options}[runner](argv[1:])
    base = str(Path(basepath).resolve())
    is_cwltool = runner == "cwltool"
    assert argv.count("--outdir") == 1
    assert read.outdir == (
        str(Path(asked["outdir"]).resolve())
        if asked["outdir"]
        else f"{base}/outdir_{'cwltool' if is_cwltool else 'toil'}_{name}_2026_10_09_12.02.16"
    )
    assert read.quiet is (is_cwltool and asked["quiet"])
    if is_cwltool:
        assert read.on_error == ("continue" if asked["keep_going"] else "stop")
    elif asked["keep_going"]:
        assert read.stop_on_first_failure is False
    assert getattr(read, "pull_image", True) is not is_cwltool
    assert (read.cachedir or None) == (
        str(Path(asked["cache_dir"]).absolute()) if is_cwltool and asked["cache_dir"] else None)
    assert read.provenance == (
        f"{base}/provenance/{name}" if asked["provenance"] and "slurm" not in arguments else None)
    docker = read.user_space_docker_cmd or ("podman" if read.podman else "docker")
    assert (read.singularity, "singularity" if read.singularity else docker) == (
        asked["container_engine"] == "singularity",
        asked["container_engine"],
    )
    documents = [read.workflow, *read.job_order] if is_cwltool else [read.cwltool, *read.cwljob]
    assert documents == list(asked["documents"] or [f"{base}/{name}.cwl", f"{base}/{name}_inputs.yml"])
    assert [getattr(read, option) for _, option, _ in passthrough] == [value for _, _, value in passthrough]
    expected_clean = next((val for _, opt, val in passthrough if opt == "clean"), "onSuccess")
    assert ((read.write_summary,) if is_cwltool else (read.jobStore, read.clean)) == (
        (f"{base}/output_{name}.json",) if is_cwltool else (f"file:{base}/jobStore_{name}", expected_clean)
    )


@pytest.mark.fast
@pytest.mark.needs_cwltool
def test_local_toil_clean_on_success_restart_and_overlap(tmp_path: Path) -> None:
    """Local Toil defaults live runs to `--clean onSuccess` (`always` for `run.sh`) and lets Toil guard jobStore."""
    backend = backends.ToilBackend()
    base = tmp_path / "unit_base"
    live_argv = backend.launch(RunRequest("wf", base, RunSettings(Toil()))).argv
    assert live_argv[live_argv.index("--clean") + 1] == "onSuccess"
    sh_argv = backend.launch(RunRequest("wf", base, RunSettings(Toil(), script_only=True))).argv
    assert sh_argv[sh_argv.index("--clean") + 1] == "always"

    if shutil.which("toil-cwl-runner") is None:
        return
    gate = tmp_path / "gate.txt"
    t = Tool(
        "gated",
        outputs=Outputs(out=read("out.txt")),
        interp="python3",
        script=(
            f"from pathlib import Path; import sys\n"
            f"if not Path({str(gate)!r}).exists(): sys.exit(2)\n"
            "Path('out.txt').write_text('ok', encoding='utf-8')\n"
        ),
    )
    s = Step("g", t)
    wf = Workflow("restart_wf", steps=[s], outputs=Outputs(out=s.out))
    run_base = tmp_path / "toil_base"
    js = run_base / "jobStore_restart_wf"

    # 1. Failed live run keeps jobStore_<wf>; fresh run refuses while it exists; --restart succeeds and cleans it.
    with pytest.raises(WorkflowRunError):
        wf.run(runner=Toil(provenance=False), basepath=run_base)
    assert js.is_dir() and not wf.check(runner=Toil(provenance=False), basepath=run_base)
    with pytest.raises(WorkflowRunError):
        wf.run(runner=Toil(provenance=False), basepath=run_base)
    gate.write_text("go", encoding="utf-8")
    res = wf.run(runner=Toil("--restart", provenance=False), basepath=run_base)
    assert res.exit_code == 0 and res.outputs == {"out": "ok"} and not js.exists()

    # 2. run.sh (--clean always) cleans on failure so fixing the cause and rerunning run.sh passes.
    gate.unlink()
    sh_base = tmp_path / "toil_sh_base"
    wf.run(runner=Toil(provenance=False), basepath=sh_base, script_only=True)
    r_fail = subprocess.run(["bash", str(sh_base / "run.sh")], capture_output=True, text=True, check=False)
    assert r_fail.returncode != 0
    assert not (sh_base / "jobStore_restart_wf").exists()
    gate.write_text("go", encoding="utf-8")
    r_ok = subprocess.run(["bash", str(sh_base / "run.sh")], capture_output=True, text=True, check=False)
    assert r_ok.returncode == 0, r_ok.stderr

    # 3. Overlapping run.sh during a live run is refused by Toil without disturbing the live run.
    slow_t = Tool(
        "slow",
        outputs=Outputs(out=read("out.txt")),
        interp="python3",
        script="from pathlib import Path; import time\ntime.sleep(1.5)\nPath('out.txt').write_text('ok', encoding='utf-8')\n",
    )
    slow_s = Step("s", slow_t)
    slow_wf = Workflow("overlap_wf", steps=[slow_s], outputs=Outputs(out=slow_s.out))
    overlap_base = tmp_path / "overlap_base"
    slow_wf.run(runner=Toil(provenance=False), basepath=overlap_base, script_only=True)
    first = slow_wf.start(runner=Toil(provenance=False), basepath=overlap_base)
    try:
        deadline = time.monotonic() + 10.0
        while not (overlap_base / "jobStore_overlap_wf").is_dir() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (overlap_base / "jobStore_overlap_wf").is_dir()
        clash = subprocess.run(["bash", str(overlap_base / "run.sh")], capture_output=True, text=True, check=False)
        assert clash.returncode != 0
        first_res = first.collect()
        assert first_res.exit_code == 0 and first_res.outputs == {"out": "ok"}
    finally:
        first.cancel()


@pytest.mark.fast
@pytest.mark.parametrize("runner", RUNNERS)
def test_a_backend_launches_from_the_request_alone(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    runner: type[Runner],
) -> None:
    """`backend.launch` is pure with respect to local symlinks, cwd, and host environment."""
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    monkeypatch.chdir(tmp_path)
    request = RunRequest("wf", Path("link"), RunSettings(runner(), "link/out"))
    backend = backends.backend(request.run.runner)
    launched = backend.launch(request)
    monkeypatch.chdir(tmp_path / "real")
    monkeypatch.setenv("SOPHIOS_TEST_ELSEWHERE", "here")
    assert backend.launch(request) == launched and str(tmp_path) not in f"{launched.argv} {launched.cwd}"
    assert launched.argv[0] == runner.program


_POLICY_VALUES: Final = {
    "retries": st.integers(0, 3),
    "max_parallel": st.integers(1, 4),
    "after_failure": st.sampled_from(["stop", "finish_running"]),
}


@pytest.mark.fast
@given(st.data(), st.sampled_from(RUNNERS), st.sampled_from(sorted(_POLICY_VALUES)), st.booleans())
def test_a_runner_is_given_each_setting_of_a_policy_or_refuses_it(
    data: st.DataObject, runner: type[Runner], name: str, keep_going: bool
) -> None:
    """Two values of one `RunPolicy` setting give the runner two different things, unless it refuses one (E403)."""
    policy = data.draw(st.builds(RunPolicy, **{key: st.none() | values for key, values in _POLICY_VALUES.items()}))
    values = data.draw(st.lists(_POLICY_VALUES[name], min_size=2, max_size=2, unique=True))

    def given(value: Any) -> PolicyAnswer | None:
        try:
            return answer_policy(replace(policy, **{name: value}), runner.name, keep_going=keep_going)
        except SophiosError as err:
            assert {diag.code for diag in err.diagnostics} == {Code.E403}
            return None
    answers = [given(value) for value in values]
    assert None in answers or answers[0] != answers[1]


_TEXT = st.text(st.characters(exclude_characters="[\n\r"), max_size=20)


@st.composite
def _interleaved(
    draw: st.DrawFn,
    runs: list[list[tuple[str, Any]]],
    others: st.SearchStrategy[str],
    dressed: st.SearchStrategy[str],
) -> tuple[list[str], dict[str, Any]]:
    queues = [list(run) for run in runs] + [[(line, None)] for line in draw(st.lists(others, max_size=4))]
    lines: list[str] = []
    said: dict[str, Any] = {}
    while any(queues):
        line, tag = draw(st.sampled_from([queue for queue in queues if queue])).pop(0)
        lines.append(draw(dressed).format(line))
        if tag is not None:
            said.setdefault(*tag)
    return lines, said


@st.composite
def _cwltool_logs(draw: st.DrawFn) -> tuple[list[str], dict[str, Any]]:
    runs = []
    for job in draw(st.lists(st.text("ab_~@.:-0", min_size=1, max_size=6), unique=True, max_size=4)):
        ended = draw(st.one_of(st.none(), st.integers(1, 255), st.sampled_from([kind.name for kind in signal.Signals])))
        completed = draw(st.sampled_from([None, "success", "permanentFail", "temporaryFail"]))
        said = (
            []
            if ended is None
            else [
                f"[job {job}] exited with status: {ended}"
                if isinstance(ended, int)
                else f"[job {job}] was terminated by signal: {ended}"
            ]
        )
        runs.append(
            [(line, None) for line in said]
            + (
                []
                if completed is None
                else [(f"[job {job}] completed {completed}", None if completed == "success" else (job, ended))]
            )
        )
    return draw(
        _interleaved(
            runs,
            st.one_of(
                _TEXT,
                st.sampled_from(
                    [
                        "[step a] completed permanentFail",
                        "[workflow wf] completed success",
                        "[a] Iteration 1 completed permanentFail",
                    ]
                ),
            ),
            st.sampled_from(
                [
                    "{}",
                    "INFO {}",
                    "WARNING {}",
                    "[2026-10-22 10:00:00] WARNING {}",
                    "\x1b[1;30mWARNING\x1b[0m \x1b[33m{}\x1b[0m",
                ]
            ),
        )
    )


@pytest.mark.fast
@budget(100)
@given(_cwltool_logs())
@example(
    (
        [
            "WARNING [job a] exited with status: 3",
            "WARNING [job a] completed permanentFail",
            "INFO [job b] completed success",
            "\x1b[1;30mWARNING\x1b[0m \x1b[33m[job c] was terminated by signal: SIGKILL\x1b[0m",
            "\x1b[1;30mWARNING\x1b[0m \x1b[33m[job c] completed permanentFail\x1b[0m",
            "[2026-10-22 10:00:00] WARNING [job d] completed permanentFail",
        ],
        {"a": 3, "c": "SIGKILL", "d": None},
    )
)
def test_failed_steps_are_read_from_the_runners_log_lines(log: tuple[list[str], dict[str, Any]]) -> None:
    """`backends.failed_steps` extracts failed CWL jobs and exit codes/signals in completion order."""
    lines, failed = log
    assert list(backends.failed_steps(lines).items()) == list(failed.items())


_PRINTED = st.one_of(
    st.text(st.characters(exclude_characters="\n\r"), min_size=1, max_size=20)
    .filter(lambda line: line.strip(" \t") and not line.startswith("{"))
    .map(lambda line: (line, None)),
    st.builds(
        lambda value, indent: (json.dumps(value, indent=indent), value),
        st.dictionaries(
            st.text(max_size=4),
            st.recursive(
                st.none()
                | st.booleans()
                | st.integers()
                | st.floats(allow_nan=False, allow_infinity=False)
                | st.text(),
                lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=4), inner, max_size=3),
                max_leaves=6,
            ),
            max_size=3,
        ),
        st.sampled_from([None, 4]),
    ),
)
_ECHOED = {"echo~stdout": {"class": "File", "path": "/out/stdout"}}


def _nothing(_name: str) -> str | None:
    return None


@pytest.mark.fast
@budget(100)
@given(st.lists(_PRINTED, max_size=4), st.sampled_from([0, 1, 2]))
@example([("no object here", None)], 0)
@example([("INFO a line before", None), (json.dumps(_ECHOED, indent=4), _ECHOED)], 0)
def test_toil_reports_the_output_object_it_printed_last_and_no_other(
    printed: list[tuple[str, Any]],
    exit_code: int,
) -> None:
    """Toil's `outcome` extracts the trailing JSON output object only when `exit_code == 0`."""
    stdout = "".join(f"{line}\n" for line, _ in printed)
    expected = printed[-1][1] if printed and exit_code == 0 else None
    request = RunRequest("wf", Path("/nonexistent"), RunSettings(Toil()))
    assert backends.backend(Toil()).outcome(request, exit_code, stdout, "", _nothing).outputs == expected


@pytest.mark.fast
def test_cwltool_reports_the_output_object_of_the_summary_it_wrote_and_none_for_a_failed_run() -> None:
    """cwltool's `outcome` reads `output_<workflow>.json` only on successful runs."""
    left = {"output_wf.json": json.dumps(_ECHOED)}.get
    request = RunRequest("wf", Path("/nonexistent"), RunSettings(Cwltool()))
    outcome = backends.backend(Cwltool()).outcome
    assert [outcome(request, code, "", "", left).outputs for code in (0, 1)] == [_ECHOED, None]


_NEXTFLOW_FAILED_LOG = [
    "[PROCESS 72/fd70aa] failing:bad_step (2)",
    "[ERROR] ERROR ~ Error executing process > 'failing:bad_step (2)'",
    "Caused by:",
    "  Process `failing:bad_step (2)` terminated with an error exit status (7)",
    "[ERROR] failing:bad_step (2)",
    "exit: 7",
    "[ERROR] ERROR ~ Error executing process > 'failing:copy'",
    "  Missing output file(s) `copy.txt` expected by process `failing:copy`",
]
_NEXTFLOW_RUN = RunRequest("wf", Path("/nonexistent"), RunSettings(Nextflow()))


def _names(name: str) -> str | None:
    return (
        json.dumps(
            {
                "processes": {"bad_step": "bad-step", "copy": "child~copy"},
                "outputs": {"copy_result": "copy~result", "grid": "grid", "text": "text", "skipped": "skipped"},
            }
        )
        if name == "nextflow_wf/nextflow_names.json"
        else None
    )


@st.composite
def _nextflow_logs(draw: st.DrawFn) -> tuple[list[str], dict[str, Any]]:
    runs = []
    for process in draw(st.lists(st.from_regex("[a-z_][a-z0-9_]{0,5}", fullmatch=True), unique=True, max_size=4)):
        workflow = ":".join(
            draw(st.lists(st.from_regex("[a-z][a-z0-9_]{0,5}", fullmatch=True), min_size=1, max_size=3))
        )
        task = f"{workflow}:{process}{draw(st.sampled_from(['', ' (1)', ' (12)']))}"
        status = draw(st.one_of(st.none(), st.integers(1, 255)))
        said = (
            [f"  Missing output file(s) `out.txt` expected by process `{workflow}:{process}`"]
            if status is None
            else [
                "Caused by:",
                f"  Process `{task}` terminated with an error exit status ({status})",
                f"[ERROR] {task}",
                f"exit: {status}",
            ]
        )
        runs.append(
            [
                (f"[PROCESS 72/fd70aa] {task}", None),
                (f"[ERROR] ERROR ~ Error executing process > '{task}'", (process, status)),
                *[(line, None) for line in said],
            ]
        )
    return draw(_interleaved(runs, _TEXT, st.just("{}")))


@pytest.mark.fast
@budget(100)
@given(_nextflow_logs())
@example((_NEXTFLOW_FAILED_LOG, {"bad_step": 7, "copy": None}))
def test_failed_nextflow_processes_are_read_from_its_log_lines(log: tuple[list[str], dict[str, Any]]) -> None:
    """`backends.nextflow_failed_steps` extracts failed Nextflow processes and exit codes."""
    lines, failed = log
    assert list(backends.nextflow_failed_steps(lines).items()) == list(failed.items())


_WRITE_INTO = DATA / "backends" / "write_into.cwl"
_WRITE_IN_PLACE = DATA / "backends" / "write_in_place.wic"
_WRITE_IN_PLACE_V2 = DATA / "backends" / "write_in_place_v2.wic"


def _write_into(source_path: str = "source.txt") -> tuple[Workflow, dict[str, Any]]:
    tool = Tool.load(_WRITE_INTO)
    inp = Inputs(write_into_outDir=types.Dir, write_into_source=types.File)
    step = Step("write_into", tool).bind(outDir=inp.write_into_outDir, source=inp.write_into_source)
    wf = Workflow("wf", inputs=inp, steps=[step], outputs=Outputs(write_into_outDir=step.outDir))
    return wf, {"write_into_outDir": "made", "write_into_source": source_path}


def _write_in_place(source_path: str = "source.txt") -> tuple[Workflow, dict[str, Any]]:
    """`_write_into` with the folder `made` written in place, in an old-format sub-workflow."""
    inner = Workflow.load(_WRITE_IN_PLACE, search_dirs=(_WRITE_IN_PLACE.parent,))
    inp = Inputs(write_into_source=types.File)
    step = Step("write", inner).bind(source=inp.write_into_source)
    return Workflow("wf", inputs=inp, steps=[step]), {"write_into_source": source_path}


type _Form = Callable[..., tuple[Workflow, dict[str, Any]]]
_FOLDER_FORMS = [pytest.param(_write_into, id="input"), pytest.param(_write_in_place, id="in-place")]


def _folder(job: dict[str, Any]) -> Any:
    """The one folder a job of `_FOLDER_FORMS` names."""
    (folder,) = [value for value in job.values() if value["class"] == "Directory"]
    return folder


def _prepared(
    wf_and_inputs: tuple[Workflow, dict[str, Any]],
    root: Path,
    base: Path,
    run: RunSettings = RunSettings(Nextflow()),
    **settings: Any,
) -> tuple[PreparedLowered, setup.Prepared]:
    wf, inputs = wf_and_inputs
    lowered = lower_for_runtime(
        wf.to_kernel(),
        target=run.runner.target,
        inputs=inputs,
        root_dir=root,
        resolve_relative=True,
        container_engine=run.runner.container_engine,
    )
    return lowered, backends.backend(run.runner).prepare(
        lowered, base, setup.Settings(run, root, lowered.bound_inputs, **settings)
    )


@pytest.mark.fast
@pytest.mark.needs_cwltool
@pytest.mark.parametrize("form", _FOLDER_FORMS)
def test_a_cwl_run_changes_only_the_job_and_only_as_its_runner_needs(tmp_path: Path, form: _Form) -> None:
    """A CWL run resolves relative File paths against `root` while turning writable output folders into empty dirs."""
    root = tmp_path / "root"
    write_tree(root, {"source.unknownext": ""})
    _, _ = _prepared(form("source.unknownext"), root, tmp_path / "base", RunSettings(Cwltool()), pull=False)
    job = YAML(typ="safe").load((tmp_path / "base" / "wf_inputs.yml").read_text(encoding="utf-8"))
    assert _folder(job) == {"class": "Directory", "basename": "made", "listing": []}
    assert job["write_into_source"]["class"] == "File"
    assert Path(job["write_into_source"]["path"]) == (root / "source.unknownext").resolve()


@pytest.mark.fast
@pytest.mark.needs_cwltool
@pytest.mark.parametrize("form", _FOLDER_FORMS)
@pytest.mark.parametrize("runner", [Cwltool(), Toil()], ids=lambda runner: runner.name)
def test_a_cwl_runner_writes_the_files_it_prepares(tmp_path: Path, runner: Runner, form: _Form) -> None:
    """`backend.write` and `backend.prepare` emit identical CWL and job artifacts, merging `--inputs` overrides."""
    root = tmp_path / "root"
    write_tree(
        root,
        {
            "source.txt": "",
            "other.txt": "",
            "job.yml": "write_into_source: {class: File, location: other.txt}",
        },
    )
    run = RunSettings(runner, inputs_file=str(root / "job.yml"))
    lowered, prepared = _prepared(form(), root, tmp_path / "prepared", run, pull=False)
    written = backends.backend(runner).write(lowered, tmp_path / "written", run=run)
    assert [path.name for path in written.documents] == [path.name for path in prepared.documents]
    files = [
        {path.name: path.read_text(encoding="utf-8") for path in (tmp_path / side).iterdir()}
        for side in ("written", "prepared")
    ]
    assert files[0] == files[1]
    job = YAML(typ="safe").load(files[0]["wf_inputs.yml"])
    assert ("listing" in _folder(job)) is (runner.name == "cwltool")
    assert not any("made" in text for name, text in files[0].items() if name != "wf_inputs.yml")
    raw_src = job["write_into_source"].get("path") or job["write_into_source"].get("location")
    assert raw_src in (str((root / "other.txt").resolve()), (root / "other.txt").resolve().as_uri())


@pytest.mark.fast
def test_compiling_asks_no_input_for_a_folder_written_in_place() -> None:
    """The compiled CWL workflow's inputs are the workflow's own: the folder stays a value where it is written."""
    wf, inputs = _write_in_place()
    compiled = wf.compile(target="cwl").artifact
    assert compiled is not None
    assert set(YAML(typ="safe").load(compiled.files[compiled.root_file])["inputs"]) == set(inputs)


@pytest.mark.fast
@pytest.mark.parametrize("wic", [_WRITE_IN_PLACE, _WRITE_IN_PLACE_V2], ids=["old-format", "current"])
@pytest.mark.parametrize("target", ["cwl", "nextflow"])
def test_a_folder_written_in_place_keeps_its_name_as_written(tmp_path: Path, wic: Path, target: str) -> None:
    """No compiled file names the folder by a path the reader made from the `.wic` file's folder."""
    driver.compile_workflow(wic, target=target, search_dirs=[wic.parent], out=tmp_path)
    texts = [path.read_text(encoding="utf-8") for path in tmp_path.rglob("*") if path.is_file()]
    assert not any(str(wic.parent / "made") in text for text in texts)


_NEXTFLOW_SETTINGS = RunSettings(Nextflow())


@pytest.mark.fast
@pytest.mark.skipif(sys.platform == "win32", reason="Nextflow runs on macOS, Linux or WSL")
def test_a_nextflow_run_is_checked_prepared_and_read_back_by_its_sophios_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nextflow pre-flight checks missing input files (`E401`), creates output folders, and maps outputs back."""
    monkeypatch.setattr(preflight, "nextflow_problems", lambda _settings: [])
    root = tmp_path / "root"
    root.mkdir()
    backend = backends.NextflowBackend()
    with pytest.raises(SophiosError) as raised:
        _prepared(_write_into(), root, tmp_path / "base", check=True)
    (missing,) = raised.value.diagnostics
    assert missing.code is Code.E401
    assert "source.txt" in missing.message

    write_tree(root, {"source.txt": ""})
    assert _prepared(_write_into(), root, tmp_path / "base", check=True)[1].folders == (str(root / "made"),)
    assert not (tmp_path / "base").exists() and not (root / "made").exists()

    _, prepared = _prepared(_write_into(), root, tmp_path / "base")
    assert prepared.folders == (str(root / "made"),)
    _prepared((echo_workflow("other"), {}), root, tmp_path / "base")
    base = tmp_path / "base" / "nextflow_wf"
    assert prepared.documents == tuple(
        base / name for name in ("workflow.nf", "nextflow.config", "nextflow_params.json")
    )
    params = json.loads((base / "nextflow_params.json").read_text(encoding="utf-8"))
    assert params == {
        "write_into_outDir": {"class": "Directory", "basename": "made", "path": str(root / "made")},
        "write_into_source": {"class": "File", "basename": "source.txt", "path": str(root / "source.txt")},
    }
    assert (root / "made").is_dir()
    stdout = "sophios-output " + json.dumps(["write_into_outDir", "made"]) + "\n"
    base_root = tmp_path / "base"
    outcome = backend.outcome(_NEXTFLOW_RUN, 0, stdout, "", lambda name: (base_root / name).read_text(encoding="utf-8"))
    assert outcome.outputs == {"write_into_outDir": "made"}

    asked: list[list[str]] = []
    engine_down = Diagnostic(Severity.ERROR, Code.E401, "docker is down.", fix="Start Docker.")

    def engine_problems(images: list[str], _run: RunSettings) -> list[Diagnostic]:
        asked.append(images)
        return [engine_down]

    monkeypatch.setattr(preflight, "engine_problems", engine_problems)
    host_tool = Tool("host_echo", command=["echo", "ok"])
    host_wf = Workflow("host_wf", steps=[Step("echo", host_tool)])
    _, host_prep = _prepared((host_wf, {}), root, tmp_path / "host_nf")
    assert asked == []
    backend.check(backend.needs(host_prep.documents, ()), _NEXTFLOW_SETTINGS)

    cont_tool = Tool("cont_echo", command=["echo", "ok"], container="docker.io/bash:4.4")
    cont_wf = Workflow("cont_wf", steps=[Step("echo", cont_tool)])
    cont_low = lower_for_runtime(cont_wf.to_kernel(), target="nextflow")
    cont_docs = backend.write(cont_low, tmp_path / "cont_nf", run=_NEXTFLOW_SETTINGS).documents
    with pytest.raises(SophiosError) as raised:
        backend.check(backend.needs(cont_docs, ()), _NEXTFLOW_SETTINGS)
    assert asked == [["docker.io/bash:4.4"]]
    assert list(raised.value.diagnostics) == [engine_down]

    file = Path("/w/nextflow_wf/work/ab/copy.txt")
    cells = [[{"class": "File", "path": f"/w/{a}{b}/cell.txt"} for b in "xy"] for a in "ab"]
    stdout = "".join(
        f"{line}\n"
        for line in [
            "[PROCESS ab/cdef12] wf:copy",
            "Downloading nextflow dependencies. It may require a few seconds, please wait .. \r\x1b[K"
            "sophios-output " + json.dumps(["copy_result", {"class": "File", "path": str(file)}]),
            "sophios-output " + json.dumps(["grid", cells]),
            "not a record",
            "sophios-output " + json.dumps(["text", 'a "line"\n']),
            "sophios-output " + json.dumps(["skipped", None]),
            "sophios-tolerated " + json.dumps({"step": "bad-step", "exit_code": 2}),
        ]
    )
    outcome = backend.outcome(_NEXTFLOW_RUN, 0, stdout, "", _names)
    assert outcome.tolerated == (("bad-step", 2),)
    kg_docs = backend.write(cont_low, tmp_path / "kg_nf", run=RunSettings(Nextflow(keep_going=True))).documents
    kg_cfg = (tmp_path / "kg_nf" / "nextflow_cont_wf" / "nextflow.config").read_text(encoding="utf-8")
    assert "process.errorStrategy = 'ignore'" in kg_cfg and "workflow.failOnIgnore = true" in kg_cfg
    combined_cfg = answer_policy(RunPolicy(retries=2), Nextflow.name, keep_going=True).config
    assert combined_cfg == (
        "process.maxRetries = 2",
        "process.errorStrategy = { task.attempt <= 2 ? 'retry' : 'ignore' }",
        "workflow.failOnIgnore = true",
    )
    assert kg_docs
    assert outcome.outputs == {
        "copy~result": {"class": "File", "location": file.as_uri(), "path": str(file), "basename": "copy.txt"},
        "grid": [
            [
                {
                    "class": "File",
                    "location": f"file:///w/{a}{b}/cell.txt",
                    "path": f"/w/{a}{b}/cell.txt",
                    "basename": "cell.txt",
                }
                for b in "xy"
            ]
            for a in "ab"
        ],
        "text": 'a "line"\n',
        "skipped": None,
    }
    assert outcome.failed == {}
    failed = backend.outcome(_NEXTFLOW_RUN, 1, stdout, "\n".join(_NEXTFLOW_FAILED_LOG) + "\n", _names)
    assert (failed.outputs, failed.failed) == (None, {"bad-step": 7, "child~copy": None})
