"""A site, `Machine`, which checks, submits and attaches a run, and the base class every site shares, which `Slurm`
(`_slurm`) fills in too."""
import json
import posixpath
import re
import secrets
import shlex
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import KW_ONLY, dataclass, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, Final, Protocol

from .. import __version__
from ..diagnostics import Code, Diagnostic, Locator, Severity, SophiosError, report
from ..doors.nextflow import NEXTFLOW_CONFIG, NF_ENGINE_CONFIG
from ..doors.protocols import cwl_secret_ports
from ..kernel import abt
from ..runners import (
    SHELL_PATH,
    URL_SCHEME,
    Cwltool,
    InputValues,
    LogLevel,
    Nextflow,
    RunConfig,
    Runner,
    RunSettings,
    SlurmSettings,
    Toil,
    answer_policy,
    build,
    read_config,
    unwrap_inputs,
)
from ..runtime import backends, preflight, watch
from ..runtime._bundle import (
    PreparedLowered,
    extract_input_file_entries,
    local_path_from_uri_or_str,
    lower_for_runtime,
    workflow_resource_summary,
)
from ..runtime.backends import RunRequest, nextflow_directory

from ._run import Run, _run_folder
from ._runners import (
    DEFAULT_MEMORY_GIB,
    DEFAULT_RUNNER,
    OLDEST,
    ON_A_MACHINE,
    SAMPLE,
    _recorded,
    argv,
    nextflow_block,
    nextflow_config,
    read_runner,
    set_by_the_site,
)
from ._ssh import _ALIVE, _CHECKS, _PUT, _USED, URL, _Said, _call, _q, _unreachable, host
from ._states import UNCLAIMED_MINUTES, Job

type Json = dict[str, Any]
_WRITTEN_NAME: Final = re.compile(r"(?!\.{1,2}$)[A-Za-z0-9_.-]+")


class _WorkflowLike(Protocol):
    name: str

    def to_kernel(self) -> abt.Workflow: ...


#: A folder every runner can run in and from, as the compute service takes its own: Toil runs each step's command
#: through a shell, its job store, in `runs`, on that command, and `bin` is a folder of PATH, which `:` splits.
_FOLDER: Final = re.compile(r'/[A-Za-z0-9/._+-]*')
#: What the compute service's driver refuses in an outputs folder as written, since cwltool reads a path as a URI, each
#: with why: a control character, a blank first, `?` or `#`, and a %-escape.
_UNREAD: Final = ((re.compile(r'[\x00-\x1f\x7f-\x9f]'), 'holds a control character'),
                  (re.compile(r'^\s'), 'starts with a blank'),
                  (re.compile(r'[?#]'), 'holds "?" or "#", where CWL ends a path'),
                  (re.compile(r'%[0-9A-Fa-f]{2}'), 'holds a %-escape, which CWL decodes'))
#: A question a check asks the site: a command that prints one line, and the judge of that line.
_Ask = tuple[str, Callable[[str], Diagnostic | None]]
#: Where a site placed a run, by setting: its value, and where it came from.
_Placed = dict[str, tuple[str, str]]
#: What a site places, in the order its record and `submit` say it.
_PLACED: Final = ('partition', 'time', 'memory', 'cpus', 'gpus', 'steps_partition', 'steps_time', 'gpu_partition',
                  'account')


def _error(code: Code, message: str, fix: str = "Check site configuration, paths, and remote environment.") -> Diagnostic:
    return Diagnostic(Severity.ERROR, code, message, fix=fix)


def site_config(config: RunConfig | None) -> tuple[str | None, str | None, LogLevel | None, SlurmSettings]:
    """`config` as a site reads it: the outputs folder, absolute, None for the run's own; `relative_to`; the log
    level; and the Slurm settings, which only a `Slurm` site reads. The pair rules are `read_config`'s, read as where
    there is no working directory; a site also refuses what that reading leaves to the compute service, as it has no
    service behind it: an outputs folder or `relative_to` that is not a string or is written for a shell, and an
    outputs folder that is empty, a URL (`file:` too: a site takes paths), or that the service's driver refuses as
    cwltool would misread it (`_UNREAD`). The folder is read as the driver reads it: from `relative_to`, `..`, `.`
    and a doubled or trailing `/` resolved by name.

    Raises:
        ValueError: Every problem, a line each, in the user's words.
    """
    read = read_config(config, local=False)
    out, relative_to = read.out_dir, read.relative_to
    problems = [*read.problems, *(f'{name} {value!r} is not a string: give a path on the site'
                                  for name, value in (('the outputs folder', out), ('relative_to', relative_to))
                                  if value is not None and not isinstance(value, str))]
    if isinstance(out, str):
        if not out:
            problems.append("the outputs folder '' is empty: name one, or give none for the run's own folder")
        elif SHELL_PATH.match(out):
            problems.append(f'the outputs folder {out!r} is written for a shell, which no shell expands on a site: '
                            'give the path itself')
        elif URL_SCHEME.match(out):
            problems.append(f'the outputs folder {out!r} is a URL: a site takes a path')
        problems += [f'the outputs folder {out!r} {why}, as the compute service refuses it: rename the folder'
                     for unread, why in _UNREAD if unread.search(out)]
    if isinstance(relative_to, str) and SHELL_PATH.match(relative_to):
        problems.append(f'relative_to({relative_to!r}) is written for a shell, which no shell expands on a site: give '
                        'the path itself')
    if problems:
        raise ValueError('\n'.join(problems))
    folder = None if out is None else '/' + posixpath.normpath(posixpath.join(relative_to or '/', out)).lstrip('/')
    return folder, relative_to, read.log_level, read.slurm


