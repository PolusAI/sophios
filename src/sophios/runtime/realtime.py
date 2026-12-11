"""Real-time sidecar analysis (`cwl_subinterpreter` in 0.0.1 workflows) run beside `cwltool`."""
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, replace
from functools import partial
import json
import os
from pathlib import Path
import re
import subprocess as sub
import sys
import tempfile
import threading
import time
from typing import Any, Final

import yaml

from sophios.doors import legacy
from sophios.doors.legacy.parse import InlineLiteral
from sophios.doors.legacy.wire import RealtimeDecl
from sophios.doors.protocols import sanitize_ident
from sophios.driver import CompositeResolver
from sophios.kernel import abt
from ..diagnostics import Code, Diagnostic, Locator, Severity, SophiosError, SourceSpan
from ..runners import Cwltool, RunSettings
from . import entrypoints, preflight, setup
from ._bundle import (
    PreparedLowered,
    cwl_containers_from_files,
    lower_for_runtime,
    write_cwl_bundle,
)
from .backends import container_flags
from .preflight import ContainerImage

type Yaml = dict[str, Any]
type Command = Callable[[Path, Path, Path, Path], list[str]]

DIRECTORY: Final = "realtime"
DEFAULT_INTERVAL: Final = 60
_INPUTS: Final = {
    "file_pattern": "string",
    "cwl_tool": "string",
    "max_times": "int",
    "interval": "int?",
    "config": "Any",
}
_REQUIRED: Final = ("file_pattern", "cwl_tool", "max_times", "config")
_JOB_KEY: Final = re.compile(r"[0-9a-f]{32}")
_RUN: Final = re.compile(r"run-(\d+)")


def _as_decls(declarations: tuple[object, ...]) -> tuple[RealtimeDecl, ...]:
    return tuple(d for d in declarations if isinstance(d, RealtimeDecl))


def refused(declarations: tuple[object, ...], who: str) -> tuple[Diagnostic, ...]:
    """Emit `E404` for each real-time declaration step when invoked under an execution path (`who`) that forbids it."""
    return tuple(
        Diagnostic(
            Severity.ERROR,
            Code.E404,
            f"step {decl.step_id!r} declares a real-time analysis, which runs only beside a synchronous cwltool run "
            f"on this machine and which {who} never runs",
            fix="Run synchronously with `cwltool` on this machine, or remove the `cwl_subinterpreter` step.",
            span=decl.span,
            locator=Locator(workflow=decl.workflow, step_id=decl.step_id),
        )
        for decl in _as_decls(declarations)
    )


def unwritable(declarations: tuple[object, ...]) -> tuple[Diagnostic, ...]:
    """Emit `E301` for each real-time declaration step: a current `.wic` file has no word for one."""
    return tuple(
        Diagnostic(
            Severity.ERROR,
            Code.E301,
            f"step {decl.step_id!r} declares a real-time analysis, which a current `.wic` file cannot say",
            fix="Keep this workflow in the old format, or remove the `cwl_subinterpreter` step before converting it.",
            span=decl.span,
            locator=Locator(workflow=decl.workflow, step_id=decl.step_id),
        )
        for decl in _as_decls(declarations)
    )


@dataclass(frozen=True, slots=True)
class Declaration:
    """Validated real-time analysis declaration."""

    document: str
    analysis: str
    file_pattern: str
    max_times: int
    interval: int
    config: dict[str, Any]
    span: SourceSpan | None = None


def read(declarations: tuple[object, ...]) -> tuple[Declaration, ...]:
    """Validate `declarations`, raising `SophiosError` (`E403`) on malformed parameters."""
    errors: list[Diagnostic] = []
    parsed: list[Declaration] = []
    for decl in _as_decls(declarations):
        one = _parse_decl(decl, errors)
        if one is not None:
            parsed.append(one)
    if errors:
        raise SophiosError(errors)
    return tuple(parsed)


