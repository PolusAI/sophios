"""Running a workflow on this machine: the one path every front door takes.

A front door describes the run as a `backends.RunRequest`; `run` starts the runner its
backend launches as a child process, streams what it prints, and reports how it ended.
`start` returns the `RunHandle` that `run` waits on, which `Workflow.start()` hands to its caller.
"""
import atexit
import json
import logging
import os
import shlex
import signal
import stat
import subprocess as sub
import sys
import threading
import time
import traceback
import warnings
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from collections.abc import Mapping, Sequence
from typing import Any, Final, IO

from .. import auto_gen_header, diagnostics, runners
from ..doors.protocols import cwl_secret_ports, workflow_secrets
from ..kernel import abt
from . import backends, preflight, setup, watch
from ._bundle import lower_for_runtime
from .backends import Backend, Launch, RunRequest
from .status import RunResult, RunState, RunStatus, StepStatus, WorkflowRunError

type Json = dict[str, Any]


def generate_run_script(cmdline: str, dest: Path = Path('run.sh')) -> None:
    """Write the executable runner command script to `dest` without invoking it."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open(mode='w', encoding='utf-8') as f:
        f.write('#!/bin/bash -e\n')
        f.write(auto_gen_header)
        f.write(cmdline)
    st = os.stat(dest)
    os.chmod(dest, st.st_mode | stat.S_IEXEC)


#: What an exit status means on its own (shell conventions), said after it.
_STATUS_MEANS: Final = {
    126: 'its command could not be executed (not executable, or built for another platform)',
    127: "its command was not found: the tool's baseCommand is not installed in its container image, "
         'or on this machine for a tool with none',
    137: 'it was killed, usually for running out of memory: give the container engine more memory '
         '(Docker Desktop: Settings, Resources), or the step less input',
}


def _failure_lines(failed: Mapping[str, int | str | None]) -> list[str]:
    """One line per failed step: who, how it ended, what that means, where its messages are."""
    if not failed:
        return ['Failure! Above, the first ERROR line, or the error the runner itself raised, says why the run failed.']
    lines = []
    for job, ended in failed.items():
        means: str | None
        if isinstance(ended, int):
            how, means = f'exited with status {ended}', _STATUS_MEANS.get(ended)
        elif ended is not None:
            how, means = f'was ended by {ended}', _STATUS_MEANS[137] if ended == 'SIGKILL' else None
        else:
            how, means = 'could not run, or its outputs could not be collected', None
        lines.append(f"Failure! step '{job}' {how}" + (f', which means {means}' if means else '')
                     + '. Its own messages are above, under its name.')
    return lines


def log_path(request: RunRequest) -> Path:
    """The file a run's two streams are written to, as they come: `<basepath>/run_<workflow>.log`."""
    return request.basepath / f'run_{request.workflow_name}.log'


#: How long a runner asked to stop has to stop the containers it started before it is killed.
STOP_GRACE_SECONDS: Final = 30.0


def _feed_stdin(pipe: IO[bytes], payload: bytes) -> None:
    with suppress(BrokenPipeError, OSError):
        pipe.write(payload)
    with suppress(OSError):
        pipe.close()


def _spawn(launched: Launch) -> sub.Popen[bytes]:
    """Start `launched` with its streams piped, in its own session, where a terminal's Ctrl-C does not reach it:
    Sophios stops it.

    The program is this Python environment's own when it has one (`preflight.runner_program`). POSIX
    only: no runner runs on Windows, and the pre-flight stops a run there first (`PLATFORM_LACKS_RUNNERS`).
    """
    if sys.platform == 'win32':
        raise AssertionError('the pre-flight stops a run on Windows')
    executable = preflight.runner_program(launched.argv[0])
    if launched.stdin is None:
        return sub.Popen(launched.argv, executable=executable, env=dict(launched.env), cwd=launched.cwd,
                         stdin=sub.DEVNULL, stdout=sub.PIPE, stderr=sub.PIPE, start_new_session=True)
    proc = sub.Popen(launched.argv, executable=executable, env=dict(launched.env), cwd=launched.cwd,
                     stdin=sub.PIPE, stdout=sub.PIPE, stderr=sub.PIPE, start_new_session=True)
    assert proc.stdin is not None
    threading.Thread(target=_feed_stdin, args=(proc.stdin, launched.stdin), daemon=True).start()
    return proc


