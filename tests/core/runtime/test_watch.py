"""Tests for runner-neutral live observation (`Watch`, `runtime/watch.py`, and `_watch_agent.py`)."""
import asyncio
import json
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from sophios import sites
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow, path as path_expr, stdout
from sophios.api.python.types import File, List, Opt, String
from sophios.diagnostics import Code, SophiosError
from sophios.kernel import abt, types as ktypes
from sophios.runners import Cwltool, Nextflow, RunConfig, Toil, Watch
from sophios.runtime import _watch_agent, preflight, watch

from ..fake_runner import POSIX_ONLY, install
from ..helpers import ADAPTERS, REPO_ROOT, echo_workflow, no_preflight, run_cli

pytestmark = POSIX_ONLY


def _observer_workflow() -> Workflow:
    o_in = Inputs(log=File, aux=Opt(File), tag=Opt(String))
    t_in = Inputs(log=File, tag=Opt(String))
    tool = Tool(
        name="obs_tool",
        inputs=t_in,
        outputs=Outputs(out=stdout("out.txt")),
        command=["cat", t_in.log],
    )
    step = Step("obs", tool).bind(log=o_in.log, tag=o_in.tag)
    return Workflow("obs_wf", inputs=o_in, steps=[step], outputs=Outputs(out=step.out))


def _scatter_observer() -> Workflow:
    o_in = Inputs(logs=List(File))
    t_in = Inputs(logs=List(File))
    tool = Tool(
        name="list_obs",
        inputs=t_in,
        outputs=Outputs(out=stdout("out.txt")),
        script="echo ok\n",
    )
    step = Step("obs", tool).bind(logs=o_in.logs)
    return Workflow("list_obs_wf", inputs=o_in, steps=[step], outputs=Outputs(out=step.out))


@pytest.mark.fast
def test_compile_watches_validates_ports_types_triggers_and_required_inputs(tmp_path: Path) -> None:
    """Static validation rejects bad `live`/`inputs`/`on` bindings with structured codes before launch."""
    obs = _observer_workflow()

    cases: list[tuple[Watch, Code]] = [
        (Watch(obs, live={"missing": "*.log"}), Code.E203),
        (Watch(obs, live={"log": "*.log", "tag": "*.txt"}), Code.E202),
        (Watch(obs, live={"log": "*.log"}, inputs={"log": tmp_path / "a.log"}), Code.E202),
        (Watch(obs, live={"log": "*.log"}, inputs={"ghost": "x"}), Code.E203),
        (Watch(obs, live={"log": "*.log"}, on="nope"), Code.E203),
        (Watch(obs, live={"aux": "*.aux"}), Code.E201),
        (Watch(obs, live={}, interval=1), Code.E403),
        (Watch(obs, live={"log": "*.log"}, interval=0), Code.E403),
        (Watch(obs, live={"log": "*.log"}, max_runs=0), Code.E403),
    ]
    for spec, expected in cases:
        with pytest.raises(SophiosError) as raised:
            watch.compile_watches([spec], default_runner=Cwltool(), root_dir=tmp_path)
        assert expected in {d.code for d in raised.value.diagnostics}, (spec, raised.value.diagnostics)

    compiled = watch.compile_watches(
        [
            Watch(obs, live={"log": "*prod.log", "aux": "*aux.txt"}, on="log", inputs={"tag": "v2"}),
            Watch(_scatter_observer(), live={"logs": "*shard*.log"}),
        ],
        default_runner=Nextflow(),
        root_dir=tmp_path,
    )
    assert len(compiled) == 2
    assert compiled[0].live_ports["log"].many is False and compiled[0].live_ports["log"].required is True
    assert compiled[0].live_ports["aux"].optional is True and compiled[0].live_ports["aux"].required is False
    assert compiled[0].triggers == ("log",)
    assert compiled[1].live_ports["logs"].many is True

    code_obs = abt.CodeTask("code_obs", "python", "os.path.basename", (abt.PortDecl("log", ktypes.FileT()),), ())
    remote_c = watch.compile_watches(
        [Watch(code_obs, live={"log": "*.log"})],
        default_runner=Cwltool(),
        root_dir=tmp_path,
        resolve_relative=True,
        local_host=False,
    )
    local_c = watch.compile_watches(
        [Watch(code_obs, live={"log": "*.log"})],
        default_runner=Cwltool(),
        root_dir=tmp_path,
        resolve_relative=True,
        local_host=True,
    )
    remote_txt = "\n".join(remote_c[0].lowered.artifact.files.values())
    local_txt = "\n".join(local_c[0].lowered.artifact.files.values())
    assert "python3" in remote_txt and sys.executable not in remote_txt
    assert sys.executable in local_txt


