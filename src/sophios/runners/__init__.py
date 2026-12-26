"""The programs that run a compiled workflow, the one value that describes a local run, and the configuration a run
is given wherever it runs.

`Cwltool`, `Toil` and `Nextflow` are what `Workflow.run(runner=...)` takes and the command line's flags build; a
`RunSettings` is a runner and what is given to the job. A `RunConfig`, with its `SlurmSettings`, is where a run's
outputs go and how its jobs are run, the same object for a local run, a site and the compute service, which each read
it with `read_config`. This module imports nothing from Sophios, so the command line's parser reads its defaults here
without importing a backend.
"""
import copy
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, ClassVar, Final, Literal, NamedTuple, Self, TypeAlias, get_args

from .protocols import AfterFailure, PolicyAnswer, RunPolicy, answer_policy

__all__ = [
    "AfterFailure",
    "Cwltool",
    "InputValues",
    "LogLevel",
    "Nextflow",
    "RUNNERS",
    "RunConfig",
    "RunPolicy",
    "RunSettings",
    "Runner",
    "SlurmSettings",
    "Toil",
    "Watch",
]


@dataclass(frozen=True, slots=True)
class InputValues:
    """Typed runtime workflow inputs constructed via `Inputs.of(...)` or `Inputs.load(path)`."""

    values: Mapping[str, Any] = field(default_factory=dict)
    source_file: Path | None = None


def unwrap_inputs(inputs: InputValues | None) -> tuple[Mapping[str, Any] | None, Path | None]:
    """Validate `inputs` is `InputValues | None` and return `(values_or_none, source_file_or_none)`."""
    if inputs is None:
        return None, None
    if not isinstance(inputs, InputValues):
        raise TypeError(
            f"`inputs` must be built with `Inputs.of(...)` or `Inputs.load(path)`, not {type(inputs).__name__}"
        )
    if inputs.source_file is not None:
        return (inputs.values if inputs.values else None), inputs.source_file
    return inputs.values, None


@dataclass(frozen=True, init=False)
class _Runner:
    """What every runner holds: the arguments it is given, before the documents, unchecked."""

    flags: tuple[str, ...]
    keep_going: bool

    #: As `--runner` and the diagnostics name it.
    name: ClassVar[str]
    #: The language it is given a workflow in (`'cwl'` or `'nextflow'`).
    target: ClassVar[str]
    #: The program a run calls.
    program: ClassVar[str]
    #: What to do when the program is missing.
    install: ClassVar[str]

    def evolve(self, **changes: Any) -> Self:
        """This runner with `changes` made to its settings."""
        changed = copy.copy(self)
        for setting, value in changes.items():
            object.__setattr__(changed, setting, value)
        return changed


@dataclass(frozen=True, init=False)
class _CwlRunner(_Runner):
    """What a CWL runner is told about the machine and the images: see `Cwltool` for each setting."""

    container_engine: str
    pull_dir: str
    ignore_install: bool
    ignore_processes: bool
    provenance: bool
    remove_entrypoints: bool
    target: ClassVar[str] = 'cwl'

    def __init__(self, *flags: str, container_engine: str = 'docker', pull_dir: str = '', ignore_install: bool = False,
                 ignore_processes: bool = False, provenance: bool = True, remove_entrypoints: bool = False,
                 keep_going: bool = False) -> None:
        for name, value in (('flags', flags), ('container_engine', container_engine), ('pull_dir', pull_dir),
                            ('ignore_install', ignore_install), ('ignore_processes', ignore_processes),
                            ('provenance', provenance), ('remove_entrypoints', remove_entrypoints),
                            ('keep_going', keep_going)):
            object.__setattr__(self, name, value)


