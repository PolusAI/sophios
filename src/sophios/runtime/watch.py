"""Runner-neutral live observation (`Watch`): static validation, compilation, staging, and agent control."""
from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from typing import Any, Final

from sophios.doors.cwl.codec import EdamCodec
from sophios.doors.nextflow import NEXTFLOW_CONFIG, NEXTFLOW_SCRIPT, NF_ENGINE_CONFIG
from sophios.doors.protocols import sanitize_ident, workflow_secrets
from sophios.driver import load as load_target
from sophios.kernel import abt, types
from sophios.surface import syntax
from ..diagnostics import Code, Diagnostic, Severity, SophiosError
from ..runners import Cwltool, Nextflow, Runner, RunSettings, Toil, Watch
from . import backends, entrypoints, preflight, setup
from ._bundle import PreparedLowered, lower_for_runtime

DIRECTORY: Final = "watch"
AGENT_FILENAME: Final = "_watch_agent.py"
MANIFEST_FILENAME: Final = "watch.json"
DONE_FILENAME: Final = ".done"
_AGENT_SOURCE: Final = Path(__file__).with_name(AGENT_FILENAME)
_TASK_TYPES: Final = (abt.ExecTask, abt.ScriptTask, abt.OpaqueTask, abt.CodeTask)


@dataclass(frozen=True, slots=True)
class LivePortSpec:
    """Validated live-file binding for one observer input port."""

    pattern: str
    many: bool
    optional: bool
    required: bool
    fmt: str | None
    enc: str | None


@dataclass(frozen=True, slots=True)
class CompiledWatch:
    """Statically validated and pre-compiled `Watch` observer ready to stage and run."""

    name: str
    watch: Watch
    runner: Runner
    lowered: PreparedLowered
    live_ports: Mapping[str, LivePortSpec]
    triggers: tuple[str, ...]
    notes: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class PreparedWatches:
    """Staged watch bundle, runner flags for live work visibility, and runtime context manager."""

    run: RunSettings
    context: AbstractContextManager[None]
    work_dir: Path | None = None
    watch_dir: Path | None = None
    manifest_path: Path | None = None
    agent_path: Path | None = None


def load_watch_file(path: Path) -> tuple[Watch, ...]:
    """Load one or more `Watch` specifications from a `--watch <file.yml>` document."""
    resolved = path.resolve()
    if not resolved.is_file():
        raise SophiosError.error(
            Code.E401,
            f"watch file {str(path)!r} does not exist",
            "Pass an existing YAML file to `--watch`.",
        )
    raw, diags = syntax.parse_yaml(resolved.read_text(encoding="utf-8"), path=str(resolved))
    if diags:
        raise SophiosError(diags)
    items = raw if isinstance(raw, list) else [raw]
    watches: list[Watch] = []
    base = resolved.parent
    for idx, entry in enumerate(items):
        watches.append(_parse_watch_yaml(entry, base, f"{path}[{idx}]" if isinstance(raw, list) else str(path)))
    return tuple(watches)


