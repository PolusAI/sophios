"""Real-time analysis, which only the CWL target run by cwltool runs: compile each declared analysis once, and run it
beside the workflow.

A `cwl_subinterpreter` step is carried out of the graph unread (`sophios.ir.declared`). `for_run` reads what each
declares, for cwltool alone, and compiles each analysis as a one-step workflow; `prepare` writes it under
`<basepath>/realtime/<name>/`, with a manifest `<basepath>/<workflow>.realtime.json`, makes its images ready, and
returns what runs beside the workflow. While cwltool runs the workflow with a `--cachedir`, a `Watcher` per analysis
runs it on the host as the files it watches change in this run's job directories, when the job holding them
finishes, and once more when the workflow ends.

Watching is polling, on purpose: inotify and its kin miss changes on network
filesystems and container mounts, which is where long jobs write.
"""
import json
import os
import re
import subprocess as sub
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any, Final

import yaml

from .. import compiler, frontdoor
from ..cwl import emit, io
from ..cwl.artifacts import CompilationArtifact
from ..cwl.containers import cwl_containers
from ..ir.declared import RunDeclaration
from ..lang.diagnostics import Diagnostic, Diagnostics, Locator, Severity, SophiosError
from ..lang.error_codes import SophiosErrorCode
from ..lang.nodes import InlineLiteral, Value
from ..lang.spans import SourceSpan
from ..lang.values import FileValue, write_value
from ..utils_yaml import Key
from ..lang.aliases import Yaml
from ..wic_types import Tools
from . import entrypoints, preflight, setup
from .backends import container_flags
from ..ir.inputs import output_target_inputs
from ..runners import Cwltool, RunSettings

#: The directory, under the base path and under the cachedir, that holds each analysis's files.
DIRECTORY: Final = 'realtime'

#: Seconds between two runs triggered by a watched file changing, unless the declaration says otherwise.
DEFAULT_INTERVAL: Final = 60

#: The ports a declaration step has, with their CWL types; `interval` alone is optional.
_INPUTS: Final = {'file_pattern': 'string', 'cwl_tool': 'string', 'max_times': 'int', 'interval': 'int?',
                  'config': 'Any'}
_REQUIRED: Final = ('file_pattern', 'cwl_tool', 'max_times', 'config')


def declaration_document() -> dict[str, Value]:
    """The tool document a `cwl_subinterpreter` step loads as, so the Python API knows its inputs."""
    return {
        'cwlVersion': 'v1.0',
        'class': 'CommandLineTool',
        'baseCommand': 'false',
        'inputs': {port: {'type': type_} for port, type_ in _INPUTS.items()},
        'outputs': {},
    }


def refused(declarations: tuple[RunDeclaration, ...], who: str) -> tuple[Diagnostic, ...]:
    """`api008` at each declaration step: `who` never runs a real-time analysis."""
    return tuple(Diagnostic(
        Severity.ERROR, SophiosErrorCode.REALTIME_NOT_ASYNC,
        f'step {declaration.step!r} declares a real-time analysis, which runs only beside a cwltool run on this '
        f'machine and which {who} never runs; run the workflow with cwltool here, or remove the step',
        declaration.span, Locator(step=declaration.step, index=declaration.index)) for declaration in declarations)


@dataclass(frozen=True, slots=True)
class Declaration:
    """One real-time analysis, as its declaration step wrote it.

    `config` is plain data: the `!ii` a value carried inside it is unwrapped,
    because everything in it is a literal.
    """

    #: The name of the workflow the declaration step sits in.
    document: str
    #: The tool or `.wic` to run, as `cwl_tool` names it.
    analysis: str
    file_pattern: str
    max_times: int
    interval: int
    #: A `.wic` analysis's `wic: steps:` mapping, or a tool step's own keys (`{in: ...}`).
    config: dict[str, Value]
    span: SourceSpan | None = None


def read(declarations: tuple[RunDeclaration, ...]) -> tuple[Declaration, ...]:
    """The analysis each declaration step declares.

    Raises:
        SophiosError: `wic044` at each port of each declaration that is not well formed, all at once.
    """
    diagnostics = Diagnostics()
    found = []
    for declaration in declarations:
        read_one = _declaration(declaration, diagnostics)
        if read_one is not None:
            found.append(read_one)
    if diagnostics.has_errors:
        raise SophiosError(diagnostics)
    return tuple(found)