@dataclass(frozen=True, init=False)
class Cwltool(_CwlRunner):
    """cwltool, the reference runner.

    Args:
        flags: Arguments for cwltool, before the documents.
        container_engine: `docker`, `podman`, `singularity`, or another docker-compatible command.
        pull_dir: Where `singularity` images are pulled; '' for the working directory.
        ignore_install: Do not check that the container engine is installed.
        ignore_processes: Do not check that the engine runs few enough processes.
        provenance: Have cwltool write its record of the run under the base path.
        remove_entrypoints: Run the workflow's images without their entrypoints.
        cache_dir: Where cwltool caches a job whose tool and inputs are unchanged; '' for no cache.
        quiet: Pass cwltool `--quiet`, which hides its own log; each tool's own messages still print.
    """

    cache_dir: str
    quiet: bool
    name: ClassVar[str] = 'cwltool'
    program: ClassVar[str] = 'cwltool_filterlog'
    install: ClassVar[str] = 'install Sophios in this environment (pip install sophios), which provides it'

    def __init__(self, *flags: str, container_engine: str = 'docker', pull_dir: str = '', ignore_install: bool = False,
                 ignore_processes: bool = False, provenance: bool = True, remove_entrypoints: bool = False,
                 cache_dir: str = '', quiet: bool = True, keep_going: bool = False) -> None:
        super().__init__(*flags, container_engine=container_engine, pull_dir=pull_dir, ignore_install=ignore_install,
                         ignore_processes=ignore_processes, provenance=provenance,
                         remove_entrypoints=remove_entrypoints, keep_going=keep_going)
        object.__setattr__(self, 'cache_dir', cache_dir)
        object.__setattr__(self, 'quiet', quiet)


@dataclass(frozen=True, init=False)
class Toil(_CwlRunner):
    """Toil's CWL runner, `toil-cwl-runner`: the settings of `Cwltool` but `cache_dir` and `quiet`, which Toil does
    not read."""

    name: ClassVar[str] = 'toil-cwl-runner'
    program: ClassVar[str] = 'toil-cwl-runner'
    install: ClassVar[str] = 'install Toil (pip install "toil[cwl]")'
    cache_dir: ClassVar[str] = ''
    quiet: ClassVar[bool] = False


@dataclass(frozen=True, init=False)
class Nextflow(_Runner):
    """Nextflow, which runs the pipeline the target `nextflow` lowers a workflow to.

    Args:
        flags: Its options, as it spells them: `Nextflow('-process.executor', 'slurm', '-resume')`.
        container_engine: What runs the pipeline's containers, `docker` or `singularity`: the pipeline is written
            for it, and another is refused where it is written.
    """

    container_engine: str
    name: ClassVar[str] = 'nextflow'
    target: ClassVar[str] = 'nextflow'
    program: ClassVar[str] = 'nextflow'
    install: ClassVar[str] = 'install Nextflow (https://www.nextflow.io/docs/latest/install.html)'
    # The settings of a CWL runner it has none of.
    pull_dir: ClassVar[str] = ''
    ignore_install: ClassVar[bool] = False
    ignore_processes: ClassVar[bool] = False
    provenance: ClassVar[bool] = False
    remove_entrypoints: ClassVar[bool] = False
    cache_dir: ClassVar[str] = ''
    quiet: ClassVar[bool] = False

    def __init__(self, *flags: str, container_engine: str = 'docker', keep_going: bool = False) -> None:
        object.__setattr__(self, 'flags', flags)
        object.__setattr__(self, 'container_engine', container_engine)
        object.__setattr__(self, 'keep_going', keep_going)


Runner: TypeAlias = Cwltool | Toil | Nextflow

#: Every runner, the default of its target first.
RUNNERS: Final[tuple[type[Runner], ...]] = get_args(Runner)


def runners_of(target: str) -> tuple[type[Runner], ...]:
    """Return the runner classes supported for `target`, with its default first.

    Args:
        target: Compilation target name (`'cwl'` or `'nextflow'`).

    Returns:
        Ordered tuple of `Runner` classes (empty if `target` is unknown).
    """
    return tuple(runner for runner in RUNNERS if runner.target == target)