def _parse_watch_yaml(entry: Any, base: Path, label: str) -> Watch:
    if not isinstance(entry, Mapping):
        raise SophiosError.error(
            Code.E403,
            f"watch specification {label!r} must be a YAML mapping",
            "Write a YAML mapping with `observer:` and `live:` keys.",
        )
    allowed = {"observer", "live", "inputs", "on", "interval", "max_runs", "name"}
    unknown = sorted(str(k) for k in set(entry) - allowed)
    if unknown:
        raise SophiosError.error(
            Code.E403,
            f"watch specification {label!r} has unknown key(s): {', '.join(unknown)}",
            f"Allowed keys are: {', '.join(sorted(allowed))}.",
        )
    if "observer" not in entry or not isinstance(entry["observer"], str) or not entry["observer"].strip():
        raise SophiosError.error(
            Code.E403,
            f"watch specification {label!r} requires a non-empty `observer` path",
            "Set `observer:` to a `.wic`, `.cwl`, or `.nf` workflow or tool path.",
        )
    if "live" not in entry or not isinstance(entry["live"], Mapping) or not entry["live"]:
        raise SophiosError.error(
            Code.E403,
            f"watch specification {label!r} requires a non-empty `live` mapping",
            "Bind at least one observer File port under `live:`.",
        )
    obs_raw = Path(entry["observer"])
    obs_path = obs_raw if obs_raw.is_absolute() else (base / obs_raw)
    obs_ref: Path | str = obs_path if obs_path.exists() else entry["observer"]

    live_map = {str(k): str(v) for k, v in entry["live"].items()}
    raw_inputs = entry.get("inputs") or {}
    if not isinstance(raw_inputs, Mapping):
        raise SophiosError.error(
            Code.E403,
            f"watch specification {label!r}: `inputs` must be a mapping",
            "Pass static inputs as a YAML mapping under `inputs:`.",
        )
    raw_on = entry.get("on")
    on_val: str | tuple[str, ...] | None
    if raw_on is None:
        on_val = None
    elif isinstance(raw_on, str):
        on_val = raw_on
    elif isinstance(raw_on, list) and all(isinstance(x, str) for x in raw_on):
        on_val = tuple(raw_on)
    else:
        raise SophiosError.error(
            Code.E403,
            f"watch specification {label!r}: `on` must be a port name or list of names",
            "Set `on:` to one or more port names from `live:`.",
        )
    interval = entry.get("interval", 60.0)
    max_runs = entry.get("max_runs", 20)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        raise SophiosError.error(
            Code.E403,
            f"watch specification {label!r}: `interval` must be a positive number",
            "Set `interval:` to a positive number of seconds.",
        )
    if isinstance(max_runs, bool) or not isinstance(max_runs, int):
        raise SophiosError.error(
            Code.E403,
            f"watch specification {label!r}: `max_runs` must be a positive integer",
            "Set `max_runs:` to an integer >= 1.",
        )
    name_raw = entry.get("name")
    if name_raw is not None and not isinstance(name_raw, str):
        raise SophiosError.error(
            Code.E403,
            f"watch specification {label!r}: `name` must be a string",
            "Set `name:` to a plain string label.",
        )
    return Watch(
        observer=obs_ref,
        live=live_map,
        inputs=dict(raw_inputs),
        on=on_val,
        interval=float(interval),
        max_runs=max_runs,
        name=name_raw,
    )


def _wrap_task(task: abt.Task) -> abt.Workflow:
    step_name = sanitize_ident(task.name) or "observe"
    call_args = tuple((port.name, abt.Var(port.name)) for port in task.inputs)
    binding = abt.Binding(step_name, abt.CallExpr(task, call_args), abt.StepMeta(step_id=step_name))
    outputs = tuple((port.name, abt.FieldExpr(abt.Var(step_name), port.name)) for port in task.outputs)
    return abt.Workflow(name=task.name, inputs=task.inputs, bindings=(binding,), outputs=outputs)


def _resolve_observer(
    observer: Any,
    *,
    search_dirs: Sequence[Path],
    namespace_dirs: Mapping[str, Sequence[Path]] | None,
) -> tuple[abt.Workflow, Path | None, tuple[Diagnostic, ...]]:
    if isinstance(observer, abt.Workflow):
        return observer, None, ()
    if isinstance(observer, _TASK_TYPES):
        return _wrap_task(observer), None, ()
    to_kernel = getattr(observer, "to_kernel", None)
    if callable(to_kernel):
        kernel = to_kernel()
        if isinstance(kernel, abt.Workflow):
            return kernel, None, ()
        if isinstance(kernel, _TASK_TYPES):
            return _wrap_task(kernel), None, ()
    if isinstance(observer, (str, Path)):
        obs_path = Path(observer)
        base_dir = obs_path.parent.resolve() if obs_path.is_file() else None
        loaded = load_target(
            str(obs_path),
            base_dir=base_dir,
            search_dirs=search_dirs,
            namespace_dirs=namespace_dirs,
        )
        if isinstance(loaded.kernel, abt.Workflow):
            return loaded.kernel, base_dir, loaded.notes
        return _wrap_task(loaded.kernel), base_dir, loaded.notes
    raise SophiosError.error(
        Code.E403,
        f"Watch observer must be a Workflow, Tool, or path, not {observer!r}",
        "Pass a `Workflow`, `Tool`, or path to a `.wic` file as `Watch(observer, ...)`.",
    )


def _inspect_live_type(typ: types.Type, target: str) -> tuple[bool, bool, str | None, str | None] | None:
    """Return `(many, optional, wire_fmt, wire_enc)` if `typ` is `File` or `List(File)` (optionally nullable)."""
    optional = types.is_opt(typ)
    inner = typ.arms["Some"] if optional and isinstance(typ, types.SumT) else typ
    many = False
    if isinstance(inner, types.ListT):
        many = True
        inner = inner.elem
    if not isinstance(inner, types.FileT):
        return None
    wire_fmt = EdamCodec.to_edam(inner.fmt) if target == "cwl" else inner.fmt
    return many, optional, wire_fmt, inner.enc