def _declaration(declaration: RunDeclaration, diagnostics: Diagnostics) -> Declaration | None:
    """What `declaration` declares, or None after recording why it cannot be read."""
    before = len(diagnostics)

    def problem(port: str, message: str) -> None:
        diagnostics.error(SophiosErrorCode.REALTIME_DECLARATION,
                          f'real-time analysis step {declaration.step!r}: {message}', declaration.span,
                          Locator(step=declaration.step, index=declaration.index, port=port))

    values = _literals(declaration, problem)
    if len(diagnostics) > before:
        return None

    for port in ('file_pattern', 'cwl_tool'):
        if not isinstance(values[port], str) or not values[port]:
            problem(port, f'{port} must be a non-empty string, not {values[port]!r}.')
    max_times = _positive_int(values['max_times'])
    if max_times is None:
        problem('max_times', f"max_times must be a positive integer such as '20', not {values['max_times']!r}.")
    interval = _positive_int(values.get('interval', DEFAULT_INTERVAL))
    if interval is None:
        problem('interval', f"interval must be a positive whole number of seconds, not {values['interval']!r}.")
    if not isinstance(values['config'], dict):
        problem('config', "config must be a mapping: the analysis's `wic: steps:` entries for a .wic, "
                f"or the step's own keys such as `in:` for a tool; not {values['config']!r}.")
    match values['cwl_tool'], values['file_pattern'], values['config']:
        case str() as tool, str() as pattern, dict() as config if (
                len(diagnostics) == before and max_times is not None and interval is not None):
            return Declaration(declaration.document, tool, pattern, max_times, interval, config, declaration.span)
    return None


def _literals(declaration: RunDeclaration, problem: Callable[[str, str], None]) -> dict[str, Value]:
    """Each port's literal, plain; `problem` is told of each port that is unknown, not a literal, or missing."""
    values: dict[str, Value] = {}
    for port, value in declaration.inputs:
        if port not in _INPUTS:
            problem(port, f'{port} is not one of its ports: {", ".join(_INPUTS)}.')
        elif isinstance(value, InlineLiteral):
            values[port] = _plain(value.value)
        else:
            problem(port, f'{port} must be a literal, written with !ii: Sophios reads it when it compiles.')
    bound = {port for port, _ in declaration.inputs}
    for port in _REQUIRED:
        if port not in bound:
            problem(port, f'{port} is required.')
    return values


def _plain(value: Value) -> Value:
    """`value` with every `!ii` inside it, tagged or desugared, replaced by the value it carries."""
    match value:
        case InlineLiteral(value=inner):
            return _plain(inner)
        case FileValue():
            return _plain(write_value(value))
        case dict() if set(value) == {Key.INLINE_INPUT}:
            return _plain(value[Key.INLINE_INPUT])
        case dict():
            return {key: _plain(item) for key, item in value.items()}
        case list():
            return [_plain(item) for item in value]
    return value


