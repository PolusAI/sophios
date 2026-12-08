"""Real-time analysis (`cwl_subinterpreter`): compilation, sidecar manifests, and `Watcher` execution."""
from collections.abc import Callable
from dataclasses import replace
from itertools import chain
import json
import os
from pathlib import Path
import shutil
import string
import sys
import time
from typing import Any, Final

from hypothesis import example, given, strategies as st
import pytest
import yaml

from sophios import driver
from sophios.api.python import Workflow
from sophios.diagnostics import Code, SophiosError
from sophios.runners import Cwltool, RunSettings, Toil
from sophios.runtime import local, realtime
from sophios.runtime.backends import RunRequest
from sophios.runtime.realtime import Declaration

from .budgets import budget
from .cases import DATA, match, printed
from .fake_runner import POSIX_ONLY, install
from .helpers import ADAPTERS, live_workflow_wic, no_preflight, run_cli, search_config

type Yaml = dict[str, Any]


def _render_decl_wic(declarations: list[dict[str, tuple[tuple[str, Any] | None, Any]]]) -> str:
    lines = [
        "steps:",
        "- id: touch",
        "  in:",
        "    filename: !ii a.txt",
        "  out:",
        "  - file: !& made",
    ]
    for decl in declarations:
        lines.append("- id: cwl_subinterpreter")
        in_items = [(port, binding) for port, (binding, _) in decl.items() if binding is not None]
        if in_items:
            lines.append("  in:")
            for port, binding in in_items:
                tag, val = binding
                if tag == "!*":
                    lines.append(f"    {port}: !* {val}")
                else:
                    flow = yaml.safe_dump([val], default_flow_style=True, width=10**9).strip()[1:-1]
                    lines.append(f"    {port}: !ii {flow}")
    return "\n".join(lines) + "\n"


def _declaration_lines(wic_text: str) -> list[int]:
    return [
        number
        for number, line in enumerate(wic_text.splitlines(), start=1)
        if line.strip() == "- id: cwl_subinterpreter"
    ]


_UNREADABLE = object()
_REFUSED = object()
_POSITIVE = st.integers(1, 10**6).flatmap(lambda n: st.sampled_from([n, str(n), f" {n} "]).map(lambda v: (v, n)))
_NOT_POSITIVE = (
    st.integers(max_value=0)
    | st.booleans()
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.sampled_from(["0", "00"])
    | st.text(string.ascii_letters + " -.+", max_size=3)
)
_PORTS: Final = {
    "file_pattern": (st.text(min_size=1).map(lambda text: (text, text)), st.just("") | st.integers() | st.none()),
    "cwl_tool": (st.text(min_size=1).map(lambda text: (text, text)), st.just("") | st.lists(st.text(), max_size=1)),
    "max_times": (_POSITIVE, _NOT_POSITIVE),
    "interval": (_POSITIVE, _NOT_POSITIVE),
    "config": (
        st.dictionaries(st.text(min_size=1), st.text(), max_size=2).map(lambda cfg: (cfg, cfg)),
        st.text() | st.lists(st.text(), max_size=1) | st.integers(),
    ),
}


@st.composite
def _declaration(draw: st.DrawFn) -> dict[str, tuple[tuple[str, Any] | None, Any]]:
    wrong = draw(st.sets(st.sampled_from(sorted(_PORTS)), max_size=2))
    return {
        port: draw(
            st.one_of(
                st.just((None, 60 if port == "interval" else _UNREADABLE)),
                st.just((("!*", "made"), _UNREADABLE)),
                refused.map(lambda value: (("!ii", value), _REFUSED)),
            )
            if port in wrong
            else taken.map(lambda pair: (("!ii", pair[0]), pair[1]))
        )
        for port, (taken, refused) in _PORTS.items()
    }