def _validate_watch_ports(
    watch: Watch,
    wf: abt.Workflow,
    target: str,
) -> tuple[dict[str, LivePortSpec], tuple[str, ...]]:
    errors: list[Diagnostic] = []
    if workflow_secrets(wf):
        errors.append(
            Diagnostic(
                Severity.ERROR,
                Code.E403,
                "Watch observer cannot declare task `secrets`.",
                fix="Remove `secrets` from the observer tool or run it as a standalone workflow.",
            )
        )
    if isinstance(watch.interval, bool) or watch.interval <= 0:
        errors.append(
            Diagnostic(
                Severity.ERROR,
                Code.E403,
                f"Watch interval must be > 0, got {watch.interval!r}",
                fix="Pass a positive number of seconds for `interval=`.",
            )
        )
    if isinstance(watch.max_runs, bool) or watch.max_runs <= 0:
        errors.append(
            Diagnostic(
                Severity.ERROR,
                Code.E403,
                f"Watch max_runs must be >= 1, got {watch.max_runs!r}",
                fix="Pass an integer >= 1 for `max_runs=`.",
            )
        )
    if not watch.live:
        errors.append(
            Diagnostic(
                Severity.ERROR,
                Code.E403,
                f"Watch for {wf.name!r} has no `live` bindings",
                fix="Bind at least one File or List(File) observer input in `live={...}`.",
            )
        )

    ports = {p.name: p for p in wf.inputs}
    live_specs: dict[str, LivePortSpec] = {}
    for port_name, pattern in watch.live.items():
        if port_name not in ports:
            errors.append(
                Diagnostic(
                    Severity.ERROR,
                    Code.E203,
                    f"Watch `live` port {port_name!r} does not exist on observer {wf.name!r}",
                    fix=f"Declared inputs are: {', '.join(ports) or '(none)'}.",
                )
            )
            continue
        if not isinstance(pattern, str) or not pattern.strip():
            errors.append(
                Diagnostic(
                    Severity.ERROR,
                    Code.E403,
                    f"Watch `live[{port_name!r}]` pattern must be a non-empty string, got {pattern!r}",
                    fix="Provide a non-empty glob string such as `'*prod.trr'`.",
                )
            )
            continue
        port = ports[port_name]
        inspected = _inspect_live_type(port.typ, target)
        if inspected is None:
            errors.append(
                Diagnostic(
                    Severity.ERROR,
                    Code.E202,
                    f"Watch `live` port {port_name!r} on {wf.name!r} has type {port.typ!r}, "
                    f"not File or List(File)",
                    fix="Move non-file inputs to `inputs={...}`.",
                )
            )
            continue
        many, optional, wire_fmt, wire_enc = inspected
        required = port.default is None and not optional
        live_specs[port_name] = LivePortSpec(pattern, many, optional, required, wire_fmt, wire_enc)

    assert isinstance(watch.inputs, Mapping)
    for port_name in watch.inputs:
        if port_name not in ports:
            errors.append(
                Diagnostic(
                    Severity.ERROR,
                    Code.E203,
                    f"Watch `inputs` port {port_name!r} does not exist on observer {wf.name!r}",
                    fix=f"Declared inputs are: {', '.join(ports) or '(none)'}.",
                )
            )
        elif port_name in watch.live:
            errors.append(
                Diagnostic(
                    Severity.ERROR,
                    Code.E202,
                    f"Watch port {port_name!r} on {wf.name!r} is bound in both `live` and `inputs`",
                    fix="Bind each observer port in either `live` or `inputs`, not both.",
                )
            )

    if watch.on is None:
        triggers = tuple(watch.live.keys())
    elif isinstance(watch.on, str):
        triggers = (watch.on,)
    else:
        triggers = tuple(watch.on)
    if not triggers and watch.live:
        errors.append(
            Diagnostic(
                Severity.ERROR,
                Code.E403,
                f"Watch `on` for {wf.name!r} cannot be empty",
                fix="Omit `on=` or pass one or more port names from `live=`.",
            )
        )
    for trig in triggers:
        if trig not in watch.live:
            errors.append(
                Diagnostic(
                    Severity.ERROR,
                    Code.E203,
                    f"Watch trigger `on={trig!r}` is not in `live` ({', '.join(watch.live) or 'none'})",
                    fix="Name a port from `live={...}` in `on=`.",
                )
            )

    bound = set(watch.live) | set(watch.inputs)
    for port in wf.inputs:
        if port.default is None and not types.is_opt(port.typ) and port.name not in bound:
            errors.append(
                Diagnostic(
                    Severity.ERROR,
                    Code.E201,
                    f"Watch observer {wf.name!r} is missing required input {port.name!r}",
                    fix=f"Bind {port.name!r} in `live={{...}}` (for run outputs) or `inputs={{...}}`.",
                )
            )

    if errors:
        raise SophiosError(errors)
    return live_specs, triggers