@pytest.mark.fast
def test_load_watch_file_parses_single_and_list_and_rejects_bad_keys(tmp_path: Path) -> None:
    """`load_watch_file` loads single or multi-observer YAML and rejects unknown keys (`E403`)."""
    single = tmp_path / "one.watch.yml"
    single.write_text(
        f"observer: {ADAPTERS / 'cat.cwl'}\nlive:\n  file: '*.log'\non: file\ninterval: 5\nmax_runs: 4\n",
        encoding="utf-8",
    )
    loaded = watch.load_watch_file(single)
    assert len(loaded) == 1
    assert loaded[0].live == {"file": "*.log"} and loaded[0].on == "file" and loaded[0].max_runs == 4

    bad = tmp_path / "bad.watch.yml"
    bad.write_text("observer: cat.cwl\nlive: {file: '*.log'}\nextra: 1\n", encoding="utf-8")
    with pytest.raises(SophiosError) as raised:
        watch.load_watch_file(bad)
    assert raised.value.diagnostics[0].code is Code.E403


@pytest.mark.fast
def test_watch_agent_stages_snapshots_cleans_scratch_and_handles_list_and_errors(tmp_path: Path) -> None:
    """`_watch_agent.py` snapshots live files, collects `List(File)`, survives observer failure, and cleans scratch."""
    work = tmp_path / "work"
    work.mkdir()
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    done_file = watch_dir / ".done"
    marker = tmp_path / "fail_once"
    marker.write_text("1", encoding="utf-8")

    # Tiny Python observer script: fails on first invocation, then writes staged file contents into {outdir}/sum.json.
    obs_script = tmp_path / "fake_obs.py"
    obs_script.write_text(
        "import json, pathlib, sys\n"
        "outdir, inputs_file = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])\n"
        f"marker = pathlib.Path({str(marker)!r})\n"
        "if marker.exists():\n"
        "    marker.unlink()\n"
        "    sys.exit(1)\n"
        "data = json.loads(inputs_file.read_text(encoding='utf-8'))\n"
        "items = data['logs']\n"
        "texts = [pathlib.Path(x['path']).read_text(encoding='utf-8') for x in items]\n"
        "(outdir / 'sum.json').write_text(json.dumps(texts), encoding='utf-8')\n",
        encoding="utf-8",
    )
    manifest = {
        "watch_dir": str(watch_dir),
        "done_file": str(done_file),
        "poll": 0.05,
        "search_roots": [str(work)],
        "observers": [
            {
                "name": "obs",
                "target": "nextflow",
                "live": {
                    "logs": {"pattern": "shard*.txt", "many": True, "optional": False, "required": True},
                    "aux": {"pattern": "aux.txt", "many": False, "optional": False, "required": True},
                },
                "on": ["logs"],
                "static_inputs": {},
                "interval": 0.05,
                "max_runs": 5,
                "cwd": str(watch_dir),
                "argv_template": [sys.executable, str(obs_script), "{outdir}", "{inputs_file}"],
                "env": {},
            }
        ],
    }
    manifest_path = watch_dir / "watch.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    (work / "a").mkdir()
    (work / "b").mkdir()
    (work / "a" / "shard1.txt").write_text("one", encoding="utf-8")
    (work / "aux.txt").write_text("aux", encoding="utf-8")

    proc = subprocess.Popen([sys.executable, str(Path(_watch_agent.__file__)), str(manifest_path)])
    try:
        deadline = time.monotonic() + 5.0
        while (marker.exists() or (watch_dir / "obs" / "run-001" / "_stage").exists()) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not marker.exists()
        # Changing non-trigger `aux` alone must NOT fire run-002; adding shard2.txt DOES.
        (work / "aux.txt").write_text("aux-changed", encoding="utf-8")
        time.sleep(0.15)
        assert not (watch_dir / "obs" / "run-002").exists()
        (work / "b" / "shard2.txt").write_text("two", encoding="utf-8")
        done_file.touch()
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    run2 = watch_dir / "obs" / "run-002"
    assert json.loads((run2 / "out" / "sum.json").read_text(encoding="utf-8")) == ["one", "two"]
    for rdir in (watch_dir / "obs" / "run-001", run2):
        assert not (rdir / "_stage").exists() and not (rdir / "_work").exists()