#: Runs beside every runner, in a session of its own, reading a pipe only Sophios writes to. When
#: Sophios ends, however it ends (a signal, `kill -9`, a crash), the pipe closes with nothing written,
#: or, if something Sophios forked still holds the pipe, the watcher's parent is no longer Sophios. Then
#: the watcher stops the runner's session: SIGTERM, then SIGKILL if it has not stopped within the grace.
#: A byte written first means the run is over, and the watcher leaves without touching anything.
_WATCHER: Final = """
import os, select, signal, sys, time
group, grace, sophios = int(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3])
while os.getppid() == sophios:
    if select.select([0], [], [], 0.5)[0]:
        if os.read(0, 1):
            sys.exit(0)
        break
try:
    os.killpg(group, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        time.sleep(0.1)
        os.killpg(group, 0)
    os.killpg(group, signal.SIGKILL)
except (ProcessLookupError, PermissionError):
    pass
"""


def _watch(runner: sub.Popen[bytes]) -> sub.Popen[bytes]:
    """Start the watcher that stops `runner`'s session if this process ends before the run does."""
    return sub.Popen([sys.executable, '-I', '-c', _WATCHER, str(runner.pid), str(STOP_GRACE_SECONDS), str(os.getpid())],
                     stdin=sub.PIPE, stdout=sub.DEVNULL, stderr=sub.DEVNULL, start_new_session=True)


@dataclass(slots=True)
class _Streams:
    """What the runner printed, as the run goes: echoed, written to the log, and its stdout kept."""

    log: IO[str]
    stdout: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)
    error: BaseException | None = None

    def pump(self, stream: IO[bytes], name: str) -> None:
        """Copy `stream` line by line to `sys.<name>` and to the log, until the runner closes it."""
        try:
            for raw in iter(stream.readline, b''):
                line = raw.decode('utf-8', errors='replace')
                echo = getattr(sys, name)
                echo.write(line)
                echo.flush()
                with self.lock:
                    self.log.write(line)
                    self.log.flush()
                    if name == 'stdout':
                        self.stdout.append(line)
        except Exception as error:
            self.error = error
            for _ in iter(stream.readline, b''):   # keep draining, so the runner never blocks on a full pipe
                pass
        finally:
            stream.close()