def _parse_decl(decl: RealtimeDecl, errors: list[Diagnostic]) -> Declaration | None:
    before = len(errors)

    def problem(port: str, message: str) -> None:
        errors.append(
            Diagnostic(
                Severity.ERROR,
                Code.E403,
                f"real-time analysis step {decl.step_id!r}: {message}",
                fix="Provide valid `!ii` literals for `file_pattern`, `cwl_tool`, `max_times`, and `config`.",
                span=decl.span,
                locator=Locator(workflow=decl.workflow, step_id=decl.step_id, port=port),
            )
        )

    values: dict[str, Any] = {}
    for port, raw_val in decl.inputs.items():
        if port not in _INPUTS:
            problem(port, f"{port} is not one of its ports: {', '.join(_INPUTS)}.")
        elif isinstance(raw_val, InlineLiteral):
            values[port] = _plain(raw_val.value)
        else:
            problem(port, f"{port} must be a literal written with !ii.")
    for req in _REQUIRED:
        if req not in decl.inputs:
            problem(req, f"{req} is required.")
    if len(errors) > before:
        return None

    for port in ("file_pattern", "cwl_tool"):
        if not isinstance(values[port], str) or not values[port]:
            problem(port, f"{port} must be a non-empty string, not {values[port]!r}.")
    max_times = _positive_int(values["max_times"])
    if max_times is None:
        problem("max_times", f"max_times must be a positive integer, not {values['max_times']!r}.")
    interval = _positive_int(values.get("interval", DEFAULT_INTERVAL))
    if interval is None:
        problem("interval", f"interval must be a positive whole number of seconds, not {values['interval']!r}.")
    if not isinstance(values["config"], dict):
        problem("config", f"config must be a mapping, not {values['config']!r}.")
    if len(errors) > before or max_times is None or interval is None:
        return None
    return Declaration(
        decl.workflow,
        str(values["cwl_tool"]),
        str(values["file_pattern"]),
        max_times,
        interval,
        dict(values["config"]),
        decl.span,
    )


def _plain(value: Any) -> Any:
    if isinstance(value, InlineLiteral):
        return _plain(value.value)
    if hasattr(value, "tag") and getattr(getattr(value, "tag", None), "value", None) == "!ii":
        inner = getattr(value, "value", value)
        return _plain(dict(value) if isinstance(value, dict) else list(value) if isinstance(value, list) else inner)
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value)
    return value if isinstance(value, int) and value > 0 else None


@dataclass(frozen=True, slots=True)
class Analysis:
    """Compiled sidecar analysis ready to write under `<basepath>/realtime/<name>/`."""

    name: str
    declaration: Declaration
    lowered: PreparedLowered
    diagnostics: tuple[Diagnostic, ...] = ()


def for_run(
    run: RunSettings,
    declarations: tuple[object, ...],
    *,
    search_dirs: Sequence[Path] = (),
    namespace_dirs: Mapping[str, Sequence[Path]] | None = None,
    legacy_policy: legacy.InferencePolicy | None = None,
    running: bool = False,
) -> tuple[Analysis, ...]:
    """Compile declared real-time analyses when running under `cwltool`; skip with notice on other runners."""
    if not declarations:
        return ()
    if not isinstance(run.runner, Cwltool):
        if running:
            print(
                f"Real-time analysis needs cwltool; {run.runner.name} runs the workflow without it.",
                file=sys.stderr,
            )
        return ()
    return compile_analyses(
        declarations,
        search_dirs=search_dirs,
        namespace_dirs=namespace_dirs,
        legacy_policy=legacy_policy,
    )