class _Site:
    """What every site does, and its scheduler's part as a machine has it."""

    url: str
    runs: str
    bin: str | None
    container_engine: str
    #: What the leader claims a run with: its pid on a machine.
    _CLAIMANT: ClassVar[str] = '$$'
    #: What the scheduler adds to the launch of each runner, by the runner's name, given the run's folder
    #: and the settings the site read: a machine's.
    _RUNNERS: ClassVar[Mapping[str, Callable[[str, Mapping[str, str]], tuple[str, ...]]]] = ON_A_MACHINE
    #: The runners that give a step whose tool declares no memory `DEFAULT_MEMORY_GIB` GiB there (`E403`): Toil.
    _DEFAULT_MEMORY: ClassVar[tuple[str, ...]] = (Toil.name,)

    def __post_init__(self) -> None:
        found = URL.fullmatch(self.url) if isinstance(self.url, str) else None
        if found is None or int(found['port'] or 0) > 65535:
            raise ValueError(f'url={self.url!r} is not the URL of a site: ssh://[user@]host[:port], and nothing else')
        if sys.platform == 'win32':
            raise _unreachable(self.url, 'Sophios runs on Windows itself, whose paths no site reads: run it inside '
                               'WSL')
        for name, value in (('runs', self.runs), ('bin', self.bin)):
            if (name == 'runs' or value is not None) and not (isinstance(value, str) and _FOLDER.fullmatch(value)):
                raise ValueError(f'{name}={value!r} is not an absolute folder on {host(self.url)} of letters, digits '
                                 'and / . _ - + only, which every runner can run in and from, as the compute service '
                                 "takes its own: Toil runs each step's command through a shell, its job store in runs= "
                                 'on it, and bin= is a folder of PATH, which : splits')
        if not isinstance(self.container_engine, str):
            raise ValueError(f'container_engine={self.container_engine!r} is not the name of a command, such as '
                             "'docker'")

    def check(
        self,
        workflow: _WorkflowLike | abt.Workflow,
        config: RunConfig | None = None,
        *,
        inputs: InputValues | None = None,
        target: str = 'cwl',
        runner: Runner | None = None,
    ) -> tuple[Diagnostic, ...]:
        """Compile and pre-flight `workflow` against this site without writing or launching.

        Args:
            workflow: A `Workflow` object or Kernel `abt.Workflow`.
            config: Output directory and optional `SlurmSettings` (`RunConfig`).
            inputs: Runtime workflow inputs overriding defaults.
            target: Backend target (`'cwl'` or `'nextflow'`).
            runner: Explicit `Cwltool`, `Toil`, or `Nextflow` runner (defaults to `Toil()`
                for `'cwl'` and `Nextflow()` for `'nextflow'`).

        Returns:
            Tuple of `Diagnostic` records (errors and informational notes; empty when ready).

        Raises:
            ValueError: If `self.bin` is missing, `config` is invalid, or `target`/`runner`
                do not match.
            SophiosError: With `E503` if the site cannot be reached over SSH.
        """
        return tuple(self._prepare(workflow, config, target, runner, inputs)[0])

    def submit(
        self,
        workflow: _WorkflowLike | abt.Workflow,
        config: RunConfig | None = None,
        *,
        inputs: InputValues | None = None,
        target: str = 'cwl',
        runner: Runner | None = None,
    ) -> 'Run':
        """Compile, pre-flight, upload workflow files, and launch `workflow` on this site.

        Args:
            workflow: A `Workflow` object or Kernel `abt.Workflow`.
            config: Output directory and optional `SlurmSettings` (`RunConfig`).
            inputs: Runtime workflow inputs overriding defaults.
            target: Backend target (`'cwl'` or `'nextflow'`).
            runner: Explicit `Cwltool`, `Toil`, or `Nextflow` runner.

        Returns:
            A live `Run` handle whose remote execution outlives SSH and Python.

        Raises:
            ValueError: If `self.bin`, `config`, `target`, or `runner` is invalid.
            SophiosError: With `E3xx`/`E4xx` if compilation or pre-flight fails, or
                `E503` if SSH submission fails.
        """
        diagnostics, record, files = self._prepare(workflow, config, target, runner, inputs)
        if not record or any(diagnostic.severity is Severity.ERROR for diagnostic in diagnostics):
            raise SophiosError(diagnostics)
        report(diagnostics)
        run = Run(self, record)
        print(_announce(host(self.url), record), flush=True)
        try:
            said = _call(self.url, self._start(run._folder, record, files))
        except SophiosError as error:
            said = self._again(run, files['job.sh'], error)
        if said.startswith(b'used\n'):   # another run took the outputs folder since the check
            raise SophiosError([self._used(record['outdir'][0], *line.split(' ', 1))
                                for line in said.decode('utf-8').splitlines()[1:]])
        if said.strip():   # the scheduler's job
            print(f'{type(self).__name__} has it as job {" ".join(said.decode().split())}.')
        print(f'From anywhere, {run!r} follows it.')
        return run

    def attach(self, run_id: str) -> 'Run':
        """Attach to an existing run recorded under `self.runs` on this site.

        Args:
            run_id: Run identifier printed at submission (`<workflow>-<YYYYMMDD>T<HHMMSS>-<8 hex>`).

        Returns:
            A `Run` handle that polls status, logs, outputs, and cancellation for `run_id`.

        Raises:
            ValueError: If `run_id` is not a valid run identifier.
            SophiosError: With `E503` if the site is unreachable, no such run exists under
                `self.runs`, or the run was submitted with a different site class.
        """
        if not (isinstance(run_id, str) and _WRITTEN_NAME.fullmatch(run_id)):
            raise ValueError(f'{run_id!r} is not a run id: <workflow>-<YYYYMMDD>T<HHMMSS>-<8 hex>')
        record = _Said(_call(self.url, f'{_PUT}\nput {_q(_run_folder(self.runs, run_id) + "/run.json")} 0')).file()
        if record is None:
            raise SophiosError.error(Code.E503, f'{host(self.url)} has no run {run_id} under '
                                     f'{self.runs}: check the id, the URL and runs=')
        found, kind = json.loads(record), type(self).__name__
        if found['site'] != kind:
            raise SophiosError.error(Code.E503, f'{host(self.url)} has no run {run_id} of a {kind} under '
                                     f"{self.runs}: a {found['site']} site submitted it, so attach to it with "
                                     f"{found['site']}({self.url!r}, runs={self.runs!r})")
        return Run(self, found)

    def _prepare(
        self,
        workflow: _WorkflowLike | abt.Workflow,
        config: RunConfig | None,
        target: str,
        runner: Runner | None,
        inputs: InputValues | None,
    ) -> tuple[list[Diagnostic], Json, dict[str, str]]:
        """Compile, lower, and remotely inspect `workflow` for `check` and `submit`."""
        if self.bin is None:
            raise ValueError(f'bin= names the folder on {host(self.url)} that holds the runners, which check() and '
                             f'submit() run: give it, as {type(self).__name__}(url, runs=..., bin=...)')
        raw_inputs, _ = unwrap_inputs(inputs)
        outdir, relative_to, log_level, slurm = site_config(config)
        read_cfg = read_config(config, local=False)
        watches = read_cfg.watches
        if target not in ('cwl', 'nextflow'):
            raise ValueError(f'unknown target {target!r}; the targets are cwl, nextflow')
        given = runner is not None
        if runner is not None:
            if not isinstance(runner, Runner):
                raise ValueError(f'runner= takes a value of Cwltool(...), Toil(...), or Nextflow(...), not {runner!r}')
            if runner.target != target:
                raise ValueError(f'No backend runs {target} with {runner.name}: pass target={runner.target!r}')
        else:
            runner = build(target, DEFAULT_RUNNER[target], ())
        pol_config: tuple[str, ...] = ()
        if read_cfg.policy is not None:
            pol_answer = answer_policy(read_cfg.policy, runner.name, keep_going=runner.keep_going)
            runner = runner.evolve(flags=(*pol_answer.flags, *runner.flags))
            pol_config = pol_answer.config
        passed, read = self._read(runner)
        self._slurm(slurm, runner)

        abt_wf = workflow if isinstance(workflow, abt.Workflow) else workflow.to_kernel()
        run_id = f'{abt_wf.name}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{secrets.token_hex(4)}'
        run = _run_folder(self.runs, run_id)

        nf_engine = 'docker' if runner.name == Nextflow.name and self.container_engine not in NF_ENGINE_CONFIG else self.container_engine
        found: list[Diagnostic] = []
        try:
            lowered = lower_for_runtime(
                abt_wf,
                target=target,
                inputs=raw_inputs,
                root_dir=Path(relative_to or '/'),
                resolve_relative=False,
                inline_cwl=(target == 'cwl'),
                container_engine=nf_engine,
            )
            found.extend(lowered.notes)
            folders = set(lowered.output_targets)
            made, problems = self._made(lowered.bound_inputs, folders, run, target)
            inputs_diags, asks = self._inputs(
                {name: value for name, value in lowered.bound_inputs.items() if name not in folders},
                relative_to,
                outdir,
            )
            found += [*problems, *inputs_diags, *self._apart(outdir)]
            if problems:
                return found, {}, {}

            if made and target == 'nextflow':
                merged_in = dict(raw_inputs or {}) | made
                lowered = lower_for_runtime(
                    abt_wf,
                    target=target,
                    inputs=merged_in,
                    root_dir=Path(relative_to or '/'),
                    resolve_relative=True,
                    container_engine=nf_engine,
                )
            elif relative_to is not None:
                lowered = lower_for_runtime(
                    abt_wf,
                    target=target,
                    inputs=dict(raw_inputs or {}) | made,
                    root_dir=Path(relative_to),
                    resolve_relative=True,
                    inline_cwl=(target == 'cwl'),
                    container_engine=nf_engine,
                )

            refused = self._engine_refused(runner, lowered)
            compiled_watches = watch.compile_watches(
                watches,
                default_runner=self._engined(runner),
                root_dir=Path(relative_to or '/'),
                resolve_relative=(relative_to is not None),
            )
        except SophiosError as exc:
            return [*found, *exc.diagnostics], {}, {}
        for cw in compiled_watches:
            found.extend(cw.notes)
            w_diags, w_asks = self._inputs(cw.lowered.bound_inputs, relative_to, outdir)
            found.extend(w_diags)
            asks.extend(w_asks)
            refused.extend(self._engine_refused(cw.runner, cw.lowered))

        settings = RunSettings(self._engined(runner), outdir or f'{run}/out', config=pol_config)
        backend = backends.backend(build(target, Cwltool.name if target == 'cwl' else runner.name, ()))
        with tempfile.TemporaryDirectory(prefix='sophios-site-') as staging:
            written = backend.write(lowered, Path(staging), run=settings)
            needs = backend.needs(written.documents, ())
            files = {path.relative_to(staging).as_posix(): path.read_bytes().decode('utf-8')
                     for path in sorted(Path(staging).rglob('*')) if path.is_file()}
        watch_files, watch_images = watch.stage_remote_files(
            compiled_watches,
            run,
            self.bin,
            runner,
            settings.outdir,
            written.name,
        )
        if watch_images:
            needs = preflight.Needs(needs.documents, (*needs.containers, *watch_images), needs.jobs)
        notes = (_memory_notes(abt_wf, host(self.url), runner.name) if runner.name in self._DEFAULT_MEMORY
                 else [])
        problems, placed = self._ask(settings.runner, needs, asks, outdir, refused, partial(
            self._place, slurm=slurm, runner=runner.name, workflow=abt_wf))
        found += [*notes, *refused, *problems]
        if any(diagnostic.severity is Severity.ERROR for diagnostic in found):
            return found, {}, {}
        read |= placed
        values = {setting: value for setting, (value, _) in read.items()}
        has_tmpdir_prefix = any(f == '--tmpdir-prefix' or f.startswith('--tmpdir-prefix=') for f in passed)
        watch_cwl_flags = (
            (
                '--tmp-outdir-prefix',
                f'{run}/work/o',
                *(('--tmpdir-prefix', f'{run}/work/t') if not has_tmpdir_prefix else ()),
                '--leave-tmpdir',
            )
            if compiled_watches and runner.name == Cwltool.name
            else ()
        )
        settings = replace(settings, runner=self._there(runner, run, values, (
            *(('--logLevel', log_level) if log_level is not None and runner.name == Toil.name else ()),
            *watch_cwl_flags,
            *passed,
        )))
        if runner.name == Nextflow.name:
            files[(nextflow_directory(Path(), written.name) / NEXTFLOW_CONFIG).as_posix()] += nextflow_config(
                self._block(run, values, runner))
        files.update(watch_files)
        site_secrets = cwl_secret_ports(lowered.workflow) if target == 'cwl' else ()
        files['job.sh'] = self._job(
            RunRequest(written.name, Path(run), settings, secrets=site_secrets),
            values,
            written.folders,
            has_watch=bool(compiled_watches),
        )
        record: Json = {
            'id': run_id, 'site': type(self).__name__, 'workflow': written.name, 'target': target,
            'sophios': __version__,
            'runner': [runner.name, 'runner=' if given else f"a site's default for {target}"],
            'flags': list(runner.flags),
            **{setting: [int(value) if setting == 'max_parallel' else value, source]
               for setting, (value, source) in read.items()},
            'outdir': [settings.outdir, 'RunConfig(...)' if outdir else "the run's own folder"]}
        files['run.json'] = json.dumps(record, indent=2) + '\n'
        return found, record, files

    def _read(self, runner: Runner) -> tuple[tuple[str, ...], dict[str, tuple[str, str]]]:
        """`read_runner` of the value `runner` here: what this site sets itself is the command line it runs with none
        of the user's flags, given every setting it may give the runner (`SAMPLE`), and the block it writes into
        Nextflow's configuration."""
        there = self._there(runner, '/run', SAMPLE)
        return read_runner(runner, set_by_the_site(there, self._block('/run', SAMPLE, runner)))

    def _engined(self, runner: Runner) -> Runner:
        """The runner a site runs for the value `runner`, with none of its flags: the site's engine; never quiet, as
        its log is where a failed step is read from. Nextflow's pipeline runs its containers with Docker or
        Singularity; under another engine no process runs a container, or check refuses it, so the pipeline is the one
        for Docker, which it never starts."""
        engine = 'docker' if runner.name == Nextflow.name and self.container_engine not in NF_ENGINE_CONFIG else \
            self.container_engine
        return build(
            runner.target,
            runner.name,
            (),
            container_engine=engine,
            quiet=False,
            keep_going=runner.keep_going,
        )

    def _there(self, runner: Runner, run: str, read: Mapping[str, str], flags: Sequence[str] = ()) -> Runner:
        """`_engined(runner)`, in the run's folder `run`, with what the scheduler adds to its launch, given the
        settings the site read and placed, then `flags`."""
        return self._engined(runner).evolve(flags=(*self._RUNNERS[runner.name](run, read), *flags))

    def _apart(self, outdir: str | None) -> list[Diagnostic]:
        """`E401` when the outputs folder `outdir` is `runs`, inside it or around it: a run that fails empties
        it, and `runs` holds every run's folder and the image cache, as the compute service refuses a folder among its
        runs."""
        runs = posixpath.normpath(self.runs)
        if outdir is None or not (_around(outdir, runs) or _around(runs, outdir)):
            return []
        return [_error(Code.E401, f'Sophios writes the outputs to {outdir} on {host(self.url)}, '
                       f'which is runs={self.runs!r}, inside it or around it, where the site keeps every run and its '
                       'images: name a folder outside it')]

    def _made(self, bound_inputs: Mapping[str, Any], folders: set[str], run: str,
              target: str) -> tuple[dict[str, Any], list[Diagnostic]]:
        """Validate writable output directory inputs (`folders`) and stage them under `<run>/made/<name>` on Nextflow."""
        made: dict[str, Any] = {}
        problems = []
        for name in sorted(folders):
            value = bound_inputs.get(name)
            listed, items = (True, value) if isinstance(value, list) else (False, [value])
            for item in items:
                if isinstance(item, Mapping) and item.get('class') == 'Directory':
                    written = item.get('path') or item.get('location') or item.get('basename')
                else:
                    written = item
                if not isinstance(written, str):
                    continue
                if '://' in written or written.startswith('/'):
                    problems.append(_error(Code.E401, f"input '{name}' is an output folder given the "
                                           f'path {written}, which a site does not write in place: give it a name, '
                                           "such as 'masks', and it lands in the outputs folder under that name"))
                elif written in ('', '.', '..') or '/' in written:
                    problems.append(_error(Code.E401, f"input '{name}' is an output folder given "
                                           f'{written!r}, which is not one folder name: a site makes it in the run, '
                                           'and it lands in the outputs folder under that name; give it one name, '
                                           "such as 'masks'"))
                elif listed:
                    problems.append(_error(Code.E401, f"input '{name}' gives the output folder "
                                           f'{written!r} in a list, as a scattered step takes them, and neither a '
                                           'site nor a local run makes the output folders of a list: give the step '
                                           'one folder'))
                elif target == Nextflow.target:
                    made[name] = {'class': 'Directory', 'path': f'{run}/made/{written}'}
        return made, problems

    def _inputs(self, values: Mapping[str, Any], relative_to: str | None,
                outdir: str | None) -> tuple[list[Diagnostic], list[_Ask]]:
        """Check `File`/`Directory` input paths (`E401`) and build remote `kind` probes."""
        problems: list[Diagnostic] = []
        asks: list[_Ask] = []
        for name, kind, raw_loc in extract_input_file_entries(dict(values)):
            if (written := local_path_from_uri_or_str(raw_loc)) is None:
                continue
            if SHELL_PATH.match(written):
                problems.append(_error(Code.E401, f"input '{name}' names {written}, which is written for "
                                       'a shell, and no shell expands it on a site: give the path itself'))
            elif not written.startswith('/') and relative_to is None:
                problems.append(_error(Code.E401, f"input '{name}' names the relative path {written}, "
                                       'and no relative_to is given to read it from, as there is no working '
                                       "directory on a site: give the folder it is relative to, as RunConfig('results')"
                                       ".relative_to('/path/to/project'), or an absolute path"))
            else:
                path = posixpath.normpath(posixpath.join(relative_to or '/', written))
                asks.append((f'kind {_q(path)}', partial(self._input, name, kind, path)))
                if outdir is not None and kind == 'Directory' and _around(outdir, path):
                    problems.append(_error(Code.E401, f'Sophios writes the outputs to {outdir} on '
                                           f"{host(self.url)}, which is inside {path}, the folder input '{name}' "
                                           'reads: name a folder beside it'))
        return problems, asks

    def _engine_refused(self, runner: Runner, lowered: PreparedLowered) -> list[Diagnostic]:
        """Emit `E404` for each containerized Nextflow process when `self.container_engine` is unsupported by Nextflow."""
        if runner.name != Nextflow.name or self.container_engine in NF_ENGINE_CONFIG:
            return []
        names_raw = lowered.artifact.files.get('nextflow_names.json', '{}')
        meta = json.loads(names_raw)
        steps = meta.get('processes') or {}
        containers = meta.get('containers') or {}
        return [_error(Code.E404, f"step '{steps.get(proc_name, proc_name)}' runs in a container, and "
                       "Nextflow's pipeline runs its containers with Docker or Singularity only, which "
                       f"{host(self.url)}'s container_engine={self.container_engine!r} is neither of: use "
                       "container_engine='docker' or 'singularity', or target='cwl'")
                for proc_name in containers]

    def _ask(self, runner: Runner, needs: preflight.Needs, asks: list[_Ask], outdir: str | None,
             refused: list[Diagnostic], place: Callable[[Sequence[str]], tuple[list[Diagnostic], _Placed]]
             ) -> tuple[list[Diagnostic], _Placed]:
        """Every problem the site has with the run, in one call: each check a command printing one line, and a judge
        of that line; the scheduler's questions, which `place` answers with where the run's jobs go; and, for an
        outputs folder the config names, the record of each run there that has not ended, which may name it too."""
        asks = [('uname -s', self._platform), *asks]
        program, engine = runner.name, runner.container_engine
        flag = '-version' if program == Nextflow.name else '--version'
        asks.append((f'runs {_q(f"{self.bin}/{program}")} {flag}', partial(self._runner, program, flag)))
        if needs.containers and not refused:
            probe = 'info' if engine in preflight.DOCKER_LIKE else '--version'
            asks.append((f'probe {_q(engine)} {probe}', partial(self._engine, engine, probe, needs.images)))
        asks.append((f'writable {_q(self.runs)}', partial(self._free, self.runs, 'its runs', 'name another runs=')))
        if outdir is not None:
            asks.append((f'free {_q(outdir)}', partial(self._free, outdir, 'the outputs', 'name another folder')))
        questions = self._questions()
        used = [self._unfinished(), _USED, f'used {_q(self.runs)} {_q(outdir)} ""; echo'] if outdir is not None else []
        script = '\n'.join([*self._environment(), _CHECKS, *(command for command, _ in asks), *questions, *used])
        said = _Said(_call(self.url, script))
        try:
            lines = [said.line() for _ in range(len(asks) + len(questions))]
            users = list(iter(said.line, '')) if outdir is not None else []
        except ValueError as error:
            raise _unreachable(self.url, f'its checks printed what Sophios cannot read ({error})') from None
        placing, placed = place(lines[len(asks):])
        return [found for (_, judge), line in zip(asks, lines) if (found := judge(line)) is not None] + placing + [
            self._used(outdir, *user.split(' ', 1)) for user in users if outdir is not None], placed

    def _platform(self, said: str) -> Diagnostic | None:
        if said in ('Darwin', 'Linux'):
            return None
        return _error(Code.E503,
                      f'{host(self.url)} runs {said or "no uname"}, and a site is macOS or Linux')

    def _input(self, name: str, kind: object, path: str, said: str) -> Diagnostic | None:
        if said == kind:
            return None
        there = host(self.url)
        why = {'missing': f'does not exist there: copy your data to {there}, or correct the path',
               'unreadable': 'you may not read there'}.get(said, f'is not a {kind} there')
        return _error(Code.E401, f"input '{name}' names {path} on {there}, which {why}")

    def _runner(self, program: str, flag: str, said: str) -> Diagnostic | None:
        path, oldest = f'{self.bin}/{program}', '.'.join(map(str, OLDEST[program]))
        status, _, output = said.partition(' ')
        versions = re.findall(r'(\d+)\.(\d+)\.(\d+)', output)
        if said == 'missing':
            why = f'there is no {path} you can run: install {program} in bin=, or name the folder that holds it'
        elif status != '0':
            why = (f'{path} {flag} exited with status {status} ({output.strip()[:300] or "it said nothing"})'
                   + (': Nextflow needs a Java it can run, in bin=' if program == Nextflow.name else ''))
        elif versions and tuple(map(int, versions[-1])) >= OLDEST[program]:
            return None
        else:
            why = (f'{path} is {".".join(versions[-1]) if versions else "of no version Sophios can read"}, and a '
                   f'site runs {program} {oldest} or later: install it in bin=')
        return _error(Code.E402, f'on {host(self.url)}, {why}')

    def _engine(self, engine: str, probe: str, images: list[str], said: str) -> Diagnostic | None:
        status, _, output = said.partition(' ')
        if status == '0':
            return None
        names = list(dict.fromkeys(images))
        uses, there = names[0] if len(names) == 1 else f'{names[0]} and {len(names) - 1} more', host(self.url)
        if said == 'missing':
            return _error(Code.E402, f'{engine} is not on PATH on {there}, and this '
                          f'workflow runs tools in containers ({uses}): install it there, or name another with '
                          'container_engine=')
        return _error(Code.E402, f'`{engine} {probe}` exited with status {status} on '
                      f'{there} ({output.strip()[:300] or "it said nothing"}): start the engine there, or give '
                      'your user access to it')

    def _free(self, path: str, holds: str, remedy: str, said: str) -> Diagnostic | None:
        if said == 'yes':
            return None
        why = {'exists': 'exists and is not a folder',
               'link': 'is a link, which a site does not follow, as it reads every path by name',
               'parent': 'cannot be made: the folder that would hold it does not exist',
               'full': 'is not empty, and a run writing there would replace same-named files and merge into '
               'same-named folders'}.get(said, f'cannot be made: {said[3:]} is not a folder you can write')
        return _error(Code.E401, f'Sophios writes {holds} to {path} on {host(self.url)}, which '
                      f'{why}: {remedy}')

    def _used(self, outdir: str, run_id: str, other: str) -> Diagnostic:
        """`E401`: the outputs folder `outdir` is `other`, inside it or around it, used by active run `run_id`."""
        how = '' if other == outdir else f', inside {other},' if _around(outdir, other) else f', around {other},'
        return _error(Code.E401, f'Sophios writes the outputs to {outdir} on {host(self.url)}, '
                      f'which is used{how} by run {run_id}, which has not ended (one whose job was killed '
                      'outright ends at its next status()): name another folder')

    def _environment(self) -> list[str]:
        """What every job and check runs first, so a check sees what the job will: no Toil or Python setting of your
        profile's, and `bin` first on PATH. What a computer provides through a module comes from your login
        profile."""
        assert self.bin is not None, 'check and submit refuse a site without bin='
        return ['unset "${!TOIL_@}" "${!PYTHON@}"', 'export PYTHONNOUSERSITE=1 TOIL_HISTORY=False',
                f'export PATH={_q(self.bin)}:"$PATH"']

    def _job(
        self,
        request: RunRequest,
        read: Mapping[str, str],
        folders: Iterable[str],
        *,
        has_watch: bool = False,
    ) -> str:
        """`job.sh`, the leader script, for `request`, given the settings the site read and
        placed, `read`: on Slurm its header; the claim, by the leader's pid or job id, the record of how it ended in
        `exit` whatever happens after the claim, `folders` made, what the scheduler runs before the runner (`_before`),
        and the runner's launch run from `bin`. Toil's `--clean`, `read`'s `clean`, says when its scratch is removed; a
        runner that leaves none has none."""
        runner, run, outdir, clean = request.run.runner, str(request.basepath), request.run.outdir, read.get('clean')
        launch = backends.backend(runner).launch(request)
        if runner.name == Toil.name:
            folders = (*folders, f'{run}/toil/work', f'{run}/toil/tmp')
        watch_work = f'{run}/work' if has_watch and runner.name == Cwltool.name else None
        if watch_work is not None:
            folders = (*folders, watch_work)
        leader, images = _q(f'{run}/leader'), f'{self.runs}/.images'
        caches = [*(f'export {name}=${{{name}:-{_q(f"{images}/cache")}}}'
                    for name in ('SINGULARITY_CACHEDIR', 'APPTAINER_CACHEDIR')),
                  f'export NXF_SINGULARITY_CACHEDIR={_q(f"{images}/nextflow")}' if runner.name == Nextflow.name else
                  f'export CWL_SINGULARITY_CACHE={_q(images)}'] if runner.container_engine == 'singularity' else []
        assert self.bin is not None, 'check and submit refuse a site without bin='
        claimant = f'"{self._CLAIMANT}"'
        watch_start = (
            [
                f'python3 {_q(f"{run}/watch/{watch.AGENT_FILENAME}")} '
                f'{_q(f"{run}/watch/{watch.MANIFEST_FILENAME}")} >> {_q(f"{run}/watch/agent.log")} 2>&1 &',
                'WATCH_PID=$!',
            ]
            if has_watch
            else []
        )
        cmd_argv = argv(self.bin, runner, launch)
        run_cmd = (
            backends.cwl_secret_pipe_sh(cmd_argv, request.secrets)
            if request.secrets and runner.target == 'cwl'
            else shlex.join(cmd_argv)
        )
        return '\n'.join([
            '#!/bin/bash -l', *self._header(run, read), 'set -euo pipefail',
            f'ln -s {claimant} {leader} 2> /dev/null || [ -L {leader} ] || ln -s {claimant} {leader}',
            f'[ "$(readlink {leader})" = {claimant} ] || exit 0',
            f'trap {_q(_recorded(run, clean, outdir, has_watch=has_watch, watch_work=watch_work))} EXIT',
            "trap 'exit 143' TERM", *self._environment(), *caches,
            *(f'export {name}={_q(value)}' for name, value in launch.env.items()),
            *(f'mkdir -p {_q(folder)}' for folder in folders), *self._before(runner),
            *watch_start,
            f'cd {_q(str(launch.cwd or run))}',
            f'{{ {run_cmd} | tee {_q(f"{run}/stdout")}; }} >> '
            f'{_q(f"{run}/run.log")} 2>&1', ''])

    def _start(self, run: str, record: Json, files: Mapping[str, str]) -> str:
        """The one call that starts a run: hang-ups ignored, so a dropped connection cannot stop it between the leader
        and the record; the outputs folder, missing or empty still, and no link; the run's folder, with `out`, a link
        to the outputs folder the config names, and the files; then, should another run that has not ended use that
        folder (`_USED`), the run claimed `none`, its `reason` written, and `used` and each such run printed, a line
        each, the leader never started: two runs that start at once each write their record first, so at least one
        finds the other; else the folder made, and the leader."""
        outdir, named = _q(record['outdir'][0]), record['outdir'][1] != "the run's own folder"
        why = f'{record["outdir"][0]} was taken by another run as this one started, so it did not start'
        return '\n'.join([
            "trap '' HUP PIPE", 'set -e',
            *([f'if [ -L {outdir} ] || [ -e {outdir} ]; then [ -d {outdir} ] && [ ! -L {outdir} ] && '
               f'[ -z "$(ls -A {outdir})" ] || {{ echo {outdir} is no longer missing or empty >&2; exit 1; }}; fi']
              if named else []),
            f'mkdir -p {_q(self.runs)}', f'mkdir {_q(run)}', *([f'ln -s {outdir} {_q(f"{run}/out")}'] if named else []),
            *(f'mkdir -p {_q(f"{run}/{parent}")}' for parent in sorted({str(PurePosixPath(path).parent)
                                                                        for path in files} - {'.'})),
            *(f'printf %s {_q(text)} > {_q(f"{run}/{path}")}' for path, text in files.items()),
            *(f'chmod +x {_q(f"{run}/{path}")}' for path in files
              if len(PurePosixPath(path).parts) >= 3 and PurePosixPath(path).parts[0].startswith('nextflow_')
              and PurePosixPath(path).parts[1] == 'bin'),
            *([self._unfinished(), _USED, f'u=$(used {_q(self.runs)} {outdir} {_q(run)})',
               f'if [ -n "$u" ]; then ln -s none {_q(f"{run}/leader")}; printf %s {_q(why)} > {_q(f"{run}/reason")}; '
               'printf "used\\n%s\\n" "$u"; exit 0; fi'] if named else []),
            f'[ -d {outdir} ] || mkdir {outdir}', *self._leader(run, files['job.sh'])])

    # The scheduler's part: a machine's.

    def _unfinished(self) -> str:
        """A script's function: whether the run in folder `$1` has not ended, so its outputs folder is its own: it has
        no `exit` nor `reason`, and is claimed by its leader, or by none and submitted within `UNCLAIMED_MINUTES`. A
        leader killed outright has not ended until a status writes its `reason`, having emptied that folder, so no
        status ever empties a folder another run has taken since."""
        return ('unfinished() { if [ -e "$1/exit" ] || [ -e "$1/reason" ]; then return 1; fi; '
                'l=$(readlink "$1/leader" 2> /dev/null) || '
                f'{{ [ -n "$(find "$1/run.json" -mmin -{UNCLAIMED_MINUTES} 2> /dev/null)" ]; return; }}; '
                'case $l in cancelled|none) return 1 ;; esac; }')

    def _cancelling(self, run: str) -> list[str]:
        """The lines that cancel the run in the folder they run in: claimed `cancelled`, so a job that has not
        started never will, then its leader, whose pid the claim names, stopped with TERM to its process group."""
        return [_ALIVE, 'ln -s cancelled leader 2> /dev/null || true', 'leader=$(readlink leader)',
                f'if alive "$leader" {_q(PurePosixPath(run).name)}; then kill -TERM -- "-$leader"; fi']

    def _questions(self) -> list[str]:
        """The scheduler's questions a check asks, each printing one line: none on a machine."""
        return []

    def _slurm(self, slurm: SlurmSettings, runner: Runner) -> None:
        """Check the config's Slurm settings, `slurm`, that the run uses under `runner`, before anything is compiled
        or sent: none on a machine, which reads none."""
        del slurm, runner

    def _place(self, said: Sequence[str], *, slurm: SlurmSettings, runner: str,
               workflow: abt.Workflow) -> tuple[list[Diagnostic], _Placed]:
        """Scheduler placement hook (no-op on `Machine`, overridden by `Slurm`)."""
        del said, slurm, runner, workflow
        return [], {}

    def _header(self, run: str, read: Mapping[str, str]) -> list[str]:
        """The lines of the leader's script before its first command, for the run in `run`, placed as `read` says:
        none on a machine."""
        del run, read
        return []

    def _block(self, run: str, read: Mapping[str, str], runner: Runner) -> dict[str, dict[str, str]]:
        """What the scheduler sets in the configuration of `runner`, for the run in `run`, given the settings the site
        read and placed: for Nextflow, a machine's block (`nextflow_block`); none for a CWL runner."""
        del run
        return nextflow_block(read) if runner.name == Nextflow.name else {}

    def _before(self, runner: Runner) -> list[str]:
        """The lines the job runs just before `runner`, after your login profile: none on a machine."""
        del runner
        return []

    def _leader(self, run: str, job: str) -> list[str]:
        """The lines that start the leader, `job` being its script: on a machine, in a process group of its own
        (`set -m`), which outlives the call and which `cancel` stops. `run.log` is opened to be added to, as `job.sh`
        opens it for the runner: what the leader says after the runner follows it."""
        del job
        return [f'cd {_q(run)}', 'set -m', f'nohup bash -l {_q(f"{run}/job.sh")} >> {_q(f"{run}/run.log")} 2>&1 '
                '< /dev/null &']

    def _again(self, run: Run, job: str, error: SophiosError) -> bytes:
        """When the call that starts `run` failed or its answer was lost, the run's one leader, by another call; on a
        machine, which starts it once, `error`, and how to follow the run should it have started all the same."""
        del job
        raise SophiosError([*error.diagnostics, _started(run)]) from None

    def _asked(self, run_id: str) -> list[str]:
        """The lines a status asks the scheduler with, before it reads the folder: none on a machine."""
        del run_id
        return []

    def _queue(self, run_id: str, said: _Said, now: int) -> Callable[[], Sequence[Job]] | None:
        """What `_asked` said, read from `said`: the run's jobs, as `decide` asks for them; None on a machine."""
        del run_id, said, now
        return None