class RunHandle:
    """A run whose runner is a child of this process, for as long as this process lives.

    Made started, by `start` (`Workflow.start()`), never by calling the class. There is
    no detaching from it: when the interpreter exits with the run still going, the run
    is cancelled. `wait` blocks until it ends and returns its status, `collect` its result,
    raising for a run that did not complete; `status`, `logs` and `outputs` say where it
    is without blocking; `cancel` stops it, as Ctrl-C during `wait` does. Every method
    may be called from any thread.
    """

    def __init__(self, request: RunRequest, backend: Backend, launched: Launch) -> None:
        """Start the run; ``Workflow.start()`` does this, so a script never calls the class itself."""
        self._request = request
        self._backend = backend
        self._launch = launched
        self._log = log_path(request).absolute()
        self._status = RunStatus(RunState.QUEUED)
        self._process: sub.Popen[bytes] | None = None
        self._watcher: sub.Popen[bytes] | None = None
        self._streams: _Streams | None = None
        self._readers: list[threading.Thread] = []
        self._beside: AbstractContextManager[None] | None = None
        self._settle_lock = threading.Lock()
        self._start()

    def _start(self) -> None:
        """Start the runner, and what the request runs beside it.

        A runner that cannot be started is a FAILED run, its traceback in `error_<workflow>.txt`.
        """
        print('Running ' + shlex.join(self._launch.argv), flush=True)
        self._beside = self._request.beside
        self._beside.__enter__()
        started_at = datetime.now()
        try:
            self._log.parent.mkdir(parents=True, exist_ok=True)
            self._streams = _Streams(self._log.open('w', encoding='utf-8'))
            self._process = _spawn(self._launch)
            self._watcher = _watch(self._process)
        except Exception as error:
            reason = f'the runner could not be started: {error}'
            if self._process is not None:   # started, with nothing to stop it should this process end
                self._kill(self._process)
                self._process.wait()
                self._process = None
                reason = f'the runner was stopped: the watcher that stops it if Sophios ends could not start: {error}'
            self._unsupervised(error)
            if self._streams is not None:
                self._streams.log.close()
            self._stop_watching(cancelled=True)
            for line in _failure_lines({}):
                print(line, file=sys.stderr)
            self._status = RunStatus(RunState.FAILED, reason, started_at, datetime.now(), exit_code=1)
            return
        self._status = RunStatus(RunState.RUNNING, started_at=started_at)
        atexit.register(self._end_with_interpreter)
        try:
            assert self._process.stdout is not None and self._process.stderr is not None
            self._readers = [threading.Thread(target=self._streams.pump, args=(pipe, name), daemon=True)
                             for pipe, name in ((self._process.stdout, 'stdout'), (self._process.stderr, 'stderr'))]
            for reader in self._readers:
                reader.start()
        except KeyboardInterrupt:
            self.cancel()
            raise

    def _end_with_interpreter(self) -> None:
        """As the interpreter exits, cancel the run if its runner is still going, so nothing outlives it;
        report on a runner that has exited, so what runs beside it ends and its log is closed."""
        if self._process is not None and self._process.poll() is None:
            print('Python is exiting before the run ended, so it is cancelled.', file=sys.stderr)
        self.cancel()

    def _unsupervised(self, error: BaseException) -> None:
        """Say that Sophios could not start or follow the runner; keep the traceback in `error_<workflow>.txt`."""
        name = self._request.workflow_name
        print('Failed to execute', self._request.basepath / name)
        print(error)
        print(f'See error_{name}.txt for detailed technical information.')
        # Do not display a nasty stack trace to the user; hide it in a file.
        with open(f'error_{name}.txt', mode='w', encoding='utf-8') as f:
            traceback.print_exception(error, file=f)

    def _stop_watching(self, *, cancelled: bool) -> None:
        """Leave what runs beside the runner: as it ends, or at once when the run was cancelled."""
        beside = self._beside
        self._beside = None
        if beside is None:
            return
        if cancelled:
            interrupt = KeyboardInterrupt()
            beside.__exit__(KeyboardInterrupt, interrupt, None)
        else:
            beside.__exit__(None, None, None)

    def _join_readers(self, deadline: float | None = None) -> None:
        """Wait until the runner's streams are read to their end.

        Raises:
            TimeoutError: `deadline` has passed with the runner exited and its output still being read.
        """
        try:
            for reader in self._readers:
                while reader.is_alive():
                    reader.join(_slice(deadline))
        except TimeoutError:
            raise TimeoutError('the runner has exited and its output is still being read; wait again') from None

    def wait(self, timeout: float | None = None) -> RunStatus:
        """Block until the run ends, and return its status; once it has, the same status at once.

        A run that FAILED or was CANCELLED is returned as one: nothing is raised for it.

        Args:
            timeout: How many seconds to wait at most; None waits as long as the run takes.

        Returns:
            RunStatus: How the run ended: COMPLETED, FAILED or CANCELLED.

        Raises:
            TimeoutError: The run had not ended within `timeout` seconds. It goes on.
            KeyboardInterrupt: On Ctrl-C, after the runner was stopped (`cancel`).
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            if self._process is not None:
                while self._process.poll() is None:
                    with suppress(sub.TimeoutExpired):
                        self._process.wait(_slice(deadline))
                self._join_readers(deadline)
        except KeyboardInterrupt:
            self.cancel()
            raise
        return self._settle()

    def collect(self, timeout: float | None = None) -> RunResult:
        """`wait`, then the run's result: a run that did not complete is raised, not returned.

        Args:
            timeout: As `wait` takes it.

        Returns:
            RunResult: The COMPLETED run's outputs, output directory and log file.

        Raises:
            WorkflowRunError: The run FAILED or was CANCELLED, as its `reason` says. Its `exit_code` is the runner's.
            TimeoutError: The run had not ended within `timeout` seconds. It goes on.
            KeyboardInterrupt: On Ctrl-C, after the runner was stopped (`cancel`).
        """
        status = self.wait(timeout)
        assert status.exit_code is not None
        if status.state is not RunState.COMPLETED:
            assert status.reason is not None
            raise WorkflowRunError(
                self._request.workflow_name,
                status.exit_code,
                status.reason,
                steps=status.steps,
                log_file=self._log,
            )
        return RunResult(status.state, status.outputs, Path(self._launch.outdir), self._log,
                         status.exit_code, self._request.diagnostics)

    def status(self) -> RunStatus:
        """Where the run is now, without blocking. A runner that has exited, its output read to the end,
        is reported on, as `wait` does; while something it started still holds its output, it is RUNNING."""
        if self._process is not None and self._process.poll() is not None \
                and not any(reader.is_alive() for reader in self._readers):
            return self._settle()
        return self._status

    def logs(self) -> str:
        """Everything the runner has printed so far, both streams as they came: the run log's text."""
        try:
            return self._log.read_text(encoding='utf-8', errors='replace')
        except FileNotFoundError:
            return ''

    def outputs(self) -> Json | None:
        """The workflow's output object, once the run COMPLETED; else None."""
        return self.status().outputs

    def cancel(self) -> bool:
        """Stop the runner and what runs beside it, and mark the run CANCELLED.

        A runner that has already exited is reported on as it ended, COMPLETED or FAILED, as `wait` does.
        On POSIX the runner is sent SIGTERM, on which cwltool stops the containers it started,
        and killed with everything it started when it has not exited within `STOP_GRACE_SECONDS`.

        Returns:
            bool: True when this call cancelled the run, or it was CANCELLED already; False when it
            had ended COMPLETED or FAILED, which it stays. As `concurrent.futures.Future.cancel`.
        """
        # Held throughout, so a `wait` in another thread reports the run CANCELLED and not FAILED.
        with self._settle_lock:
            process = self._process
            if process is None or self._status.state not in (RunState.QUEUED, RunState.RUNNING):
                return self._status.state is RunState.CANCELLED
            running = process.poll() is None
            if running:
                try:
                    process.send_signal(signal.SIGTERM)
                    process.wait(STOP_GRACE_SECONDS)
                except (sub.TimeoutExpired, KeyboardInterrupt):
                    self._kill(process)
                    process.wait()
            # Whatever the runner left in its session, which would also keep its streams open.
            self._kill(process)
            self._release_watcher()
            self._join_readers()
            if not running:
                self._settle_locked()
                return False
            if self._streams is not None:
                self._streams.log.close()
            self._stop_watching(cancelled=True)
            atexit.unregister(self._end_with_interpreter)
            print("Interrupted; the runner's processes were terminated.", file=sys.stderr)
            self._status = RunStatus(RunState.CANCELLED, 'cancelled: the runner was stopped',
                                     self._status.started_at, datetime.now(), exit_code=process.returncode)
            return True

    def _release_watcher(self) -> None:
        """Tell the watcher the run is over, so it leaves the runner's session alone."""
        watcher, self._watcher = self._watcher, None
        if watcher is None:
            return
        assert watcher.stdin is not None
        with suppress(OSError):  # it has gone already
            watcher.stdin.write(b'.')
            watcher.stdin.close()
        watcher.wait()

    @staticmethod
    def _kill(process: sub.Popen[bytes]) -> None:
        """Kill the runner and every process left in its session."""
        if sys.platform == 'win32':
            raise AssertionError('the pre-flight stops a run on Windows')
        with suppress(ProcessLookupError, PermissionError):  # nothing is left in it
            os.killpg(process.pid, signal.SIGKILL)

    def _settle(self) -> RunStatus:
        """Report on a runner that has exited, once: its outcome, the end of what runs beside it, the summary lines."""
        with self._settle_lock:
            return self._settle_locked()

    def _settle_locked(self) -> RunStatus:
        """`_settle`, with `_settle_lock` held."""
        if self._status.state not in (RunState.QUEUED, RunState.RUNNING) or self._process is None:
            return self._status
        assert self._streams is not None
        exit_code = self._process.returncode
        self._release_watcher()
        self._streams.log.close()
        outcome = self._backend.outcome(self._request, exit_code, ''.join(self._streams.stdout), self.logs(),
                                        self._read)
        summary = f'output_{self._request.workflow_name}.json'
        if outcome.outputs is not None and not self._backend.writes_summary:
            (self._request.basepath / summary).write_text(json.dumps(outcome.outputs, indent=4) + '\n',
                                                          encoding='utf-8')
        if outcome.outputs is not None or self._backend.writes_summary:
            print(f'Final output json metadata blob is in {summary}')
        self._stop_watching(cancelled=(exit_code != 0))
        atexit.unregister(self._end_with_interpreter)
        if self._streams.error is not None:
            self._unsupervised(self._streams.error)
        steps = tuple(StepStatus(name, RunState.FAILED, ended if isinstance(ended, int) else None,
                                 ended if isinstance(ended, str) else None)
                      for name, ended in outcome.failed.items())
        if outcome.tolerated:
            print(f'Tolerated failures ({len(outcome.tolerated)}):', file=sys.stderr)
            for step_name, code in outcome.tolerated:
                print(f'  - {step_name} (exit {code})', file=sys.stderr)
        if exit_code == 0:
            print(f'Success! Runner outputs are under {self._launch.outdir}/')
            self._status = RunStatus(RunState.COMPLETED, None, self._status.started_at, datetime.now(),
                                     steps, outcome.outputs, exit_code=0)
        else:
            for line in _failure_lines(outcome.failed):
                print(line, file=sys.stderr)
            self._status = RunStatus(RunState.FAILED, f'the runner exited with status {exit_code}',
                                     self._status.started_at, datetime.now(), steps, exit_code=exit_code)
        return self._status

    def _read(self, name: str) -> str | None:
        """The text of the file `name` in the run's base path, or None when there is none: how an outcome reads it."""
        try:
            return (self._request.basepath / name).read_text(encoding='utf-8')
        except FileNotFoundError:
            return None