def _hoist_analysis_literals(wf: abt.Workflow) -> abt.Workflow:
    """Hoist inline `Lit` call arguments in `wf` (and nested subworkflows) into top-level `PortDecl` defaults."""
    used: set[str] = {p.name for p in wf.inputs} | {b.var for b in wf.bindings}
    extra_ports: list[abt.PortDecl] = []

    def fresh(hint: str) -> str:
        cand = sanitize_ident(hint) or "in"
        if cand not in used:
            used.add(cand)
            return cand
        idx = 2
        while f"{cand}_{idx}" in used:
            idx += 1
        out = f"{cand}_{idx}"
        used.add(out)
        return out

    def extract_lit(arg: abt.Expr, fallback_t: Any) -> tuple[abt.Val, Any] | None:
        if isinstance(arg, abt.Lit):
            return arg.value, arg.of if arg.of is not None else fallback_t
        if isinstance(arg, abt.WidenExpr) and isinstance(arg.expr, abt.Lit):
            return arg.expr.value, arg.to_type
        if isinstance(arg, abt.InjExpr) and arg.label == "Some":
            inner_t = arg.as_type.arms.get("Some", fallback_t)
            sub = extract_lit(arg.payload, inner_t)
            if sub is not None:
                return abt.InjVal("Some", sub[0]), arg.as_type
        return None

    def rewrite_expr(expr: abt.Expr, prefix: str) -> abt.Expr:
        if isinstance(expr, abt.CallExpr):
            target = expr.target
            call_args = dict(expr.args)
            if isinstance(target, abt.Workflow):
                hoisted_child = _hoist_analysis_literals(target)
                old_names = {p.name for p in target.inputs}
                for cp in hoisted_child.inputs:
                    if cp.name not in old_names and cp.default is not None:
                        call_args[cp.name] = abt.Lit(cp.default, cp.typ)
                target = hoisted_child
            port_types = {p.name: p.typ for p in target.inputs}
            new_args: list[tuple[str, abt.Expr]] = []
            for pname, arg in call_args.items():
                expected_t = port_types.get(pname)
                lit_pair = extract_lit(arg, expected_t)
                if lit_pair is not None and lit_pair[1] is not None:
                    val, typ = lit_pair
                    kname = fresh(f"{prefix}__{pname}")
                    extra_ports.append(abt.PortDecl(kname, typ, default=val))
                    new_args.append((pname, abt.Var(kname)))
                else:
                    new_args.append((pname, rewrite_expr(arg, f"{prefix}__{pname}")))
            return abt.CallExpr(target, tuple(new_args))
        if isinstance(expr, abt.MapExpr):
            return abt.MapExpr(expr.binder, rewrite_expr(expr.body, prefix), rewrite_expr(expr.over, prefix))
        return expr

    new_bindings = tuple(abt.Binding(b.var, rewrite_expr(b.expr, b.meta.step_id), b.meta) for b in wf.bindings)
    if not extra_ports:
        return wf
    return replace(wf, inputs=(*wf.inputs, *extra_ports), bindings=new_bindings)


def compile_analyses(
    declarations: tuple[object, ...],
    *,
    search_dirs: Sequence[Path] = (),
    namespace_dirs: Mapping[str, Sequence[Path]] | None = None,
    legacy_policy: legacy.InferencePolicy | None = None,
) -> tuple[Analysis, ...]:
    """Compile each validated `Declaration` as a one-step 0.0.1 workflow through `CompositeResolver`."""
    analyses: list[Analysis] = []
    taken: set[str] = set()
    for decl in read(declarations):
        name = decl.document
        suffix = 2
        while name in taken:
            name = f"{decl.document}_{suffix}"
            suffix += 1
        taken.add(name)

        wrapper_text = _dump_wrapper_wic(decl)
        virtual_name = f"{Path(decl.analysis).stem}_only.wic"
        resolver = CompositeResolver(
            base_dir=None,
            search_dirs=search_dirs,
            namespace_dirs=namespace_dirs,
            legacy_policy=legacy_policy,
        )
        lres = legacy.load_legacy_wic(
            wrapper_text,
            virtual_name,
            resolver,
            policy=legacy_policy or legacy.InferencePolicy(),
            is_root=True,
        )
        errors = [d for d in lres.diagnostics if d.severity is Severity.ERROR]
        if errors or lres.workflow is None:
            raise SophiosError(
                Diagnostic(
                    Severity.ERROR,
                    Code.E403,
                    f"real-time analysis {decl.analysis!r} does not compile: {d.message}",
                    fix=d.fix or "Fix errors in the referenced real-time analysis workflow or tool.",
                    span=decl.span,
                )
                for d in errors
            )
        hoisted_wf = _hoist_analysis_literals(lres.workflow)
        lowered = lower_for_runtime(hoisted_wf, target="cwl")
        notes = tuple(d for d in lres.diagnostics if d.severity is Severity.NOTE)
        analyses.append(Analysis(name, decl, lowered, notes))
    return tuple(analyses)