@pytest.mark.fast
def test_watch_agent_sigterm_cancels_child_and_preserves_prior_runs(tmp_path: Path) -> None:
    """SIGTERM cancels an active observer tick, wipes `_stage`/`_work`, and preserves earlier outputs."""
    work = tmp_path / "work"
    work.mkdir()
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    (watch_dir / "obs" / "run-000" / "out").mkdir(parents=True)
    (watch_dir / "obs" / "run-000" / "out" / "kept.txt").write_text("saved", encoding="utf-8")
    (work / "prod.log").write_text("tick1", encoding="utf-8")

    sleep_obs = tmp_path / "sleep_obs.py"
    sleep_obs.write_text("import time; time.sleep(30)\n", encoding="utf-8")
    manifest = {
        "watch_dir": str(watch_dir),
        "done_file": str(watch_dir / ".done"),
        "poll": 0.05,
        "search_roots": [str(work)],
        "observers": [
            {
                "name": "obs",
                "target": "cwl",
                "live": {"log": {"pattern": "prod.log", "many": False, "optional": False, "required": True}},
                "on": ["log"],
                "static_inputs": {},
                "interval": 0.05,
                "max_runs": 5,
                "cwd": str(watch_dir),
                "argv_template": [sys.executable, str(sleep_obs)],
                "env": {},
            }
        ],
    }
    manifest_path = watch_dir / "watch.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    proc = subprocess.Popen([sys.executable, str(Path(_watch_agent.__file__)), str(manifest_path)])
    deadline = time.monotonic() + 5.0
    while not (watch_dir / "obs" / "run-001" / "run.log").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=10) == 0
    assert (watch_dir / "obs" / "run-000" / "out" / "kept.txt").read_text(encoding="utf-8") == "saved"
    assert not (watch_dir / "obs" / "run-001" / "_stage").exists()
    assert not (watch_dir / "obs" / "run-001" / "_work").exists()