def _slice(deadline: float | None) -> float:
    """How long to block before looking again: a fifth of a second, or what is left before `deadline`.

    Raises:
        TimeoutError: `deadline` has passed.
    """
    if deadline is None:
        return 0.2
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError('the run has not ended yet; it goes on')
    return min(0.2, left)


def launch(request: RunRequest, backend: Backend, *, inherit_env: bool = True) -> Launch:
    """How this machine starts the run `request` describes: `backend`'s launch of it, its paths read as this machine
    reads them, its output directory named when it names none, and this process's environment under the run's.

    The default output directory is named after the workflow, like every other path a run writes (provenance, the
    summary, the job store), so two workflows started in the same second from one basepath never share it, and after
    the runner's name up to its first `-`: `outdir_cwltool_...`, `outdir_toil_...`.
    """
    basepath = request.basepath.absolute().resolve()
    runner = request.run.runner
    date_time = datetime.now().strftime('%Y_%m_%d_%H.%M.%S')
    outdir = (str(Path(request.run.outdir).absolute().resolve()) if request.run.outdir else
              f"{basepath}/outdir_{runner.name.partition('-')[0]}_{request.workflow_name}_{date_time}")
    if runner.cache_dir:
        runner = runner.evolve(cache_dir=str(Path(runner.cache_dir).absolute()))
    launched = backend.launch(replace(request, basepath=basepath, run=replace(request.run, runner=runner,
                                                                              outdir=outdir)))
    if not inherit_env:
        return launched
    return replace(launched, env={**os.environ, **launched.env})