def _observer_runner(watch: Watch, default_runner: Runner) -> Runner:
    if watch.runner is not None:
        return watch.runner
    # Strip cluster/cache flags when defaulting from main runner so observer ticks stay clean and local.
    if isinstance(default_runner, Cwltool):
        return Cwltool(
            container_engine=default_runner.container_engine,
            pull_dir=default_runner.pull_dir,
            remove_entrypoints=default_runner.remove_entrypoints,
            provenance=False,
            quiet=True,
        )
    if isinstance(default_runner, Toil):
        return Toil(
            container_engine=default_runner.container_engine,
            pull_dir=default_runner.pull_dir,
            remove_entrypoints=default_runner.remove_entrypoints,
            provenance=False,
        )
    return Nextflow(container_engine=default_runner.container_engine)


def compile_watches(
    watches: Sequence[Watch],
    *,
    default_runner: Runner,
    root_dir: Path,
    resolve_relative: bool = True,
    local_host: bool = False,
    env: Mapping[str, str] | None = None,
    search_dirs: Sequence[Path] = (),
    namespace_dirs: Mapping[str, Sequence[Path]] | None = None,
) -> tuple[CompiledWatch, ...]:
    """Validate and pre-compile all `Watch` observers up front before launching the main run."""
    compiled: list[CompiledWatch] = []
    taken: set[str] = set()
    for watch in watches:
        obs_wf, obs_base, load_notes = _resolve_observer(
            watch.observer,
            search_dirs=search_dirs,
            namespace_dirs=namespace_dirs,
        )
        obs_runner = _observer_runner(watch, default_runner)
        obs_target = obs_runner.target
        live_specs, triggers = _validate_watch_ports(watch, obs_wf, obs_target)

        base_name = sanitize_ident(watch.name or obs_wf.name) or "watch"
        name = base_name
        suffix = 2
        while name in taken:
            name = f"{base_name}_{suffix}"
            suffix += 1
        taken.add(name)

        eff_root = obs_base if obs_base is not None else root_dir
        nf_engine = obs_runner.container_engine if obs_runner.container_engine in NF_ENGINE_CONFIG else "docker"
        assert isinstance(watch.inputs, Mapping)
        lowered = lower_for_runtime(
            obs_wf,
            target=obs_target,
            inputs=watch.inputs,
            root_dir=eff_root,
            resolve_relative=resolve_relative,
            inline_cwl=(obs_target == "cwl"),
            container_engine=nf_engine,
            local_host=local_host,
            env=env,
            notes=load_notes,
        )
        compiled.append(CompiledWatch(name, watch, obs_runner, lowered, live_specs, triggers, lowered.notes))
    return tuple(compiled)