@dataclass(frozen=True)
class Machine(_Site):
    """A computer of your own you can `ssh` to, macOS or Linux, as a site: a workstation or a cloud instance.

    Args:
        url: `ssh://[user@]host[:port]`: ssh is given `[user@]host`, and `-p <port>` with a port, so your keys,
            agent and `~/.ssh/config` apply.
        runs: The absolute folder there that holds a folder per run, `<runs>/<id>/`, and the image cache,
            `<runs>/.images`; letters, digits and `/ . _ - +` only, as every runner runs in it.
        bin: The absolute folder there that holds the runners, and what they need (the Java Nextflow runs on); first
            on PATH; letters, digits and `/ . _ - +` only. `check` and `submit` need it; `attach` does not.
        container_engine: The engine every runner runs containers with: `docker`, `podman`, `singularity`, or another
            docker-compatible command; Nextflow's pipeline runs them with `docker` or `singularity`.

    Raises:
        SophiosError: `E503` on Windows itself, as `sophios.compute.Service` is refused there: a site's paths are
            POSIX paths, so no call of a site is made from it.
        ValueError: A URL of another form, or a `runs` or `bin` that is not an absolute folder of letters, digits and
            `/ . _ - +` only.
    """

    url: str
    _: KW_ONLY
    runs: str
    bin: str | None = None
    container_engine: str = 'docker'