@pytest.mark.fast
def test_watch_works_with_run_sh_run_async_cli_and_remote_sites(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """`Watch` wires cleanly into `run.sh`, `run_async()`, CLI `--watch`, and `sites.Slurm` leader scripts."""
    monkeypatch.chdir(tmp_path)
    no_preflight(monkeypatch)
    monkeypatch.setattr(preflight, "nextflow_problems", lambda _settings: [])
    install(monkeypatch, tmp_path, stdout=["{}"])

    obs = Tool.load(ADAPTERS / "cat.cwl")
    cfg = RunConfig(str(tmp_path / "out")).watch(Watch(obs, live={"file": "greeting.txt"}, max_runs=3))
    wf = echo_workflow("demo")

    # 1. script_only wraps <basepath>/run.sh with _watch_agent.py and EXIT cleanup
    wf.run(config=cfg, script_only=True, basepath=tmp_path / "gen")
    script = (tmp_path / "gen" / "run.sh").read_text(encoding="utf-8")
    assert "_watch_agent.py" in script and "WATCH_PID=$!" in script and "trap cleanup_watch EXIT" in script
    assert "--leave-tmpdir" in script and "--tmp-outdir-prefix" in script and "--tmpdir-prefix" in script
    toil_flags = watch.main_runner_with_work(Toil(), tmp_path / "w").flags
    assert "--tmpdir-prefix" in toil_flags and "--leave-tmpdir" in toil_flags
    custom = watch.main_runner_with_work(
        Cwltool().evolve(flags=("--tmpdir-prefix", "/custom/t")), tmp_path / "w"
    ).flags
    assert custom.count("--tmpdir-prefix") == 1 and "/custom/t" in custom

    # 2. run_async succeeds (no E404 refusal)
    res = asyncio.run(wf.run_async(config=cfg, basepath=tmp_path / "async_base"))
    assert res.exit_code == 0

    # 3. CLI --watch --check succeeds cleanly
    watch_yml = tmp_path / "obs.watch.yml"
    watch_yml.write_text(f"observer: {ADAPTERS / 'cat.cwl'}\nlive: {{file: greeting.txt}}\n", encoding="utf-8")
    watched_wic = str(REPO_ROOT / "docs/cookbook/watched.wic")
    assert int(run_cli(monkeypatch, "check", watched_wic, "--watch", str(watch_yml)) or 0) == 0

    # 4. Remote sites.Slurm stages watch/ files and runs Toil observer leader-local (`single_machine`)
    site = sites.Slurm("ssh://cluster", runs="/runs", bin="/bin", container_engine="singularity")
    monkeypatch.setattr(
        sites.Slurm,
        "_ask",
        lambda *_a, **_kw: (
            [],
            {
                "partition": ("cpu", "default"),
                "time": ("1:00:00", "default"),
                "memory": ("4G", "default"),
                "steps_partition": ("cpu", "default"),
                "steps_time": ("1:00:00", "default"),
            },
        ),
    )
    code_obs = abt.CodeTask("code_obs", "python", "os.path.basename", (abt.PortDecl("log", ktypes.FileT()),), ())
    site_cfg = (
        RunConfig("out/res")
        .relative_to("/proj")
        .watch(Watch(obs, live={"file": "greeting.txt"}, max_runs=3), Watch(code_obs, live={"log": "greeting.txt"}))
    )
    diags, _rec, files = site._prepare(wf, site_cfg, "cwl", Toil(), None)
    assert not [d for d in diags if d.severity.value == "error"], diags
    assert "watch/_watch_agent.py" in files and "watch/watch.json" in files
    code_watch_cwl = "\n".join(v for k, v in files.items() if k.startswith("watch/code_obs/") and k.endswith(".cwl"))
    assert "python3" in code_watch_cwl and sys.executable not in code_watch_cwl
    manifest = json.loads(files["watch/watch.json"])
    assert "--batchSystem" in manifest["observers"][0]["argv_template"]
    assert "single_machine" in manifest["observers"][0]["argv_template"]
    assert "watch/_watch_agent.py" in files["job.sh"] and "WATCH_PID=$!" in files["job.sh"]
    assert 'touch ' in files["job.sh"] and 'watch/.done' in files["job.sh"]


@pytest.mark.fast
def test_watch_agent_throttles_scans_to_interval_and_runs_final_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """`ObserverRunner.step()` skips `_collect()` within `interval` and bypasses the gate when `ending=True`."""
    work = tmp_path / "work"
    work.mkdir()
    (work / "prod.log").write_text("tick1", encoding="utf-8")
    spec = {
        "name": "obs",
        "target": "cwl",
        "live": {"log": {"pattern": "prod.log", "many": False, "optional": False, "required": True}},
        "on": ["log"],
        "static_inputs": {},
        "interval": 60.0,
        "max_runs": 5,
        "cwd": str(tmp_path),
        "argv_template": [sys.executable, "-c", "pass"],
        "env": {},
    }
    runner = _watch_agent.ObserverRunner(spec, tmp_path / "watch", [work])
    scans = 0
    orig_collect = runner._collect

    def counted_collect(*, ending: bool = False) -> tuple[dict[str, list[tuple[Path, int, int]]], list[str]]:
        nonlocal scans
        scans += 1
        return orig_collect(ending=ending)

    monkeypatch.setattr(runner, "_collect", counted_collect)
    monkeypatch.setattr(runner, "_execute", lambda *_a: setattr(runner, "runs", runner.runs + 1))

    for _ in range(10):
        runner.step(ending=False, is_cancelled=lambda: False)
    assert scans == 1 and runner.runs == 1

    (work / "prod.log").write_text("tick2", encoding="utf-8")
    runner.step(ending=True, is_cancelled=lambda: False)
    assert scans == 2 and runner.runs == 2


@pytest.mark.needs_cwltool
def test_watch_end_to_end_live_ticks_on_cwltool(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Real Cwltool execution runs live mid-run + final Watch snapshots with pure `outdir` and clean scratch."""
    private_tmp = tmp_path / "sys_tmp"
    private_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(private_tmp))
    p_in = Inputs(tag=String)
    producer = Tool(
        name="slow_writer",
        inputs=p_in,
        outputs=Outputs(log=path_expr("prod.log")),
        script=f"for i in 1 2 3; do echo \"{p_in.tag} $i\" >> prod.log; sleep 0.4; done\n",
    )
    o_in = Inputs(log=File)
    counter = Tool(
        name="line_counter",
        inputs=o_in,
        outputs=Outputs(count=stdout("count.txt")),
        command=["wc", "-l", o_in.log],
    )
    p_step = Step("produce", producer).bind(tag="tick")
    sim = Workflow("sim_live", steps=[p_step], outputs=Outputs(log=p_step.log))

    base = tmp_path / "base"
    out = tmp_path / "out"
    res = sim.run(
        runner=Cwltool(provenance=False),
        config=RunConfig(str(out)).watch(Watch(counter, live={"log": "*prod.log"}, interval=0.3, max_runs=8)),
        basepath=base,
    )
    assert res.exit_code == 0
    runs = sorted((base / "watch" / "sim_live" / "line_counter").glob("run-*"))
    assert runs
    final_txt = (runs[-1] / "out" / "count.txt").read_text(encoding="utf-8").strip()
    assert int(final_txt.split()[0]) == 3
    assert not (out / "watch").exists()
    assert not (base / "work_sim_live").exists()
    assert list(private_tmp.iterdir()) == []
    for rdir in runs:
        assert not (rdir / "_stage").exists() and not (rdir / "_work").exists()