def _positive_int(value: object) -> int | None:
    """`value` as a positive int, accepting the digit strings the corpus writes; None if it is not one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value)
    return value if isinstance(value, int) and value > 0 else None


@dataclass(frozen=True, slots=True)
class Analysis:
    """A declaration with its analysis compiled, under the name its files are kept by."""

    name: str
    declaration: Declaration
    artifact: CompilationArtifact
    output_targets: frozenset[str]
    diagnostics: tuple[Diagnostic, ...] = ()


# pylint: disable-next=too-many-arguments
def for_run(run: RunSettings, declarations: tuple[RunDeclaration, ...], yml_paths: dict[str, dict[str, Path]],
            tools: Tools, settings: compiler.CompileSettings, *, running: bool) -> tuple[Analysis, ...]:
    """The analyses `run` runs beside the workflow: each declared one, compiled, when cwltool runs it; else none,
    without reading the declarations, and a line on stderr says so where the workflow is `running`.

    Raises:
        SophiosError: `wic044`, as `compile_analyses` raises it.
    """
    if not declarations:
        return ()
    if not isinstance(run.runner, Cwltool):
        if running:
            print(f'Real-time analysis needs cwltool; {run.runner.name} runs the workflow without it.',
                  file=sys.stderr)
        return ()
    return compile_analyses(declarations, yml_paths, tools, settings)


def compile_analyses(declarations: tuple[RunDeclaration, ...],
                     yml_paths: dict[str, dict[str, Path]], tools: Tools,
                     settings: compiler.CompileSettings) -> tuple[Analysis, ...]:
    """Read each declaration, and compile its analysis once, as a one-step workflow.

    Raises:
        SophiosError: `wic044` as `read` raises it; or at the declaration, carrying each of the analysis's own
            diagnostics, when an analysis does not compile.
    """
    analyses: list[Analysis] = []
    taken: set[str] = set()
    for declaration in read(declarations):
        name = declaration.document
        suffix = 2
        while name in taken:
            name, suffix = f'{declaration.document}_{suffix}', suffix + 1
        taken.add(name)
        source = yaml.dump(_wrapper(declaration), Dumper=io.NoAliasDumper, sort_keys=False, line_break='\n')
        try:
            bundle = frontdoor.bundle_from_source(source, f'{Path(declaration.analysis).stem}_only', yml_paths, tools)
            result = compiler.compile_source(bundle, settings)
        except SophiosError as e:
            raise SophiosError(Diagnostic(
                Severity.ERROR, SophiosErrorCode.REALTIME_DECLARATION,
                f'real-time analysis {declaration.analysis!r} does not compile: {diagnostic}',
                declaration.span) for diagnostic in e.diagnostics) from e
        view = compiler.resolved_view(result)
        analyses.append(Analysis(name, declaration, emit.artifact_tree(view),
                                 frozenset(output_target_inputs(view)), tuple(result.diagnostics)))
    return tuple(analyses)


def _wrapper(declaration: Declaration) -> Yaml:
    """The one-step workflow that runs `declaration`'s analysis, configured by its `config`.

    Every `in:` value is a literal: a plain string there would otherwise be read as
    an edge, and a file is named by its basename, found when the analysis runs.
    """
    analysis = declaration.analysis
    config = _literal_inputs(declaration.config)
    if analysis.endswith('.wic'):
        return {'steps': [{'id': analysis}], 'wic': {'steps': {f'(1, {analysis})': {'wic': {'steps': config}}}}}
    # id last, so a config carrying its own `id` cannot retarget the step.
    return {'steps': [{**config, 'id': analysis}]}


def _literal_inputs(config: Any) -> Any:
    """`config` with every value of every `in:` mapping in it made an inline literal."""
    match config:
        case dict():
            return {key: ({port: {Key.INLINE_INPUT: value} for port, value in item.items()}
                          if key == 'in' and isinstance(item, dict) else _literal_inputs(item))
                    for key, item in config.items()}
        case list():
            return [_literal_inputs(item) for item in config]
    return config


def manifest_path(basepath: Path, workflow_name: str) -> Path:
    """Where `write` records the analyses of `workflow_name`, beside its compiled CWL."""
    return basepath / f'{workflow_name}.realtime.json'


def documents(analyses: tuple[Analysis, ...], basepath: Path) -> list[Path]:
    """The root CWL file of each analysis, as `write` writes it."""
    return [basepath / DIRECTORY / analysis.name / f'{analysis.artifact.name}.cwl' for analysis in analyses]


@dataclass(frozen=True, slots=True)
class Plan:  # pylint: disable=too-many-instance-attributes
    """One analysis to run beside the workflow, with the files `write` wrote for it."""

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
    """Write each analysis under `<basepath>/realtime/<name>/` and the manifest that lists them.

    With no analyses there is no manifest, and one an earlier compile wrote is removed.

    Args:
        root_dir (Path): The root workflow's directory, where an analysis input that no step
            wrote is looked for, as the main run stages its own inputs.

    Returns:
        The plan of each analysis, which `watch` is given to run them.
    """
    manifest = manifest_path(basepath, workflow_name)
    if not analyses:
        manifest.unlink(missing_ok=True)
        return ()
    plans = []
    for analysis, cwl in zip(analyses, documents(analyses, basepath)):
        io.write_artifacts_to_disk(analysis.artifact, cwl.parent, output_targets=analysis.output_targets)
        declaration = analysis.declaration
        plans.append(Plan(analysis.name, declaration.analysis, declaration.file_pattern, declaration.max_times,
                          declaration.interval, cwl.absolute(),
                          cwl.with_name(f'{analysis.artifact.name}_inputs.yml').absolute(), root_dir.absolute(),
                          str(declaration.span) if declaration.span else declaration.document))
    manifest.write_text(json.dumps([{
        'name': plan.name,
        'analysis': plan.analysis,
        'file_pattern': plan.file_pattern,
        'max_times': plan.max_times,
        'interval': plan.interval,
        'cwl': str(plan.cwl.relative_to(basepath.absolute())),
        'inputs': str(plan.inputs.relative_to(basepath.absolute())),
        'root_dir': str(plan.root_dir),
        'declared_at': plan.declared_at,
    } for plan in plans], indent=2), encoding='utf-8')
    return tuple(plans)


@dataclass(frozen=True, slots=True)
class Beside:
    """What runs beside the workflow: the run it needs, and the context the runner is started and ended in."""

    run: RunSettings
    context: AbstractContextManager[None]


def prepare(analyses: tuple[Analysis, ...], basepath: Path, workflow_name: str, settings: setup.Settings,
            env: Mapping[str, str]) -> Beside:
    """Write `analyses` beside the workflow `workflow_name` under `basepath`, make their images ready, and say what
    runs beside it, with `env` on top of this process's environment.

    A check (`settings.check`) writes them into a temporary directory instead, removed when the check ends, and
    nothing runs beside it.

    Raises:
        SophiosError: What the pre-flight found in the way of the analyses, before their images are pulled; the
            workflow's own images are ready by then.
    """
    if not settings.check:
        return watch(_ready(analyses, basepath, workflow_name, settings), settings.run, env)
    with tempfile.TemporaryDirectory(prefix='sophios-check-') as scratch:
        _ready(analyses, Path(scratch), workflow_name, settings)
    return Beside(settings.run, nullcontext())


def _ready(analyses: tuple[Analysis, ...], basepath: Path, workflow_name: str,
           settings: setup.Settings) -> tuple[Plan, ...]:
    """`prepare`, writing under `basepath`: the plans of what it wrote."""
    write_here = partial(write, basepath=basepath, workflow_name=workflow_name, root_dir=settings.root_dir)
    plans = write_here(analyses)
    if not analyses:
        return plans
    written = documents(analyses, basepath)
    preflight.ready(written, settings.run, containers=lambda: cwl_containers(written),
                    pulling=settings.pull and not settings.check)
    if settings.check or not settings.run.runner.remove_entrypoints:
        return plans
    artifacts = tuple(analysis.artifact for analysis in analyses)
    entrypoints.remove_entrypoints(settings.run.runner.container_engine, artifacts)
    # The images are built from the ones the pre-flight pulled, so the rewrite is written over the first write.
    rewritten = tuple(replace(analysis, artifact=entrypoints.dockerPull_append_noentrypoint_artifact(analysis.artifact))
                      for analysis in analyses)
    return write_here(rewritten)


def watch(plans: tuple[Plan, ...], run: RunSettings, env: Mapping[str, str]) -> Beside:
    """A `watching` of `plans` for `run`, with `env` on top of this process's environment: cwltool then caches, in
    `cachedir/` unless told where, and a line says so. A run script runs none, and a line on stderr says so."""
    if not plans:
        return Beside(run, nullcontext())
    if run.generate_run_script:
        print('Real-time analysis runs only with --run_local; run.sh runs the workflow without it.', file=sys.stderr)
        return Beside(run, nullcontext())
    runner = run.runner
    if not runner.cachedir:
        runner = runner.evolve(cachedir='cachedir')
        print(f"Real-time analysis watches the runner's cache, so cwltool caches in {runner.cachedir}/")
    context = watching(plans, Path(runner.cachedir).absolute(), cwltool_command(runner.container_engine),
                       env={**os.environ, **env})
    return Beside(replace(run, runner=runner), context)


#: The argv that runs an analysis: (its CWL, its job file, the output dir, its own cachedir) -> argv.
Command = Callable[[Path, Path, Path, Path], list[str]]

#: A cwltool job directory's name: the md5 of the job's cache key.
_JOB_KEY: Final = re.compile(r'[0-9a-f]{32}')

#: The stem of an analysis run's output directory, job file and log.
_RUN: Final = re.compile(r'run-(\d+)')


def cwltool_command(container_engine: str) -> Command:
    """cwltool in a subprocess, with the run's container engine `container_engine`.

    Its images were pulled with the workflow's, so it does not pull; it keeps no provenance.
    This interpreter's cwltool, and not `python -m cwltool`, which exits 0 whatever happened.
    """
    def argv(cwl: Path, job: Path, outdir: Path, cachedir: Path) -> list[str]:
        return [sys.executable, '-c', 'import sys, cwltool.main; sys.exit(cwltool.main.run())',
                '--disable-pull', '--skip-schemas', '--relax-path-checks', '--enable-ext',
                *container_flags(container_engine), '--cachedir', str(cachedir), '--outdir', str(outdir),
                str(cwl), str(job)]
    return argv


@contextmanager
def watching(plans: tuple[Plan, ...], cachedir: Path, command: Command,
             env: Mapping[str, str] | None = None) -> Iterator[None]:
    """Run a `Watcher` for each plan while the body runs the workflow.

    When the body returns, each watcher does its final run and stops. When it raises,
    Ctrl-C included, each running analysis is terminated before the exception goes on.
    """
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


class Watcher:  # pylint: disable=too-many-instance-attributes
    """Runs one analysis as the files it watches change in this run's cwltool job directories.

    cwltool runs a job in `<cachedir>/<key>/`, recreating that directory when it runs the
    job and leaving it alone on a cache hit, and writes `<cachedir>/<key>.status` when the
    job ends. Against the mtime of a marker touched at `start` (the filesystem's clock, so
    right on NFS), a job directory is *of this run* when its mtime is at or after the
    marker, and *finished* when its status file is too and holds a status. Only this run's
    unfinished directories are searched for `file_pattern`, so a reused cachedir costs one
    `stat` per old entry per poll.

    An analysis runs when a watched file changed and `interval` seconds have passed since
    the last run started; at once when a job holding a watched file finishes; and once more
    when the workflow ends, if anything changed since the last run and no job holding a
    watched file failed. Runs triggered while the workflow runs stop at `max_times - 1`, so
    the final run always fits. A failed analysis is a line, never the workflow's outcome.
    """

    def __init__(self, plan: Plan, cachedir: Path, command: Command, *,
                 env: Mapping[str, str] | None = None, poll: float = 2.0) -> None:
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
        self._thread = threading.Thread(target=self._loop, name=f'realtime-{plan.name}', daemon=True)

    def _say(self, message: str) -> None:
        print(f'real-time analysis {self.plan.name} ({self.plan.analysis}): {message}', flush=True)

    def start(self) -> None:
        """Mark the start of this run and start watching. Runs are numbered after an earlier workflow run's."""
        self._dir.mkdir(parents=True, exist_ok=True)
        self._earlier_runs = max((int(match[1]) for path in self._dir.iterdir()
                                  if (match := _RUN.fullmatch(path.stem))), default=0)
        marker = self._dir / 'started'
        marker.touch()
        self._since = marker.stat().st_mtime_ns
        self._say(f'runs when files matching {self.plan.file_pattern!r} change, at most {self.plan.max_times} '
                  f'times and at least {self.plan.interval:g} s apart; outputs and logs in {self._dir}')
        self._thread.start()

    def finish(self) -> None:
        """The workflow ended: do the final run if it is due, and stop. Waits for that run."""
        self._ending.set()
        self._wake.set()
        self._thread.join()

    def cancel(self) -> None:
        """Stop now, terminating a running analysis."""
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
                    self._run(f'the job that wrote {finished[0].name} finished')
                elif self._changed() and (self._last_start is None
                                          or time.monotonic() - self._last_start >= self.plan.interval):
                    self._run(f'{self._changed()[0].name} changed')
            # Cleared before the flags are read: a finish or cancel after this wakes the wait.
            self._wake.clear()
            if not (self._ending.is_set() or self._cancelled.is_set()):
                self._wake.wait(self._poll)
        self._say(f'{self.runs} runs, {self.succeeded} succeeded')

    def _final(self, finished: list[Path]) -> None:
        if self._failed:
            self._say(f'no final run: the job that wrote {self._failed[0]} failed')
        elif (finished or self._changed()) and self.runs < self.plan.max_times:
            self._run('the workflow finished')

    def _changed(self) -> list[Path]:
        """The watched files that changed since the last run started, by path."""
        return sorted(path for path, stat in self._matches.items() if self._snapshot.get(path) != stat)

    def _job_dirs(self) -> list[os.DirEntry[str]]:
        """Every cwltool job directory in the cachedir, old and new."""
        try:
            with os.scandir(self._cachedir) as entries:
                return [entry for entry in entries if _JOB_KEY.fullmatch(entry.name) and entry.is_dir()]
        except FileNotFoundError:
            return []

    def _scan(self) -> list[Path]:
        """Record the watched files in this run's unfinished jobs; return those of jobs that just succeeded."""
        succeeded: list[Path] = []
        for entry in self._job_dirs():
            try:
                if entry.name in self._done or entry.stat().st_mtime_ns < self._since:
                    continue
            except FileNotFoundError:  # cwltool is recreating it
                continue
            self._ours.add(entry.name)
            status = self._status(entry.name)
            matches = self._match(Path(entry.path))
            if status:
                self._done.add(entry.name)
                if matches and status == 'success':
                    succeeded.extend(matches)
                elif matches:
                    self._failed.append(matches[0].name)
        return succeeded

    def _status(self, key: str) -> str:
        """The status cwltool wrote for job `key` in this run; empty while it runs."""
        path = self._cachedir / f'{key}.status'
        try:
            if path.stat().st_mtime_ns < self._since:
                return ''
            return path.read_text(encoding='utf-8').strip()
        except FileNotFoundError:
            return ''

    def _match(self, job_dir: Path) -> list[Path]:
        """Record each file in `job_dir` that `file_pattern` matches, and return them."""
        found = []
        try:
            for path in job_dir.rglob(self.plan.file_pattern):
                stat = path.stat()
                if path.is_file():
                    self._matches[path] = (stat.st_size, stat.st_mtime_ns)
                    found.append(path)
        except FileNotFoundError:  # the job is being recreated or its files moved
            pass
        return sorted(found)

    def _run(self, reason: str) -> None:
        self._last_start = time.monotonic()
        job = self._job()
        if job is None:
            return
        self._snapshot = dict(self._matches)
        self.runs += 1
        number = self._earlier_runs + self.runs
        run = self._dir / f'run-{number:03d}'
        run.with_suffix('.yml').write_text(json.dumps(job, indent=2), encoding='utf-8')
        log = run.with_suffix('.log')
        argv = self._command(self.plan.cwl, run.with_suffix('.yml'), run, self._dir / 'cache')
        with log.open('w', encoding='utf-8') as stream, \
                sub.Popen(argv, stdout=stream, stderr=sub.STDOUT, cwd=self._dir, env=self._env) as child:
            code = self._wait(child)
        if code is None:
            self._say(f'run {number} ({reason}) cancelled; log: {log}')
        elif code == 0:
            self.succeeded += 1
            self._say(f'run {number} ({reason}) finished in {time.monotonic() - self._last_start:.0f} s')
        else:
            self._say(f'run {number} ({reason}) failed with exit code {code}; log: {log}')

    def _wait(self, child: 'sub.Popen[bytes]') -> int | None:
        """The child's exit code, or None after terminating it on `cancel`."""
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
        """The analysis's job, each File pointed at the file it names; None if one is nowhere."""
        job = yaml.safe_load(self.plan.inputs.read_text(encoding='utf-8')) or {}
        missing: list[str] = []

        def resolve(value: Any) -> Any:
            match value:
                case {'class': 'File', 'location': str() as location}:
                    found = self._find(location)
                    if found is None:
                        missing.append(location)
                        return value
                    return {**{key: item for key, item in value.items() if key != 'path'}, 'location': str(found)}
                case dict():
                    return {key: resolve(item) for key, item in value.items()}
                case list():
                    return [resolve(item) for item in value]
            return value

        resolved: Yaml = resolve(job)
        for location in missing:
            self._once(location, f'skipped a run: no job of this run wrote {Path(location).name}, no earlier '
                       f'job in {self._cachedir} did, and it is not in {self.plan.root_dir} '
                       f'(declared at {self.plan.declared_at})')
        return None if missing else resolved

    def _find(self, location: str) -> Path | None:
        """Where the file the job names as `location` is, newest first: this run's jobs, earlier jobs, the project."""
        basename = Path(location).name
        ours = [path for key in sorted(self._ours) for path in (self._cachedir / key).rglob(basename)
                if path.is_file()]
        jobs = sorted({path.relative_to(self._cachedir).parts[0] for path in ours})
        if len(jobs) > 1:
            self._once(basename, f'{basename} was written by {len(jobs)} jobs of this run ({", ".join(jobs)}); '
                       'using the newest')
        if not ours:
            ours = [path for entry in self._job_dirs() if entry.name not in self._ours
                    for path in Path(entry.path).rglob(basename) if path.is_file()]
        if ours:
            return max(ours, key=lambda path: path.stat().st_mtime_ns)
        project = self.plan.root_dir / location
        return project if project.is_file() else None

    def _once(self, key: str, message: str) -> None:
        if key not in self._reported:
            self._reported.add(key)
            self._say(message)