def _started(run: Run) -> Diagnostic:
    """`E503`: the run may have started though its start failed, and how to follow it."""
    return _error(Code.E503, f'run {run.id} may have started all the same: {run!r} follows it')


def _around(path: str, folder: str) -> bool:
    """Whether `path` is `folder`, or inside it, by name."""
    return PurePosixPath(folder) in (PurePosixPath(path), *PurePosixPath(path).parents)


def _announce(there: str, record: Json) -> str:
    """What `submit` prints first: the id, the runner and its flags, how many steps run at once, on Slurm where the
    run's jobs go and for how long, and the outputs, each with where it comes from."""
    (runner, runner_from), flags = record['runner'], record['flags']
    parallel = (f", at most {record['max_parallel'][0]} at once ({record['max_parallel'][1]})"
                if 'max_parallel' in record else '')
    placed = ', '.join(f'{setting} {record[setting][0]} ({record[setting][1]})' for setting in _PLACED
                       if setting in record)
    return (f'Submitting {record["id"]} to {there}: {shlex.join([runner, *flags])} ({runner_from}){parallel}.\n'
            + (f'Slurm: {placed}.\n' if placed else '') + f'Outputs: {record["outdir"][0]} ({record["outdir"][1]})')


def _memory_notes(workflow: abt.Workflow, there: str, runner: str) -> list[Diagnostic]:
    """Emit an `E403` note at each step whose tool declares no memory."""
    given = (f'Toil gives it {DEFAULT_MEMORY_GIB} GiB on {there} (--defaultMemory {DEFAULT_MEMORY_GIB}Gi), and '
             'refuses to start it on a computer with less' if runner == Toil.name else
             f'its Slurm job on {there} asks for {DEFAULT_MEMORY_GIB} GiB (process.memory)')
    _, steps_without_mem = workflow_resource_summary(workflow)
    return [
        Diagnostic(
            Severity.NOTE,
            Code.E403,
            f'its tool declares no memory, so {given}: declare what it needs with `Needs(memory=...)`',
            fix='Declare explicit memory requirements on the tool.',
            span=span,
            locator=Locator(workflow=workflow.name, step_id=step_name),
        )
        for step_name, span in steps_without_mem
    ]