def _observer_argv_template(
    runner: Runner,
    bundle_dir: Path,
    bundle_root: Path,
    *,
    program: str | None = None,
    disable_pull: bool = True,
    leader_local: bool = True,
) -> tuple[list[str], dict[str, str]]:
    prog = program or preflight.runner_program(runner.program) or runner.program
    if isinstance(runner, Cwltool):
        argv = [
            prog,
            *(["--disable-pull"] if disable_pull else []),
            "--skip-schemas",
            "--relax-path-checks",
            "--enable-ext",
            *backends.container_flags(runner.container_engine),
            "--tmp-outdir-prefix",
            "{work_dir}/o",
            "--outdir",
            "{outdir}",
            *runner.flags,
            str(bundle_root),
            "{inputs_file}",
        ]
        return argv, {}
    if isinstance(runner, Toil):
        batch = ["--batchSystem", "single_machine"] if leader_local and "--batchSystem" not in runner.flags else []
        argv = [
            prog,
            *backends.container_flags(runner.container_engine),
            "--relax-path-checks",
            *batch,
            "--bypass-file-store",
            "--noLinkImports",
            "--disableProgress",
            "--clean",
            "always",
            "--jobStore",
            "file:{work_dir}/jobStore",
            "--workDir",
            "{work_dir}/w",
            "--tmp-outdir-prefix",
            "{work_dir}/o",
            "--outdir",
            "{outdir}",
            *runner.flags,
            str(bundle_root),
            "{inputs_file}",
        ]
        return argv, {}
    argv = [
        prog,
        "-C",
        str(bundle_dir / NEXTFLOW_CONFIG),
        "run",
        str(bundle_dir / NEXTFLOW_SCRIPT),
        "-params-file",
        "{inputs_file}",
        "-work-dir",
        "{work_dir}",
        "-output-dir",
        "{outdir}",
        "-ansi-log",
        "false",
        *runner.flags,
    ]
    return argv, {"NXF_SYNTAX_PARSER": "v2"}