def _script_command(
    launched: Launch,
    secrets: Sequence[tuple[str, str]] = (),
    *,
    cwl_target: bool = False,
) -> str:
    secret_names = {name for name, _ in secrets}
    lines: list[str] = []
    for key, val in sorted(launched.env.items()):
        if key not in secret_names:
            lines.append(f"export {key}={shlex.quote(val)}")
    if launched.cwd is not None:
        lines.append(f"cd {shlex.quote(str(launched.cwd))}")
    if secrets and cwl_target:
        lines.append(backends.cwl_secret_pipe_sh(launched.argv, secrets))
    else:
        lines.append(shlex.join(launched.argv))
    return "\n".join(lines)


def start(request: RunRequest) -> RunHandle:
    """Start the run `request` describes, and return its handle once the runner has started.

    Raises:
        ValueError: The request asks for a run script.
    """
    if request.run.script_only:
        raise ValueError('a run script is written by run(), not started')
    backend = backends.backend(request.run.runner)
    launched = launch(request, backend)
    if request.secrets and request.run.runner.target == 'cwl':
        job_bytes = backends.cwl_secret_stdin(Path(launched.argv[-1]), request.secrets, launched.env)
        launched = replace(launched, argv=(*launched.argv[:-1], '-'), stdin=job_bytes)
    return RunHandle(request, backend, launched)