def _dump_wrapper_wic(declaration: Declaration) -> str:
    analysis = declaration.analysis
    if analysis.endswith(".wic"):
        wrapper: dict[str, Any] = {
            "steps": [{"id": analysis}],
            "wic": {"steps": {f"(1, {analysis})": {"wic": {"steps": declaration.config}}}},
        }
    else:
        wrapper = {"steps": [{**declaration.config, "id": analysis}]}
    raw_yaml = yaml.safe_dump(wrapper, sort_keys=False)
    return _tag_in_literals(declaration, wrapper, raw_yaml)


def _tag_in_literals(declaration: Declaration, wrapper: dict[str, Any], fallback_yaml: str) -> str:
    del declaration, fallback_yaml

    class _IiTag:
        def __init__(self, val: Any) -> None:
            self.val = val

    class _Dumper(yaml.SafeDumper):
        pass

    def _rep_ii(dumper: yaml.SafeDumper, data: _IiTag) -> yaml.Node:
        node = dumper.represent_data(data.val)
        node.tag = "!ii"
        return node

    _Dumper.add_representer(_IiTag, _rep_ii)

    def _wrap_in(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {
                k: ({pk: _IiTag(pv) for pk, pv in v.items()} if k == "in" and isinstance(v, dict) else _wrap_in(v))
                for k, v in obj.items()
            }
        if isinstance(obj, list):
            return [_wrap_in(it) for it in obj]
        return obj

    return yaml.dump(_wrap_in(wrapper), Dumper=_Dumper, sort_keys=False)


def manifest_path(basepath: Path, workflow_name: str) -> Path:
    """Path to `<basepath>/<workflow_name>.realtime.json`."""
    return basepath / f"{workflow_name}.realtime.json"


def documents(analyses: tuple[Analysis, ...], basepath: Path) -> list[Path]:
    """Root CWL file paths for each analysis under `<basepath>/realtime/<name>/`."""
    return [basepath / DIRECTORY / a.name / a.lowered.artifact.root_file for a in analyses]


@dataclass(frozen=True, slots=True)
class Plan:
    """Written sidecar analysis plan watched by `Watcher`."""

    name: str
    analysis: str
    file_pattern: str
    max_times: int
    interval: float
    cwl: Path
    inputs: Path
    root_dir: Path
    declared_at: str


def write(analyses: tuple[Analysis, ...], basepath: Path, workflow_name: str, root_dir: Path) -> tuple[Plan, ...]:
    """Write compiled sidecar analyses and `<workflow>.realtime.json` manifest under `basepath`."""
    manifest = manifest_path(basepath, workflow_name)
    if not analyses:
        manifest.unlink(missing_ok=True)
        return ()
    plans: list[Plan] = []
    for analysis, cwl_path in zip(analyses, documents(analyses, basepath)):
        written_root = write_cwl_bundle(analysis.lowered, cwl_path.parent)
        decl = analysis.declaration
        decl_at = f"{decl.span.path}:{decl.span.line}:{decl.span.col}" if decl.span else decl.document
        plans.append(
            Plan(
                analysis.name,
                decl.analysis,
                decl.file_pattern,
                decl.max_times,
                decl.interval,
                written_root.absolute(),
                written_root.with_name(f"{written_root.stem}_inputs.yml").absolute(),
                root_dir.absolute(),
                decl_at,
            )
        )
    manifest.write_text(
        json.dumps(
            [
                {
                    "name": plan.name,
                    "analysis": plan.analysis,
                    "file_pattern": plan.file_pattern,
                    "max_times": plan.max_times,
                    "interval": plan.interval,
                    "cwl": str(plan.cwl.relative_to(basepath.absolute())),
                    "inputs": str(plan.inputs.relative_to(basepath.absolute())),
                    "root_dir": str(plan.root_dir),
                    "declared_at": plan.declared_at,
                }
                for plan in plans
            ],
            indent=2,
        ),
        encoding="utf-8",
    )
    return tuple(plans)


@dataclass(frozen=True, slots=True)
class Beside:
    """Sidecar runtime context manager and updated `RunSettings` (ensuring `cachedir` is enabled)."""

    run: RunSettings
    context: AbstractContextManager[None]


def prepare(
    analyses: tuple[Analysis, ...],
    basepath: Path,
    workflow_name: str,
    settings: setup.Settings,
    env: Mapping[str, str],
) -> Beside:
    """Write `analyses`, pull their container images, and construct the sidecar `Beside` watcher context."""
    if not settings.check:
        return watch(_ready(analyses, basepath, workflow_name, settings), settings.run, env)
    with tempfile.TemporaryDirectory(prefix="sophios-check-") as scratch:
        _ready(analyses, Path(scratch), workflow_name, settings)
    return Beside(settings.run, nullcontext())


def _ready(
    analyses: tuple[Analysis, ...],
    basepath: Path,
    workflow_name: str,
    settings: setup.Settings,
) -> tuple[Plan, ...]:
    write_here = partial(write, basepath=basepath, workflow_name=workflow_name, root_dir=settings.root_dir)
    plans = write_here(analyses)
    if not analyses:
        return plans
    written = documents(analyses, basepath)
    preflight.ready(
        written,
        settings.run,
        containers=lambda: tuple(
            ContainerImage(
                pull=r["pull"],
                image_id=r["image_id"],
                load=r["load"],
                import_=r["import_"],
                build=r["build"],
            )
            for r in cwl_containers_from_files(written)
        ),
        pulling=settings.pull and not settings.check,
    )
    if settings.check or not settings.run.runner.remove_entrypoints:
        return plans
    entrypoints.remove_entrypoints(
        settings.run.runner.container_engine,
        tuple(a.lowered.artifact for a in analyses),
    )
    rewritten = tuple(
        replace(
            a,
            lowered=replace(a.lowered, artifact=entrypoints.dockerPull_append_noentrypoint_artifact(a.lowered.artifact)),
        )
        for a in analyses
    )
    return write_here(rewritten)


def watch(plans: tuple[Plan, ...], run: RunSettings, env: Mapping[str, str]) -> Beside:
    """Wrap `plans` in a `watching` context manager, defaulting `cwltool` `cachedir` to `'cachedir'`."""
    if not plans:
        return Beside(run, nullcontext())
    if run.generate_run_script:
        print("Real-time analysis runs only with --run_local; run.sh runs the workflow without it.", file=sys.stderr)
        return Beside(run, nullcontext())
    runner = run.runner
    if not runner.cachedir:
        runner = runner.evolve(cachedir="cachedir")
        print(f"Real-time analysis watches the runner's cache, so cwltool caches in {runner.cachedir}/")
    context = watching(
        plans,
        Path(runner.cachedir).absolute(),
        cwltool_command(runner.container_engine),
        env={**os.environ, **env},
    )
    return Beside(replace(run, runner=runner), context)


def cwltool_command(container_engine: str) -> Command:
    """Return a subprocess command builder invoking `cwltool.main.run()`."""

    def argv(cwl: Path, job: Path, outdir: Path, cachedir: Path) -> list[str]:
        return [
            sys.executable,
            "-c",
            "import sys, cwltool.main; sys.exit(cwltool.main.run())",
            "--disable-pull",
            "--skip-schemas",
            "--relax-path-checks",
            "--enable-ext",
            *container_flags(container_engine),
            "--cachedir",
            str(cachedir),
            "--outdir",
            str(outdir),
            str(cwl),
            str(job),
        ]

    return argv


@contextmanager
def watching(
    plans: tuple[Plan, ...],
    cachedir: Path,
    command: Command,
    env: Mapping[str, str] | None = None,
) -> Iterator[None]:
    """Run one background `Watcher` thread per plan while the main workflow executes."""
    watchers = [Watcher(plan, cachedir, command, env=env) for plan in plans]
    for watcher in watchers:
        watcher.start()
    try:
        yield
        for watcher in watchers:
            watcher.finish()
    except BaseException:
        for watcher in watchers:
            watcher.cancel()
        raise


class Watcher:
    """Polls `cwltool` job cache directories and runs a sidecar analysis as watched files change."""

    def __init__(
        self,
        plan: Plan,
        cachedir: Path,
        command: Command,
        *,
        env: Mapping[str, str] | None = None,
        poll: float = 2.0,
    ) -> None:
        self.plan = plan
        self._cachedir = cachedir.absolute()
        self._dir = self._cachedir / DIRECTORY / plan.name
        self._command = command
        self._env = dict(env) if env is not None else None
        self._poll = poll
        self._since = 0
        self._ours: set[str] = set()
        self._done: set[str] = set()
        self._failed: list[str] = []
        self._matches: dict[Path, tuple[int, int]] = {}
        self._snapshot: dict[Path, tuple[int, int]] = {}
        self._last_start: float | None = None
        self._reported: set[str] = set()
        self.runs = 0
        self._earlier_runs = 0
        self.succeeded = 0
        self._ending = threading.Event()
        self._cancelled = threading.Event()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._loop, name=f"realtime-{plan.name}", daemon=True)

    def _say(self, message: str) -> None:
        print(f"real-time analysis {self.plan.name} ({self.plan.analysis}): {message}", flush=True)

    def start(self) -> None:
        """Touch start marker and launch background polling thread."""
        self._dir.mkdir(parents=True, exist_ok=True)
        self._earlier_runs = max(
            (int(m[1]) for path in self._dir.iterdir() if (m := _RUN.fullmatch(path.stem))),
            default=0,
        )
        marker = self._dir / "started"
        marker.touch()
        self._since = marker.stat().st_mtime_ns
        self._say(
            f"runs when files matching {self.plan.file_pattern!r} change, at most {self.plan.max_times} "
            f"times and at least {self.plan.interval:g} s apart; outputs and logs in {self._dir}"
        )
        self._thread.start()

    def finish(self) -> None:
        """Perform final due analysis run after main workflow completion and join thread."""
        self._ending.set()
        self._wake.set()
        self._thread.join()

    def cancel(self) -> None:
        """Terminate any active sidecar analysis immediately and join thread."""
        self._cancelled.set()
        self._wake.set()
        self._thread.join()

    def _loop(self) -> None:
        while not self._cancelled.is_set():
            ending = self._ending.is_set()
            finished = self._scan()
            if ending:
                self._final(finished)
                break
            if self.runs < self.plan.max_times - 1:
                if finished:
                    self._run(f"the job that wrote {finished[0].name} finished")
                elif self._changed() and (
                    self._last_start is None or time.monotonic() - self._last_start >= self.plan.interval
                ):
                    self._run(f"{self._changed()[0].name} changed")
            self._wake.clear()
            if not (self._ending.is_set() or self._cancelled.is_set()):
                self._wake.wait(self._poll)
        self._say(f"{self.runs} runs, {self.succeeded} succeeded")

    def _final(self, finished: list[Path]) -> None:
        if self._failed:
            self._say(f"no final run: the job that wrote {self._failed[0]} failed")
        elif (finished or self._changed()) and self.runs < self.plan.max_times:
            self._run("the workflow finished")

    def _changed(self) -> list[Path]:
        return sorted(path for path, stat in self._matches.items() if self._snapshot.get(path) != stat)

    def _job_dirs(self) -> list[os.DirEntry[str]]:
        try:
            with os.scandir(self._cachedir) as entries:
                return [entry for entry in entries if _JOB_KEY.fullmatch(entry.name) and entry.is_dir()]
        except FileNotFoundError:
            return []

    def _scan(self) -> list[Path]:
        succeeded: list[Path] = []
        for entry in self._job_dirs():
            try:
                if entry.name in self._done or entry.stat().st_mtime_ns < self._since:
                    continue
            except FileNotFoundError:
                continue
            self._ours.add(entry.name)
            status = self._status(entry.name)
            matches = self._match(Path(entry.path))
            if status:
                self._done.add(entry.name)
                if matches and status == "success":
                    succeeded.extend(matches)
                elif matches:
                    self._failed.append(matches[0].name)
        return succeeded

    def _status(self, key: str) -> str:
        path = self._cachedir / f"{key}.status"
        try:
            if path.stat().st_mtime_ns < self._since:
                return ""
            return path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return ""

    def _match(self, job_dir: Path) -> list[Path]:
        hits: list[Path] = []
        try:
            for path in job_dir.rglob(self.plan.file_pattern):
                stat = path.stat()
                if path.is_file():
                    self._matches[path] = (stat.st_size, stat.st_mtime_ns)
                    hits.append(path)
        except FileNotFoundError:
            pass
        return sorted(hits)

    def _run(self, reason: str) -> None:
        self._last_start = time.monotonic()
        job = self._job()
        if job is None:
            return
        self._snapshot = dict(self._matches)
        self.runs += 1
        number = self._earlier_runs + self.runs
        run = self._dir / f"run-{number:03d}"
        run.with_suffix(".yml").write_text(json.dumps(job, indent=2), encoding="utf-8")
        log = run.with_suffix(".log")
        argv = self._command(self.plan.cwl, run.with_suffix(".yml"), run, self._dir / "cache")
        with log.open("w", encoding="utf-8") as stream, sub.Popen(
            argv, stdout=stream, stderr=sub.STDOUT, cwd=self._dir, env=self._env
        ) as child:
            code = self._wait(child)
        if code is None:
            self._say(f"run {number} ({reason}) cancelled; log: {log}")
        elif code == 0:
            self.succeeded += 1
            self._say(f"run {number} ({reason}) finished in {time.monotonic() - self._last_start:.0f} s")
        else:
            self._say(f"run {number} ({reason}) failed with exit code {code}; log: {log}")

    def _wait(self, child: "sub.Popen[bytes]") -> int | None:
        while True:
            try:
                return child.wait(timeout=0.2)
            except sub.TimeoutExpired:
                if self._cancelled.is_set():
                    child.terminate()
                    try:
                        child.wait(timeout=10)
                    except sub.TimeoutExpired:
                        child.kill()
                        child.wait()
                    return None

    def _job(self) -> Yaml | None:
        job = yaml.safe_load(self.plan.inputs.read_text(encoding="utf-8")) or {}
        missing: list[str] = []

        def resolve(value: Any) -> Any:
            if isinstance(value, dict) and value.get("class") == "File":
                raw_loc = value.get("location") or value.get("path")
                if isinstance(raw_loc, str):
                    hit = self._find(raw_loc)
                    if hit is None:
                        missing.append(raw_loc)
                        return value
                    return {**{k: v for k, v in value.items() if k != "path"}, "location": str(hit)}
            if isinstance(value, dict):
                return {key: resolve(item) for key, item in value.items()}
            if isinstance(value, list):
                return [resolve(item) for item in value]
            return value

        resolved: Yaml = resolve(job)
        for location in missing:
            self._once(
                location,
                f"skipped a run: no job of this run wrote {Path(location).name}, no earlier "
                f"job in {self._cachedir} did, and it is not in {self.plan.root_dir} "
                f"(declared at {self.plan.declared_at})",
            )
        return None if missing else resolved

    def _find(self, location: str) -> Path | None:
        basename = Path(location).name
        ours = [path for key in sorted(self._ours) for path in (self._cachedir / key).rglob(basename) if path.is_file()]
        jobs = sorted({path.relative_to(self._cachedir).parts[0] for path in ours})
        if len(jobs) > 1:
            self._once(
                basename,
                f"{basename} was written by {len(jobs)} jobs of this run ({', '.join(jobs)}); using the newest",
            )
        if not ours:
            ours = [
                path
                for entry in self._job_dirs()
                if entry.name not in self._ours
                for path in Path(entry.path).rglob(basename)
                if path.is_file()
            ]
        if ours:
            return max(ours, key=lambda path: path.stat().st_mtime_ns)
        project = self.plan.root_dir / location
        return project if project.is_file() else None

    def _once(self, key: str, message: str) -> None:
        if key not in self._reported:
            self._reported.add(key)
            self._say(message)