def _manifest_observer(
    item: CompiledWatch,
    bundle_dir: Path,
    bundle_root: Path,
    observer_dir: Path,
    *,
    program: str | None = None,
    disable_pull: bool = True,
    leader_local: bool = True,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    argv_template, base_env = _observer_argv_template(
        item.runner,
        bundle_dir,
        bundle_root,
        program=program,
        disable_pull=disable_pull,
        leader_local=leader_local,
    )
    env = {**base_env, **(extra_env or {})}
    return {
        "name": item.name,
        "target": item.runner.target,
        "live": {
            port: {
                "pattern": spec.pattern,
                "many": spec.many,
                "optional": spec.optional,
                "required": spec.required,
                "format": spec.fmt,
                "encoding": spec.enc,
            }
            for port, spec in item.live_ports.items()
        },
        "on": list(item.triggers),
        "static_inputs": dict(item.lowered.job_inputs),
        "interval": item.watch.interval,
        "max_runs": item.watch.max_runs,
        "cwd": str(observer_dir),
        "argv_template": argv_template,
        "env": env,
    }


def _has_flag(flags: Sequence[str], name: str) -> bool:
    return any(flag == name or flag.startswith(f"{name}=") for flag in flags)


def main_runner_with_work(runner: Runner, work_dir: Path) -> Runner:
    """Attach live-work-dir flags to `runner` so intermediate and active step files remain visible under `work_dir`."""
    if isinstance(runner, Cwltool):
        extra: list[str] = []
        if not _has_flag(runner.flags, "--tmp-outdir-prefix"):
            extra.extend(["--tmp-outdir-prefix", str(work_dir / "o")])
        if not _has_flag(runner.flags, "--tmpdir-prefix"):
            extra.extend(["--tmpdir-prefix", str(work_dir / "t")])
        if not _has_flag(runner.flags, "--leave-tmpdir"):
            extra.append("--leave-tmpdir")
        return runner.evolve(flags=(*runner.flags, *extra))
    if isinstance(runner, Toil):
        extra = []
        if not _has_flag(runner.flags, "--bypass-file-store"):
            extra.append("--bypass-file-store")
        if not _has_flag(runner.flags, "--leave-tmpdir"):
            extra.append("--leave-tmpdir")
        if not _has_flag(runner.flags, "--workDir"):
            extra.extend(["--workDir", str(work_dir / "w")])
        if not _has_flag(runner.flags, "--tmp-outdir-prefix"):
            extra.extend(["--tmp-outdir-prefix", str(work_dir / "o")])
        if not _has_flag(runner.flags, "--tmpdir-prefix"):
            extra.extend(["--tmpdir-prefix", str(work_dir / "t")])
        return runner.evolve(flags=(*runner.flags, *extra))
    return runner


def _stage_local(
    compiled: Sequence[CompiledWatch],
    watch_dir: Path,
    settings: setup.Settings,
) -> tuple[list[tuple[CompiledWatch, Path, Path]], tuple[Path, ...]]:
    staged: list[tuple[CompiledWatch, Path, Path]] = []
    all_docs: list[Path] = []
    for item in compiled:
        bundle_parent = watch_dir / item.name / "bundle"
        backend = backends.backend(item.runner)
        obs_settings = setup.Settings(
            run=RunSettings(item.runner),
            root_dir=settings.root_dir,
            bound=item.lowered.bound_inputs,
            check=settings.check,
            pull=settings.pull,
        )
        written = backend.prepare(item.lowered, bundle_parent, obs_settings)
        if not settings.check and isinstance(item.runner, (Cwltool, Toil)) and item.runner.remove_entrypoints:
            entrypoints.remove_entrypoints(item.runner.container_engine, (item.lowered.artifact,))
            rewritten = replace(
                item.lowered,
                artifact=entrypoints.dockerPull_append_noentrypoint_artifact(item.lowered.artifact),
            )
            written = backend.write(rewritten, bundle_parent, run=RunSettings(item.runner))
        if item.runner.target == "nextflow":
            bundle_dir = backends.nextflow_directory(bundle_parent, written.name)
            bundle_root = bundle_dir / NEXTFLOW_SCRIPT
        else:
            bundle_dir = bundle_parent
            bundle_root = written.documents[0]
        staged.append((item, bundle_dir, bundle_root))
        all_docs.extend(written.documents)
    return staged, tuple(all_docs)


def prepare_local(
    compiled: Sequence[CompiledWatch],
    basepath: Path,
    workflow_name: str,
    settings: setup.Settings,
    *,
    outdir: str,
    env: Mapping[str, str] | None = None,
) -> PreparedWatches:
    """Preflight, stage bundles + `_watch_agent.py` + `watch.json`, and build the local watch context."""
    if not compiled:
        return PreparedWatches(settings.run, nullcontext())
    if settings.check:
        with tempfile.TemporaryDirectory(prefix="sophios-watch-check-") as scratch:
            _stage_local(compiled, Path(scratch) / DIRECTORY, settings)
        return PreparedWatches(settings.run, nullcontext())

    abs_base = basepath.resolve()
    watch_dir = abs_base / DIRECTORY / workflow_name
    work_dir = abs_base / f"work_{workflow_name}"
    updated_runner: Runner
    if isinstance(settings.run.runner, Nextflow):
        live_root = backends.nextflow_directory(abs_base, workflow_name) / "work"
        cleanup_work: Path | None = None
        updated_runner = settings.run.runner
    else:
        live_root = work_dir
        cleanup_work = work_dir
        updated_runner = main_runner_with_work(settings.run.runner, work_dir)
        (work_dir / "w").mkdir(parents=True, exist_ok=True)

    staged, _ = _stage_local(compiled, watch_dir, settings)
    agent_path = watch_dir / AGENT_FILENAME
    watch_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(_AGENT_SOURCE, agent_path)

    search_roots = [str(live_root)]
    if outdir:
        search_roots.append(str(Path(outdir).resolve()))
    if isinstance(updated_runner, Cwltool) and updated_runner.cache_dir:
        search_roots.append(str(Path(updated_runner.cache_dir).resolve()))

    done_file = watch_dir / DONE_FILENAME
    done_file.unlink(missing_ok=True)
    manifest = {
        "watch_dir": str(watch_dir),
        "done_file": str(done_file),
        "poll": 0.5,
        "search_roots": search_roots,
        "observers": [
            _manifest_observer(
                item,
                bundle_dir,
                bundle_root,
                watch_dir / item.name,
                disable_pull=True,
                leader_local=True,
                extra_env=env,
            )
            for item, bundle_dir, bundle_root in staged
        ],
    }
    manifest_path = watch_dir / MANIFEST_FILENAME
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    updated_run = replace(settings.run, runner=updated_runner)
    if settings.run.script_only:
        return PreparedWatches(updated_run, nullcontext(), cleanup_work, watch_dir, manifest_path, agent_path)

    context = run_agent_beside(agent_path, manifest_path, done_file, cleanup_work, env=env)
    return PreparedWatches(updated_run, context, cleanup_work, watch_dir, manifest_path, agent_path)


def run_script_lines(
    main_cmdline: str,
    prepared: PreparedWatches,
) -> str:
    """Wrap `main_cmdline` in a `run.sh` body that launches and tears down `_watch_agent.py` cleanly."""
    if prepared.manifest_path is None or prepared.agent_path is None or prepared.watch_dir is None:
        return main_cmdline
    done_file = prepared.watch_dir / DONE_FILENAME
    lines = [
        f"rm -f {shlex.quote(str(done_file))}",
        f"{shlex.quote(sys.executable)} {shlex.quote(str(prepared.agent_path))} "
        f"{shlex.quote(str(prepared.manifest_path))} &",
        "WATCH_PID=$!",
        "cleanup_watch() {",
        "  code=$?",
        "  if [ \"$code\" -eq 0 ]; then",
        f"    touch {shlex.quote(str(done_file))}",
        "    wait \"$WATCH_PID\" || true",
        "  else",
        "    kill -TERM \"$WATCH_PID\" 2>/dev/null || true",
        "    wait \"$WATCH_PID\" || true",
        "  fi",
        *(
            [f"  rm -rf {shlex.quote(str(prepared.work_dir))}"]
            if prepared.work_dir is not None
            else []
        ),
        "  exit \"$code\"",
        "}",
        "trap cleanup_watch EXIT",
        main_cmdline,
    ]
    return "\n".join(lines) + "\n"


def stage_remote_files(
    compiled: Sequence[CompiledWatch],
    run_dir: str,
    bin_dir: str,
    main_runner: Runner,
    outdir: str,
    workflow_name: str,
) -> tuple[dict[str, str], list[preflight.ContainerImage]]:
    """Render remote `<run>/watch/` files (`_watch_agent.py`, `watch.json`, bundles) and collect images."""
    if not compiled:
        return {}, []
    files: dict[str, str] = {f"{DIRECTORY}/{AGENT_FILENAME}": _AGENT_SOURCE.read_text(encoding="utf-8")}
    images: list[preflight.ContainerImage] = []
    observers: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="sophios-site-watch-") as staging:
        stage_root = Path(staging)
        for item in compiled:
            backend = backends.backend(item.runner)
            obs_stage = stage_root / item.name
            written = backend.write(item.lowered, obs_stage, run=RunSettings(item.runner))
            needs = backend.needs(written.documents, ())
            images.extend(needs.containers)
            for path in sorted(obs_stage.rglob("*")):
                if path.is_file():
                    rel = path.relative_to(obs_stage).as_posix()
                    files[f"{DIRECTORY}/{item.name}/bundle/{rel}"] = path.read_bytes().decode("utf-8")
            remote_bundle = Path(f"{run_dir}/{DIRECTORY}/{item.name}/bundle")
            if item.runner.target == "nextflow":
                bundle_dir = backends.nextflow_directory(remote_bundle, written.name)
                bundle_root = bundle_dir / NEXTFLOW_SCRIPT
            else:
                bundle_dir = remote_bundle
                bundle_root = remote_bundle / written.documents[0].relative_to(obs_stage).as_posix()
            observers.append(
                _manifest_observer(
                    item,
                    bundle_dir,
                    bundle_root,
                    Path(f"{run_dir}/{DIRECTORY}/{item.name}"),
                    program=f"{bin_dir}/{item.runner.name}",
                    disable_pull=False,
                    leader_local=(item.watch.runner is None),
                )
            )

    if main_runner.name == Nextflow.name:
        search_roots = [f"{run_dir}/nextflow_{workflow_name}/work", outdir]
    elif main_runner.name == Toil.name:
        search_roots = [f"{run_dir}/toil/tmp", f"{run_dir}/toil/work", outdir]
    else:
        search_roots = [f"{run_dir}/work", outdir]

    manifest = {
        "watch_dir": f"{run_dir}/{DIRECTORY}",
        "done_file": f"{run_dir}/{DIRECTORY}/{DONE_FILENAME}",
        "poll": 1.0,
        "search_roots": search_roots,
        "observers": observers,
    }
    files[f"{DIRECTORY}/{MANIFEST_FILENAME}"] = json.dumps(manifest, indent=2) + "\n"
    return files, images


@contextmanager
def run_agent_beside(
    agent_path: Path,
    manifest_path: Path,
    done_file: Path,
    cleanup_work: Path | None,
    *,
    env: Mapping[str, str] | None = None,
) -> Iterator[None]:
    """Run `_watch_agent.py` beside the main runner; flush final tick on exit 0 or cancel on error."""
    child_env = {**os.environ, **(env or {})}
    proc = subprocess.Popen(
        [sys.executable, str(agent_path), str(manifest_path)],
        env=child_env,
        start_new_session=True,
    )
    cancelled = False
    try:
        yield
    except BaseException:
        cancelled = True
        raise
    finally:
        try:
            if cancelled:
                if proc.poll() is None:
                    proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(timeout=15.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            else:
                done_file.touch()
                proc.wait()
        finally:
            if cleanup_work is not None:
                shutil.rmtree(cleanup_work, ignore_errors=True)