def _write_run_script(request: RunRequest) -> Launch:
    backend = backends.backend(request.run.runner)
    launched = launch(request, backend, inherit_env=False)
    cmdline = _script_command(launched, request.secrets, cwl_target=(request.run.runner.target == 'cwl'))
    if request.script_wrapper is not None:
        cmdline = request.script_wrapper(cmdline)
    generate_run_script(cmdline, request.basepath / 'run.sh')
    return launched


def run(request: RunRequest) -> int:
    """Run the workflow `request` describes and wait for it, or write run.sh for it.

    Returns:
        int: 0 on success, else the runner's exit code; 1 when the runner could not be started.

    Raises:
        KeyboardInterrupt: On Ctrl-C, after the runner was stopped.
    """
    if request.run.script_only:
        _write_run_script(request)
        return 0  # Do not actually run
    status = start(request).wait()
    assert status.exit_code is not None
    return status.exit_code


def prepare_request(
    workflow: abt.Workflow,
    *,
    inputs: Mapping[str, Any] | None = None,
    inputs_source: Path | None = None,
    runner: runners.Runner | None = None,
    target: str | None = None,
    config: runners.RunConfig | None = None,
    basepath: Path | str = "autogenerated",
    script_only: bool = False,
    env: Mapping[str, str] | None = None,
    check: bool = False,
    base_dir: Path | None = None,
    search_dirs: Sequence[Path] = (),
    namespace_dirs: Mapping[str, Sequence[Path]] | None = None,
) -> RunRequest:
    """Validate, lower, preflight, and assemble a local `RunRequest` for a compiled Kernel workflow."""
    eff_target = target if target is not None else (runner.target if runner is not None else "cwl")
    if eff_target not in ("cwl", "nextflow"):
        raise ValueError(f"unknown target {eff_target!r}; the targets are cwl, nextflow")
    eff_runner = runner if runner is not None else runners.build(eff_target, None, ())
    if eff_runner.target != eff_target:
        raise diagnostics.SophiosError.error(
            diagnostics.Code.E404,
            f"Runner {eff_runner.name!r} targets {eff_runner.target!r}, not {eff_target!r}",
            f"Pass `target={eff_runner.target!r}` (or omit `target=`) when using `{type(eff_runner).__name__}`.",
        )

    read_cfg = runners.read_config(config, local=True)
    if read_cfg.problems:
        raise ValueError("\n".join(read_cfg.problems))

    eff_policy = read_cfg.policy if read_cfg.policy is not None else runners.RunPolicy()
    given = runners.answer_policy(eff_policy, eff_runner.name, keep_going=eff_runner.keep_going)
    eff_runner = eff_runner.evolve(flags=(*given.flags, *eff_runner.flags))
    if read_cfg.log_level is not None and eff_runner.name == runners.Toil.name:
        eff_runner = eff_runner.evolve(flags=("--logLevel", read_cfg.log_level, *eff_runner.flags))

    root_dir = (
        Path(read_cfg.relative_to).resolve()
        if read_cfg.relative_to is not None
        else (base_dir or Path.cwd()).resolve()
    )
    inputs_dir = (
        Path(read_cfg.relative_to).resolve()
        if read_cfg.relative_to is not None
        else (inputs_source.resolve().parent if inputs_source is not None else None)
    )
    outdir = ""
    if read_cfg.out_dir is not None:
        raw_out = Path(read_cfg.out_dir)
        outdir = str(raw_out if raw_out.is_absolute() else (root_dir / raw_out).resolve())
    elif read_cfg.watches:
        date_time = datetime.now().strftime("%Y_%m_%d_%H.%M.%S")
        outdir = str(
            Path(basepath).absolute().resolve()
            / f"outdir_{eff_runner.name.partition('-')[0]}_{workflow.name}_{date_time}"
        )

    base_dir_path = Path(basepath)
    if not check:
        if (prob := preflight.unwritable(base_dir_path, "the compiled workflow", "choose a writable `basepath=`")) is not None:
            raise diagnostics.SophiosError(prob)

    run_env = dict(env or {})
    run_settings = runners.RunSettings(
        runner=eff_runner,
        outdir=outdir,
        script_only=script_only,
        config=given.config,
    )
    lowered = lower_for_runtime(
        workflow,
        target=eff_target,
        inputs=inputs,
        root_dir=root_dir,
        inputs_root_dir=inputs_dir,
        resolve_relative=True,
        inline_cwl=True,
        container_engine=eff_runner.container_engine,
        local_host=True,
        env=run_env,
    )
    if eff_target == "cwl":
        req_secrets = cwl_secret_ports(lowered.workflow)
        if req_secrets and not script_only:
            backends.check_cwl_secrets(req_secrets, {**os.environ, **run_env})
    else:
        req_secrets = tuple((name, name) for name in sorted(workflow_secrets(lowered.workflow)))
    secret_names = {name for name, _ in req_secrets}
    watch_env = {k: v for k, v in run_env.items() if k not in secret_names}
    compiled_watches = watch.compile_watches(
        read_cfg.watches,
        default_runner=eff_runner,
        root_dir=root_dir,
        resolve_relative=True,
        local_host=True,
        env=watch_env,
        search_dirs=(root_dir, *search_dirs),
        namespace_dirs=namespace_dirs,
    )
    extra_job = (
        preflight.Job(
            {k: v for k, v in lowered.bound_inputs.items() if k in (inputs or ()) and k not in lowered.output_targets},
            inputs_dir,
            str(inputs_source),
        )
        if inputs_dir is not None and inputs_source is not None and inputs
        else None
    )
    stage_settings = setup.Settings(
        run=run_settings,
        root_dir=root_dir,
        bound=lowered.bound_inputs,
        extra_job=extra_job,
        check=check,
    )
    prepared = backends.backend(eff_runner).prepare(lowered, base_dir_path, stage_settings)
    watch_prep = watch.prepare_local(
        compiled_watches,
        base_dir_path,
        prepared.name,
        stage_settings,
        outdir=outdir,
        env=watch_env,
    )
    script_wrap = (
        (lambda cmd, wp=watch_prep: watch.run_script_lines(cmd, wp))
        if script_only and watch_prep.manifest_path is not None
        else None
    )
    notes = (
        *lowered.notes,
        *(n for cw in compiled_watches for n in cw.notes),
    )
    if not check:
        diagnostics.report(notes)
    return RunRequest(
        workflow_name=prepared.name,
        basepath=base_dir_path,
        run=watch_prep.run,
        env=run_env,
        beside=watch_prep.context,
        diagnostics=notes,
        script_wrapper=script_wrap,
        secrets=req_secrets,
    )