def named(target: str, name: str) -> type[Runner]:
    """Look up a `Runner` class for `target` by CLI name.

    Args:
        target: Compilation target name (`'cwl'` or `'nextflow'`).
        name: Runner name (`'cwltool'`, `'toil-cwl-runner'`, or `'nextflow'`).

    Returns:
        The matching `Runner` class.

    Raises:
        ValueError: If `target` has no runner with that name.
    """
    for runner in runners_of(target):
        if runner.name == name:
            return runner
    raise ValueError(f"No backend runs {target} with {name!r}; the runners are "
                     f"{', '.join(runner.name for runner in runners_of(target))}.")


def build(target: str, name: str | None, flags: Iterable[str], **settings: Any) -> Runner:
    """Instantiate a `Runner` for `target`, keeping only settings that runner understands.

    `cache_dir` and `quiet` apply only to `Cwltool`; `Nextflow` accepts only
    `container_engine`.

    Args:
        target: Compilation target name (`'cwl'` or `'nextflow'`).
        name: Explicit runner name, or `None` to use the target's default runner.
        flags: Passthrough CLI flags forwarded to the runner executable.
        **settings: Optional keyword settings filtered to fields declared on the runner.

    Returns:
        A configured `Cwltool`, `Toil`, or `Nextflow` instance.

    Raises:
        ValueError: If `target` has no runner called `name`.
    """
    runner = runners_of(target)[0] if name is None else named(target, name)
    own = {field.name for field in fields(runner)}
    return runner(*flags, **{setting: value for setting, value in settings.items() if setting in own})


@dataclass(frozen=True, slots=True)
class RunSettings:
    """One run, here or on a site: its runner, and what is given to the job.

    Attributes:
        runner: The program that runs it, with its flags and settings; the target is `runner.target`.
        outdir: The outputs folder, a CWL runner's `--outdir` or Nextflow's `-output-dir`; '' for
            `<basepath>/outdir_<runner>_<name>_<time>`.
        inputs_file: A job file whose values win over the workflow's, or ''.
        script_only: Write `<basepath>/run.sh` with the runner's command instead of running it.
        config: Lines added to the `nextflow.config` a Nextflow run reads; a CWL runner has none.
    """

    runner: Runner
    outdir: str = ''
    inputs_file: str = ''
    script_only: bool = False
    config: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class SlurmSettings:
    """Where a run's Slurm jobs go and how long they may last, each a string in Slurm's own form, checked where it is
    used. A field about a job the run does not have is not used, never refused: a local run and a `Machine` have no
    Slurm job, and cwltool no step jobs.

    Args:
        partition: The partition of the leader, the job that lasts the whole run.
        time: The leader's time limit, such as `2:00:00` or `1-00:00:00`.
        memory: The leader's memory, such as `8G`.
        steps_partition: The partition of each step's own job, Toil's or Nextflow's.
        steps_time: The time limit of each step's own job.
        gpu_partition: Where a step that asks for a GPU goes.
    """

    partition: str | None = None
    time: str | None = None
    memory: str | None = None
    steps_partition: str | None = None
    steps_time: str | None = None
    gpu_partition: str | None = None


#: Toil's log levels, which `RunConfig.log_level` takes.
LogLevel: TypeAlias = Literal['DEBUG', 'INFO', 'WARNING', 'ERROR']