def _held(**overrides: tuple[tuple[str, Any] | None, Any]) -> dict[str, tuple[tuple[str, Any] | None, Any]]:
    return {
        "file_pattern": (("!ii", "*.txt"), "*.txt"),
        "cwl_tool": (("!ii", "count"), "count"),
        "max_times": (("!ii", "3"), 3),
        "interval": (None, 60),
        "config": (("!ii", {"in": {"file": "a.txt"}}), {"in": {"file": "a.txt"}}),
        **overrides,
    }


@pytest.mark.fast
@given(st.lists(_declaration(), min_size=1, max_size=2))
@example([_held()])
@example([_held(cwl_tool=(None, _UNREADABLE), max_times=(("!ii", "many"), _REFUSED))])
@budget(30)
def test_a_declaration_is_carried_out_of_the_cwl_as_written(
    declarations: list[dict[str, tuple[tuple[str, Any] | None, Any]]],
) -> None:
    """`cwl_subinterpreter` steps are stripped from the compiled CWL and carried in `resolver.declarations`."""
    wic_text = _render_decl_wic(declarations)
    alone_text = _render_decl_wic([])
    res1 = driver.CompositeResolver(base_dir=ADAPTERS, search_dirs=(ADAPTERS,))
    wf1, ds1 = res1.resolve_wic_text(wic_text, "oracle.wic")
    res2 = driver.CompositeResolver(base_dir=ADAPTERS, search_dirs=(ADAPTERS,))
    wf2, ds2 = res2.resolve_wic_text(alone_text, "oracle.wic")
    assert wf1 == wf2 and ds1 == ds2
    assert [
        (decl.span.line if decl.span else None, decl.step_id, sorted(decl.inputs))
        for decl in res1.declarations
    ] == [
        (line, "cwl_subinterpreter", sorted(port for port, (binding, _) in declaration.items() if binding is not None))
        for line, declaration in zip(_declaration_lines(wic_text), declarations)
    ]


@pytest.mark.fast
@given(st.lists(_declaration(), min_size=1, max_size=2))
@example([_held()])
@example([_held(file_pattern=(("!*", "made"), _UNREADABLE))])
@example([_held(cwl_tool=(None, _UNREADABLE))])
@example([_held(cwl_tool=(("!ii", ""), _REFUSED))])
@example([_held(max_times=(("!ii", "many"), _REFUSED))])
@example([_held(max_times=(("!ii", 0), _REFUSED))])
@example([_held(max_times=(("!ii", True), _REFUSED))])
@example([_held(interval=(("!ii", -1), _REFUSED))])
@example([_held(config=(("!ii", "in: a.txt"), _REFUSED))])
@example([_held(intervall=(("!ii", 1), _UNREADABLE))])
@budget(30)
def test_a_declaration_is_returned_instead_of_emitted_or_is_wic044_at_each_port(
    declarations: list[dict[str, tuple[tuple[str, Any] | None, Any]]],
) -> None:
    """`realtime.read` validates every port of `RealtimeDecl`, reporting `E403` with exact line and port locators."""
    wic_text = _render_decl_wic(declarations)
    lines = _declaration_lines(wic_text)
    resolver = driver.CompositeResolver(base_dir=ADAPTERS, search_dirs=(ADAPTERS,))
    resolver.resolve_wic_text(wic_text, "oracle.wic")
    carried = tuple(resolver.declarations)
    wrong = [
        [port for port, (_, held) in declaration.items() if held is _UNREADABLE]
        or [port for port, (_, held) in declaration.items() if held is _REFUSED]
        for declaration in declarations
    ]
    if any(wrong):
        with pytest.raises(SophiosError) as raised:
            realtime.read(carried)
        assert {diagnostic.code for diagnostic in raised.value.diagnostics} == {Code.E403}
        assert sorted(
            (d.span.line if d.span else None, d.locator.port if d.locator else None)
            for d in raised.value.diagnostics
        ) == sorted((line, port) for line, ports in zip(lines, wrong) for port in ports)
        return
    assert [
        (declaration.span.line if declaration.span else None, replace(declaration, span=None))
        for declaration in realtime.read(carried)
    ] == [
        (
            line,
            Declaration(
                "oracle",
                *(held[port][1] for port in ("cwl_tool", "file_pattern", "max_times", "interval", "config")),
            ),
        )
        for line, held in zip(lines, declarations)
    ]