def run_script_result(request: RunRequest) -> RunResult:
    """Write `run.sh` for `request` and return its completed `RunResult`."""
    launched = _write_run_script(request)
    return RunResult(
        state=RunState.COMPLETED,
        outputs=None,
        outdir=Path(launched.outdir),
        log_file=log_path(request).absolute(),
        exit_code=0,
        diagnostics=request.diagnostics,
    )


def cwltool_main() -> int:
    """cwltool on this process's arguments, with known noise silenced and tolerated exits recorded.

    `cwltool.main.run`, not `main`: it stops the containers the run started when the run is sent SIGTERM.
    """
    import cwltool.command_line_tool as _clt
    import cwltool.main

    logging.getLogger('cwltool').addFilter(
        lambda record: not (record.getMessage().startswith("Resolved '") and "' to '" in record.getMessage()))
    warnings.filterwarnings('ignore', message='NTSerializer always uses UTF-8 encoding', category=UserWarning)

    orig_collect = _clt.CommandLineTool.collect_output_ports

    def _collect_with_tolerated(
        self: Any,
        ports: Any,
        builder: Any,
        outdir: str,
        rcode: int,
        compute_checksum: bool = True,
        jobname: str = '',
        readers: Any = None,
    ) -> Any:
        if rcode != 0 and rcode in (self.tool.get('successCodes') or ()):
            step_name = str(self.tool.get('label') or jobname or self.tool.get('id', ''))
            marker = json.dumps({'step': step_name, 'exit_code': rcode})
            print(f'{backends.NF_TOLERATED_MARKER} {marker}', file=sys.stderr, flush=True)
        return orig_collect(self, ports, builder, outdir, rcode, compute_checksum, jobname, readers)

    _clt.CommandLineTool.collect_output_ports = _collect_with_tolerated  # type: ignore[method-assign]
    try:
        retval: int = cwltool.main.run(sys.argv[1:])
    finally:
        _clt.CommandLineTool.collect_output_ports = orig_collect  # type: ignore[method-assign]
    return retval