@dataclass(frozen=True, slots=True)
class Watch:
    """Live sidecar observer run beside a workflow as matching work files appear or grow.

    Args:
        observer: Observer `Workflow`, `Tool`, or path to a `.wic` file.
        live: Mapping of observer `File` / `List(File)` input port names to glob patterns matched under
            the main run's live work directory and output directory.
        inputs: Optional static `Path` or scalar inputs bound to other observer ports.
        on: Optional port name (or tuple of names) in `live` whose changes trigger a tick; defaults to
            any port in `live`.
        interval: Minimum seconds between observer runs.
        max_runs: Maximum number of observer runs (including the final tick on exit 0).
        name: Optional directory label under `<run>/watch/`; defaults to the observer's name.
        runner: Optional runner override for the observer (defaults to the main run's runner,
            leader-local on Slurm).
    """

    observer: Any
    live: Mapping[str, str]
    inputs: InputValues | Mapping[str, Any] = field(default_factory=dict)
    on: str | tuple[str, ...] | None = None
    interval: float = 60.0
    max_runs: int = 20
    name: str | None = None
    runner: Runner | None = None

    def __post_init__(self) -> None:
        if isinstance(self.inputs, InputValues):
            object.__setattr__(self, 'inputs', dict(self.inputs.values))


class RunConfig:
    """Where a run's outputs go and how its jobs are run: the same object for a local run (`Workflow.run(config=)`),
    a site (`sophios.sites`) and the compute service. Made with the outputs folder, and given the rest by setters
    that set and return it, so the calls chain::

        RunConfig('results').relative_to('/shared/lab').slurm_settings(SlurmSettings(time='2:00:00'))

    A second call of a setter replaces the first. What no setter sets is the place's own: the working directory, no
    Slurm settings, the default log level.

    Args:
        workflow_out_dir: The outputs folder, which every output lands in. Relative, it is read from `relative_to`,
            which a site and the compute service then require, or, in a local run without one, from the working
            directory; absolute, it is used as it is, and takes no `relative_to`. None for the place's own: a local
            run's `<basepath>/outdir_<runner>_<name>_<time>`, the run's own folder elsewhere.
    """

    def __init__(self, workflow_out_dir: str | None = None) -> None:
        self._out_dir = workflow_out_dir
        self._relative_to: str | None = None
        self._slurm = SlurmSettings()
        self._log_level: LogLevel | None = None
        self._watches: tuple[Watch, ...] = ()
        self._policy: RunPolicy | None = None

    def relative_to(self, path: str) -> Self:
        """Set the absolute base folder from which relative output and input paths are resolved.

        Args:
            path: Absolute POSIX path on the execution host (maps to `basepath` on the
                compute service).

        Returns:
            This `RunConfig` instance for method chaining.
        """
        self._relative_to = path
        return self

    def slurm_settings(self, settings: SlurmSettings) -> Self:
        """Attach Slurm partition, wall-time, and memory settings for cluster runs.

        Ignored on local runs and `sites.Machine` where no Slurm jobs are submitted.

        Args:
            settings: A `SlurmSettings` instance.

        Returns:
            This `RunConfig` instance for method chaining.
        """
        self._slurm = settings
        return self

    def log_level(self, level: LogLevel) -> Self:
        """Set Toil's `--logLevel` (`'DEBUG'`, `'INFO'`, `'WARNING'`, or `'ERROR'`).

        Ignored by `cwltool` and `nextflow`.

        Args:
            level: Logging verbosity level passed to Toil.

        Returns:
            This `RunConfig` instance for method chaining.
        """
        self._log_level = level
        return self

    def watch(self, *watches: Watch) -> Self:
        """Attach one or more live `Watch` observers to run beside the workflow.

        A second call replaces the first (pass no arguments to clear).

        Args:
            *watches: `Watch` declarations specifying observer workflows/tools and live file globs.

        Returns:
            This `RunConfig` instance for method chaining.
        """
        for item in watches:
            if not isinstance(item, Watch):
                raise TypeError(f'watch() expects Watch instances, got {item!r}')
        self._watches = tuple(watches)
        return self

    def policy(self, policy: RunPolicy) -> Self:
        """Attach a `RunPolicy` (retries, max parallelism, failure handling) to this run configuration.

        Args:
            policy: A `RunPolicy` instance.

        Returns:
            This `RunConfig` instance for method chaining.
        """
        if not isinstance(policy, RunPolicy):
            raise TypeError(f'policy() expects a RunPolicy instance, got {policy!r}')
        self._policy = policy
        return self