REALTIME: Final = DATA / "realtime"


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    shutil.copytree(REALTIME, root, ignore=shutil.ignore_patterns("expected.yaml"))
    search_config(root / "sophios.toml", [root / "tools", DATA / "output_directory"], [root])
    return root


@pytest.mark.fast
def test_declared_analyses_are_taken_out_compiled_and_written_on_their_own_from_either_door(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI and `Workflow.load` compile declared sidecar analyses into `<basepath>/realtime/<name>/`."""
    root = _project(tmp_path)
    monkeypatch.chdir(root)
    assert run_cli(monkeypatch, "--yaml", "declared.wic", "--generate_cwl_workflow") is None
    capsys.readouterr()
    written = root / "autogenerated"
    manifest = json.loads(realtime.manifest_path(written, "declared").read_text(encoding="utf-8"))
    assert [entry["name"] for entry in manifest] == ["declared", "declared_2", "declared_3", "declared_4", "watch"]
    assert not realtime.write((), written, "declared", root)
    assert not realtime.manifest_path(written, "declared").exists()

    assert run_cli(monkeypatch, "--yaml", "refused.wic", "--generate_cwl_workflow", "--diagnostics", "json") == 1
    diags = printed(capsys.readouterr().err)
    assert diags[0]["code"] == "E403" and "does not compile" in diags[0]["message"]

    prepared = no_preflight(monkeypatch)
    (tmp_path / "python").mkdir()
    monkeypatch.chdir(tmp_path / "python")
    live_wic = live_workflow_wic(tmp_path / "python", "py_live")
    workflow = Workflow.load(live_wic, search_dirs=(ADAPTERS,))
    workflow.run(generate_run_script=True)

    (entry,) = json.loads(realtime.manifest_path(Path("autogenerated"), "py_live").read_text(encoding="utf-8"))
    assert (entry["analysis"], entry["max_times"]) == ("touch", 2)
    assert Path("autogenerated/py_live.cwl") in chain.from_iterable(prepared)
    assert "Real-time analysis runs only with --run_local" in capsys.readouterr().err


RECORD: Final = (
    "import os, shutil, sys, time; os.makedirs(sys.argv[2], exist_ok=True); "
    'shutil.copy(sys.argv[1], os.path.join(sys.argv[2], "job.json")); '
    "time.sleep(float(sys.argv[3])); sys.exit(int(sys.argv[4]))"
)


def _command(seconds: float = 0.0, exit_code: int = 0) -> realtime.Command:
    def command(_cwl: Path, job: Path, outdir: Path, _cachedir: Path) -> list[str]:
        return [sys.executable, "-c", RECORD, str(job), str(outdir), str(seconds), str(exit_code)]

    return command


def _plan(
    tmp_path: Path,
    *,
    max_times: int = 5,
    interval: float = 0.0,
    pattern: str = "*.log",
    reference: bool = True,
) -> realtime.Plan:
    tmp_path.mkdir(parents=True, exist_ok=True)
    inputs = tmp_path / "analysis_inputs.yml"
    inputs.write_text(
        yaml.safe_dump(
            {
                "log": {"class": "File", "location": "out.log", "format": "edam:format_2330"},
                "ref": {"class": "File", "location": "ref.pdb"},
                "name": "out.log",
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "project").mkdir()
    if reference:
        (tmp_path / "project" / "ref.pdb").write_text("ref", encoding="utf-8")
    return realtime.Plan(
        "wf",
        "measure.wic",
        pattern,
        max_times,
        interval,
        tmp_path / "analysis.cwl",
        inputs,
        tmp_path / "project",
        "wf.wic:3:3",
    )


class _Cache:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.count = 0

    def start(self, files: dict[str, str]) -> str:
        self.count += 1
        key = f"{self.count:032x}"
        (self.root / key / "sub").mkdir(parents=True)
        (self.root / f"{key}.status").touch()
        for name, text in files.items():
            self.write(key, name, text)
        return key

    def write(self, key: str, name: str, text: str) -> None:
        path = self.root / key / name
        partial = path.with_name(path.name + ".partial")
        before = path.read_text(encoding="utf-8") if path.exists() else ""
        partial.write_text(before + text, encoding="utf-8")
        os.replace(partial, path)

    def end(self, key: str, status: str = "success") -> None:
        (self.root / f"{key}.status").write_text(status, encoding="utf-8")


def _until(condition: Callable[[], bool], timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


def _jobs(cache: _Cache) -> list[Yaml]:
    runs = sorted((cache.root / "realtime" / "wf").glob("run-*/job.json"))
    return [json.loads(path.read_text(encoding="utf-8")) for path in runs]


def _started(plan: realtime.Plan, cache: _Cache, command: realtime.Command | None = None) -> realtime.Watcher:
    watcher = realtime.Watcher(plan, cache.root, command or _command(), poll=0.02)
    watcher.start()
    return watcher


def _watch(tmp_path: Path, command: realtime.Command | None = None, **plan: Any) -> tuple[_Cache, realtime.Watcher]:
    cache = _Cache(tmp_path / "cachedir")
    return cache, _started(_plan(tmp_path, **plan), cache, command)


@pytest.mark.fast
def test_an_analysis_runs_while_its_job_writes_and_once_more_at_its_end_unless_it_failed(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """`Watcher` respects `max_times`, `interval`, busy coalescing, failed job skip, and cancellation."""
    cache, watcher = _watch(tmp_path / "late", max_times=2)
    time.sleep(0.5)
    key = cache.start({"sub/out.log": "1\n"})
    _until(lambda: watcher.runs == 1)
    watcher.finish()
    (job,) = _jobs(cache)
    assert job["log"] == {
        "class": "File",
        "location": str(cache.root / key / "sub" / "out.log"),
        "format": "edam:format_2330",
    }
    assert job["ref"]["location"] == str(tmp_path / "late" / "project" / "ref.pdb") and job["name"] == "out.log"

    cache, watcher = _watch(tmp_path / "growing", interval=60)
    key = cache.start({"out.log": "1\n"})
    _until(lambda: watcher.runs == 1)
    for line in range(2, 6):
        cache.write(key, "out.log", f"{line}\n")
        time.sleep(0.05)
    assert watcher.runs == 1
    cache.end(key)
    _until(lambda: watcher.runs == 2)
    watcher.finish()
    assert watcher.runs == watcher.succeeded == 2
    assert "the job that wrote out.log finished" in capsys.readouterr().out

    cache, watcher = _watch(tmp_path / "busy", _command(seconds=0.6))
    key = cache.start({"out.log": "1\n"})
    _until((cache.root / "realtime" / "wf" / "run-001.log").exists)
    for line in range(2, 5):
        cache.write(key, "out.log", f"{line}\n")
        time.sleep(0.05)
    _until(lambda: watcher.runs == 2)
    time.sleep(1.0)
    assert watcher.runs == 2
    watcher.finish()
    assert watcher.runs == 2

    cache, watcher = _watch(tmp_path / "room", max_times=3)
    key = cache.start({"out.log": "1\n"})
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        cache.write(key, "out.log", "more\n")
        time.sleep(0.05)
    assert watcher.runs == 2
    watcher.finish()
    assert watcher.runs == 3 and len(_jobs(cache)) == 3

    cache, watcher = _watch(tmp_path / "failed", interval=60)
    key = cache.start({"out.log": "1\n"})
    _until(lambda: watcher.runs == 1)
    cache.write(key, "out.log", "2\n")
    cache.end(key, "permanentFail")
    watcher.finish()
    assert watcher.runs == 1
    assert "no final run: the job that wrote out.log failed" in capsys.readouterr().out

    cache, watcher = _watch(tmp_path / "failing", _command(exit_code=3), interval=60)
    cache.start({"out.log": "1\n"})
    _until(lambda: watcher.runs == 1)
    watcher.finish()
    out = capsys.readouterr().out
    assert "run 1 (out.log changed) failed with exit code 3; log: " in out and "1 runs, 0 succeeded" in out

    cache, watcher = _watch(tmp_path / "cancelled", _command(seconds=60))
    cache.start({"out.log": "1\n"})
    _until((cache.root / "realtime" / "wf" / "run-001" / "job.json").exists)
    began = time.monotonic()
    watcher.cancel()
    assert time.monotonic() - began < 10 and watcher.succeeded == 0


@pytest.mark.fast
def test_an_analysis_reads_the_newest_file_this_run_wrote(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """`Watcher` resolves duplicate filenames to the newest active job and reuses cachedir hits."""
    cache, watcher = _watch(tmp_path / "two", pattern="*.trr", interval=60)
    first = cache.start({"out.log": "first\n"})
    time.sleep(0.05)
    second = cache.start({"out.log": "second\n", "prod.trr": "x"})
    _until(lambda: watcher.runs == 1)
    watcher.finish()
    (job,) = _jobs(cache)
    assert job["log"]["location"] == str(cache.root / second / "out.log")
    assert f"out.log was written by 2 jobs of this run ({first}, {second}); using the newest" in capsys.readouterr().out

    cache = _Cache(tmp_path / "hit" / "cachedir")
    old = cache.start({"out.log": "old\n", "ref.pdb": "ref"})
    cache.end(old)
    past = time.time() - 3600
    for path in (cache.root / old, cache.root / f"{old}.status"):
        os.utime(path, (past, past))
    watcher = _started(_plan(tmp_path / "hit", pattern="*.txt", reference=False), cache)
    time.sleep(0.3)
    assert watcher.runs == 0
    new = cache.start({"out.log": "new\n", "out.txt": "x"})
    _until(lambda: watcher.runs == 1)
    watcher.finish()
    (job,) = _jobs(cache)
    assert job["log"]["location"] == str(cache.root / new / "out.log")
    assert job["ref"]["location"] == str(cache.root / old / "ref.pdb")

    cache, watcher = _watch(tmp_path / "nowhere", reference=False)
    key = cache.start({"out.log": "1\n"})
    for line in range(2, 5):
        time.sleep(0.05)
        cache.write(key, "out.log", f"{line}\n")
    watcher.finish()
    assert watcher.runs == 0
    out = capsys.readouterr().out
    assert out.count("skipped a run: no job of this run wrote ref.pdb") == 1 and "declared at wf.wic:3:3" in out

    cache = _Cache(tmp_path / "again" / "cachedir")
    plan = _plan(tmp_path / "again", max_times=1)
    earlier = _started(plan, cache)
    cache.end(cache.start({"out.log": "first\n"}))
    earlier.finish()
    later = _started(plan, cache)
    key = cache.start({"out.log": "second\n"})
    cache.end(key)
    later.finish()
    first_job, second_job = _jobs(cache)
    assert first_job["log"]["location"] == str(cache.root / f"{1:032x}" / "out.log")
    assert second_job["log"]["location"] == str(cache.root / key / "out.log")
    assert sorted(path.name for path in (cache.root / "realtime" / "wf").glob("run-*.log")) == [
        "run-001.log",
        "run-002.log",
    ]
    assert "run 2 (the workflow finished) finished" in capsys.readouterr().out


@pytest.mark.needs_cwltool
def test_the_analysis_runs_beside_the_workflow_and_never_changes_its_outcome(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """`--run_local` runs sidecar analyses concurrently with `cwltool` without failing the main workflow."""
    root = _project(tmp_path)
    prepared = no_preflight(monkeypatch)
    monkeypatch.chdir(root)

    assert run_cli(monkeypatch, "--yaml", "live.wic", "--run_local") is None

    out = capfd.readouterr().out
    lines = out.splitlines()
    for name, analysis in (("live", "count_lines"), ("live_2", "fail_lines")):
        said = f"real-time analysis {name} ({analysis}): "
        runs = sorted((root / "cachedir" / "realtime" / name).glob("run-*.log"))
        assert len(runs) >= 2, out
        assert Path(f"autogenerated/realtime/{name}/{analysis}_only.cwl") in chain.from_iterable(prepared)
        if analysis == "count_lines":
            last = sorted((root / "cachedir" / "realtime" / name).glob("run-*/count.txt"))[-1]
            assert last.read_text(encoding="utf-8").split()[0] == "6"
            assert f"{said}{len(runs)} runs, {len(runs)} succeeded" in lines
        else:
            assert any(line.startswith(said) and "failed with exit code 1" in line for line in lines), out
            assert f"{said}{len(runs)} runs, 0 succeeded" in lines


@pytest.mark.fast
@pytest.mark.parametrize(
    "flags",
    [
        ("--target", "nextflow", "--basepath", "out"),
        ("--cwl_runner", "toil-cwl-runner", "--generate_cwl_workflow"),
    ],
    ids=["nextflow", "toil"],
)
def test_a_compile_that_runs_nothing_says_nothing_of_a_run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    flags: tuple[str, ...],
) -> None:
    """Pure compile flags do not print runtime real-time analysis skip warnings."""
    monkeypatch.chdir(_project(tmp_path))
    run_cli(monkeypatch, "--yaml", "declared.wic", *flags)
    assert "Real-time analysis" not in capsys.readouterr().err


@POSIX_ONLY
@pytest.mark.fast
@pytest.mark.parametrize(
    ("run", "line"),
    [
        (RunSettings(Cwltool()), "Real-time analysis watches the runner's cache, so cwltool caches in cachedir/"),
        (
            RunSettings(Cwltool(), generate_run_script=True),
            "Real-time analysis runs only with --run_local; run.sh runs the workflow without it.",
        ),
        (
            RunSettings(Toil()),
            "Real-time analysis needs cwltool; toil-cwl-runner runs the workflow without it.",
        ),
    ],
    ids=["cwltool", "run-script", "toil"],
)
def test_a_run_watches_its_analyses_only_where_cwltool_runs_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    run: RunSettings,
    line: str,
) -> None:
    """`realtime.watch` enables `--cachedir` under synchronous `cwltool` and warns on `run.sh` or `Toil`."""
    monkeypatch.chdir(tmp_path)
    fake = install(monkeypatch, tmp_path)
    plans: tuple[realtime.Plan, ...] = (_plan(tmp_path),)
    if isinstance(run.runner, Toil):
        bad_wic = _render_decl_wic([_held(max_times=(("!ii", "many"), _REFUSED))])
        res = driver.CompositeResolver(base_dir=ADAPTERS, search_dirs=(ADAPTERS,))
        res.resolve_wic_text(bad_wic, "oracle.wic")
        live_wic = live_workflow_wic(tmp_path, "wf")
        assert not Workflow.load(live_wic, search_dirs=(ADAPTERS,)).check(runner=Toil())
        assert not capsys.readouterr().err
        assert not realtime.for_run(run, tuple(res.declarations), search_dirs=(ADAPTERS,), running=True)
        plans = ()

    beside = realtime.watch(plans, run, {})
    assert local.run(RunRequest("wf", Path("autogenerated"), beside.run, beside=beside.context)) == 0

    captured = capsys.readouterr()
    watched = run == RunSettings(Cwltool())
    assert line in captured.out if watched else line in captured.err and line not in captured.out
    assert ("real-time analysis wf (measure.wic): 0 runs, 0 succeeded" in captured.out) is watched
    if watched:
        args = fake.record()["argv"]
        assert args[args.index("--cachedir") + 1] == str(tmp_path / "cachedir")