class ReadConfig(NamedTuple):
    """What a `RunConfig` says, as `read_config` reads it, and its problems, a line each in the user's words."""

    out_dir: str | None
    relative_to: str | None
    slurm: SlurmSettings
    log_level: LogLevel | None
    problems: tuple[str, ...]
    watches: tuple[Watch, ...] = ()
    policy: RunPolicy | None = None


#: How the compute service reads an outputs folder: absolute when it is a path from `/` or a `file:` URL, in any case
#: of letters; relative when it is neither, nor any other URL (`URL_SCHEME`), nor a path written for a shell
#: (`SHELL_PATH`), which the service refuses on its own, in its own words, and a site by the same two.
_SERVICE_ABSOLUTE: Final = re.compile('/|file:', re.IGNORECASE)
#: A URL's scheme first, as the compute service's driver reads one: `C:` too.
URL_SCHEME: Final = re.compile(r'[A-Za-z][A-Za-z0-9+.-]*:')
#: A path written for a shell: `~` first, or a `$VARIABLE` anywhere, which the compute service's driver refuses and no
#: shell on a site expands.
SHELL_PATH: Final = re.compile(r'~|.*\$[{A-Za-z_]', re.DOTALL)


def read_config(config: RunConfig | None, *, local: bool) -> ReadConfig:
    """`config` (None says nothing) as a run reads it, `local`ly or where there is no working directory, on a site
    or the compute service: the one place the rules of its outputs folder and `relative_to` live. Every door reads it
    here and reports the problems its own way, a `config` that is not a RunConfig, such as the folder itself, among
    them; a site also refuses what this leaves to the service (`sophios.sites._site.site_config`).

    The rules: `relative_to` needs an outputs folder, and is an absolute path; an absolute outputs folder takes no
    `relative_to`; and, but in a local run, which reads it from the working directory, a relative outputs folder needs
    `relative_to`. Locally a path is absolute as this machine reads it; on the compute service as the service does,
    which judges, and refuses, what is neither absolute nor relative to it, and every value that is not a string.
    """
    if config is None:
        return ReadConfig(None, None, SlurmSettings(), None, ())
    if not isinstance(config, RunConfig):
        return ReadConfig(None, None, SlurmSettings(), None, (
            f"config={config!r} is not a RunConfig: make one, as RunConfig('results')",))
    out, relative_to = config._out_dir, config._relative_to
    watches = config._watches
    policy = config._policy
    if not local and not all(isinstance(path, str) for path in (out, relative_to) if path is not None):
        return ReadConfig(out, relative_to, config._slurm, config._log_level, (), watches, policy)

    def absolute(path: str) -> bool:
        return Path(path).is_absolute() if local else _SERVICE_ABSOLUTE.match(path) is not None
    problems = []
    if relative_to is not None and out is None:
        problems.append(f'relative_to({relative_to!r}) is given with no outputs folder to read from it: name one, '
                        f"as RunConfig('results').relative_to({relative_to!r})")
    if relative_to is not None and not (Path(relative_to).is_absolute() if local else relative_to.startswith('/')):
        problems.append(f'relative_to({relative_to!r}) is not an absolute path: give the folder the relative '
                        'paths are read from as one')
    if out is not None and relative_to is not None and absolute(out):
        problems.append(f'the outputs folder {out!r} is an absolute path, and relative_to({relative_to!r}) is '
                        'given: give the folder relative to it, or give no relative_to')
    if out is not None and relative_to is None and not local and not (
            out.startswith('/') or URL_SCHEME.match(out) or SHELL_PATH.match(out)):
        problems.append(f'the outputs folder {out!r} is relative, and no relative_to is given to read it from, '
                        'as there is no working directory where the run runs: give relative_to(path), or an '
                        'absolute folder')
    return ReadConfig(out, relative_to, config._slurm, config._log_level, tuple(problems), watches, policy)
