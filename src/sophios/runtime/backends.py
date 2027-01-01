"""Runner backends (`cwltool`, `toil-cwl-runner`, `nextflow`) for local and remote site execution."""
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import re
import shlex
import tempfile
from types import MappingProxyType
from typing import Any, Final, Protocol

from sophios.doors.nextflow import (
    NEXTFLOW_CONFIG,
    NEXTFLOW_PARAMS,
    NEXTFLOW_SCRIPT,
    NF_ENGINE_CONFIG,
    NF_OUTPUT_MARKER,
    NF_TOLERATED_MARKER,
)
from ..diagnostics import Code, Diagnostic, Severity, SophiosError
from ..driver import write_artifact
from ..runners import Cwltool, Nextflow, Runner, RunPolicy, RunSettings, Toil, answer_policy
from . import preflight, setup
from ._bundle import (
    PreparedLowered,
    check_nextflow_engine,
    cwl_containers_from_files,
    directory_literal,
    read_inputs_yaml,
)
from .preflight import ContainerImage, strip_terminal_codes

type Json = dict[str, Any]
type Read = Callable[[str], str | None]

_ENV_VAR_NAME: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NEXTFLOW_NAMES: Final = "nextflow_names.json"
_PIPE_SECRETS_PY: Final = (
    "import json,os,sys;"
    "s,*p=sys.argv[1:];"
    "d=json.load(open(s,encoding='utf-8')) or {};"
    "d.update({p[i+1]:os.environ[p[i]] for i in range(0,len(p),2)});"
    "json.dump(d,sys.stdout)"
)

_JOB_ENDED: Final = re.compile(
    r"\[job (?P<job>.+?)\] (?:exited with status: (?P<status>-?\d+)"
    r"|was terminated by signal: (?P<signal>\w+)|completed (?P<completed>\w+))\s*$"
)
_NEXTFLOW_FAILED: Final = re.compile(
    r"Error executing process > '(?P<failed>[^']+)'"
    r"|Process `(?P<exited>[^`]+)` terminated with an error exit status "
    r"\((?P<status>-?\d+)\)"
)


def _check_env_var_names(env_vars: Mapping[str, str]) -> None:
    invalid = [key for key in env_vars if not _ENV_VAR_NAME.fullmatch(key)]
    if invalid:
        names = ", ".join(repr(key) for key in invalid)
        raise ValueError(
            f"Not an environment variable name: {names}. A name is letters, digits "
            "and underscores, and does not start with a digit."
        )


@dataclass(frozen=True, slots=True)
class RunRequest:
    """Description of a workflow execution across CLI, `Workflow.run`, and remote sites."""

    workflow_name: str
    basepath: Path
    run: RunSettings
    documents: tuple[str, ...] | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    beside: AbstractContextManager[None] = field(default_factory=nullcontext)
    diagnostics: tuple[Diagnostic, ...] = ()
    script_wrapper: Callable[[str], str] | None = None
    secrets: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        _check_env_var_names(self.env)


def check_cwl_secrets(secrets: Sequence[tuple[str, str]], env: Mapping[str, str]) -> None:
    """Raise `SophiosError(E401)` if any declared CWL secret is unset in `env`."""
    problems = [
        Diagnostic(
            Severity.ERROR,
            Code.E401,
            f"Secret {name!r} is not set in the environment.",
            fix=f"Export {name} in your shell (or pass env={{'{name}': ...}} in Python) before running.",
        )
        for name, _ in secrets
        if name not in env
    ]
    if problems:
        raise SophiosError(problems)


def cwl_secret_stdin(
    base_job: Path,
    secrets: Sequence[tuple[str, str]],
    env: Mapping[str, str],
) -> bytes:
    """Return in-memory CWL job JSON bytes overlaying `secrets` from `env` onto `base_job`."""
    check_cwl_secrets(secrets, env)
    merged = read_inputs_yaml(base_job) if base_job.is_file() else {}
    for env_name, port_id in secrets:
        merged[port_id] = env[env_name]
    return json.dumps(merged).encode("utf-8")


def cwl_secret_pipe_sh(argv: Sequence[str], secrets: Sequence[tuple[str, str]]) -> str:
    """Pipe `argv[-1]` overlaid with secret env vars into CWL runner stdin (`-`), touching zero files."""
    if not secrets:
        return shlex.join(argv)
    checks = "; ".join(
        f"[ -n \"${{{env_name}+x}}\" ] || {{ echo 'Secret {env_name} is not set' >&2; exit 1; }}"
        for env_name, _ in secrets
    )
    pairs = [arg for pair in secrets for arg in pair]
    feeder = shlex.join(["python3", "-c", _PIPE_SECRETS_PY, argv[-1], *pairs])
    runner = shlex.join([*argv[:-1], "-"])
    return f"{checks}; {feeder} | {runner}"


@dataclass(frozen=True, slots=True)
class Launch:
    """Child process argv, environment overlay, working directory, output folder, and optional stdin."""

    argv: tuple[str, ...]
    env: Mapping[str, str]
    cwd: Path | None
    outdir: str
    stdin: bytes | None = None


@dataclass(frozen=True, slots=True)
class Outcome:
    """Parsed workflow outputs, failed step statuses, and tolerated failures after runner exit."""

    outputs: Json | None
    failed: Mapping[str, int | str | None]
    tolerated: tuple[tuple[str, int], ...] = ()


class Backend(Protocol):
    """Target/runner backend interface."""

    @property
    def writes_summary(self) -> bool:
        """Whether the runner writes `output_<name>.json` directly."""

    def write(self, lowered: PreparedLowered, basepath: Path, *, run: RunSettings) -> setup.Prepared:
        """Write runner documents under `basepath`."""

    def needs(self, documents: Sequence[Path], jobs: Sequence[preflight.Job]) -> preflight.Needs:
        """Inspect container and job requirements of `documents`."""

    def prepare(self, lowered: PreparedLowered, basepath: Path, settings: setup.Settings) -> setup.Prepared:
        """Write documents under `basepath` and run local pre-flight checks / image pulls."""

    def launch(self, request: RunRequest) -> Launch:
        """Construct the runner's `Launch` specification."""

    def outcome(self, request: RunRequest, exit_code: int, stdout: str, log: str, read: Read) -> Outcome:
        """Extract outputs and failed step records after runner completion."""


def container_flags(container_engine: str) -> list[str]:
    """Return CWL runner CLI flags selecting `container_engine`."""
    if container_engine == "docker":
        return []
    if container_engine == "singularity":
        return ["--singularity"]
    return ["--user-space-docker-cmd", container_engine]


def _documents(basepath: str, request: RunRequest) -> list[str]:
    if request.documents is not None:
        return list(request.documents)
    return [f"{basepath}/{request.workflow_name}.cwl", f"{basepath}/{request.workflow_name}_inputs.yml"]


def _provenance_flags(basepath: str, request: RunRequest) -> list[str]:
    return ["--provenance", f"{basepath}/provenance/{request.workflow_name}"] if request.run.runner.provenance else []


def failed_steps(lines: Iterable[str]) -> dict[str, int | str | None]:
    """Extract failed CWL jobs and their exit codes or signals from cwltool log lines."""
    ended: dict[str, int | str] = {}
    failed: dict[str, int | str | None] = {}
    for line in lines:
        hit = _JOB_ENDED.search(strip_terminal_codes(line))
        if hit is None:
            continue
        job = hit["job"]
        if hit["status"] is not None:
            ended[job] = int(hit["status"])
        elif hit["signal"] is not None:
            ended[job] = hit["signal"]
        elif hit["completed"] != "success":
            failed[job] = ended.get(job)
    return failed


class _Cwl:
    """Shared CWL file-writing and container-inspection behavior for `cwltool` and `Toil`."""

    empty_directory = staticmethod(directory_literal)

    def write(self, lowered: PreparedLowered, basepath: Path, *, run: RunSettings) -> setup.Prepared:
        """Write CWL workflow bundle and job file under `basepath`."""
        return setup.write(lowered, basepath, inputs_file=run.inputs_file, empty_directory=self.empty_directory)

    def needs(self, documents: Sequence[Path], jobs: Sequence[preflight.Job]) -> preflight.Needs:
        """Extract `ContainerImage` entries from CWL documents on disk."""
        raw_reqs = cwl_containers_from_files(documents)
        images = tuple(
            ContainerImage(
                pull=r["pull"],
                image_id=r["image_id"],
                load=r["load"],
                import_=r["import_"],
                build=r["build"],
            )
            for r in raw_reqs
        )
        return preflight.Needs(tuple(documents), images, tuple(jobs))

    def prepare(self, lowered: PreparedLowered, basepath: Path, settings: setup.Settings) -> setup.Prepared:
        """Write CWL bundle and execute pre-flight checks and image pulls."""
        return setup.prepare(lowered, basepath, settings, empty_directory=self.empty_directory, needs=self.needs)


class CwltoolBackend(_Cwl):
    """`cwltool` runner backend."""

    writes_summary: Final = True

    def launch(self, request: RunRequest) -> Launch:
        """Build `cwltool_filterlog` argv."""
        basepath = str(request.basepath)
        runner, outdir = request.run.runner, request.run.outdir
        argv = [
            runner.program,
            "--disable-pull",
            *(["--quiet"] if runner.quiet else []),
            *_provenance_flags(basepath, request),
            *container_flags(runner.container_engine),
            "--write-summary",
            f"{basepath}/output_{request.workflow_name}.json",
            "--skip-schemas",
            "--relax-path-checks",
            "--move-outputs",
            "--enable-ext",
            "--outdir",
            outdir,
        ]
        if runner.keep_going:
            argv += ["--on-error", "continue"]
        if runner.cache_dir:
            argv += ["--cachedir", runner.cache_dir]
        argv += [*runner.flags, *_documents(basepath, request)]
        return Launch(tuple(argv), dict(request.env), None, outdir)

    def outcome(self, request: RunRequest, exit_code: int, stdout: str, log: str, read: Read) -> Outcome:
        """Read `output_<name>.json` summary, failed cwltool jobs, and tolerated step records."""
        del stdout
        summary = read(f"output_{request.workflow_name}.json") if exit_code == 0 else None
        return Outcome(
            None if summary is None else json.loads(summary),
            failed_steps(log.splitlines()),
            recorded_tolerated(log),
        )


class ToilBackend(_Cwl):
    """`toil-cwl-runner` backend."""

    writes_summary: Final = False

    @staticmethod
    def empty_directory(name: str) -> Json:
        """Encode an empty directory using Toil's `encode_directory` URI."""
        from toil.lib.directory import encode_directory

        return {"class": "Directory", "basename": name, "location": encode_directory({})}

    def launch(self, request: RunRequest) -> Launch:
        """Build `toil-cwl-runner` argv."""
        basepath = str(request.basepath)
        runner, outdir = request.run.runner, request.run.outdir
        argv = [runner.program, *container_flags(runner.container_engine), "--relax-path-checks"]
        if request.secrets:
            argv.append("--enable-ext")
        if "slurm" not in runner.flags:
            argv += _provenance_flags(basepath, request)
        if runner.keep_going:
            argv += ["--stopOnFirstFailure", "false"]
        has_clean = any(flag == "--clean" or flag.startswith("--clean=") for flag in runner.flags)
        default_clean = "always" if request.run.script_only else "onSuccess"
        argv += [
            "--outdir",
            outdir,
            "--jobStore",
            f"file:{basepath}/jobStore_{request.workflow_name}",
            *([] if has_clean else ["--clean", default_clean]),
            "--noLinkImports",
            "--disableProgress",
            *runner.flags,
            *_documents(basepath, request),
        ]
        return Launch(tuple(argv), dict(request.env), None, outdir)

    def outcome(self, request: RunRequest, exit_code: int, stdout: str, log: str, read: Read) -> Outcome:
        """Parse Toil's trailing JSON output object from stdout."""
        del request, log, read
        return Outcome(_last_json_object(stdout) if exit_code == 0 else None, {})


def _last_json_object(text: str) -> Json | None:
    start = text.rfind("\n{") + 1
    if not text.startswith("{", start):
        return None
    try:
        parsed = json.loads(text[start:])
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def nextflow_directory(basepath: Path, workflow_name: str) -> Path:
    """Return `<basepath>/nextflow_<workflow_name>` holding Nextflow pipeline files and work dir."""
    return basepath / f"nextflow_{workflow_name}"


def nextflow_failed_steps(lines: Iterable[str]) -> dict[str, int | None]:
    """Extract failed Nextflow process names and exit statuses from log lines."""
    failed: dict[str, int | None] = {}
    for line in lines:
        hit = _NEXTFLOW_FAILED.search(line)
        if hit is None:
            continue
        process = (hit["failed"] or hit["exited"]).split(" (", 1)[0].rsplit(":", 1)[-1]
        if hit["status"] is None:
            failed.setdefault(process, None)
        else:
            failed[process] = int(hit["status"])
    return failed


def recorded_outputs(stdout: str) -> Iterator[tuple[str, Any]]:
    """Yield `(output_name, wire_value)` pairs from `sophios-output` marker lines on Nextflow stdout."""
    for line in stdout.splitlines():
        _, has_marker, record = line.partition(f"{NF_OUTPUT_MARKER} ")
        if not has_marker:
            continue
        parsed = json.loads(record)
        if isinstance(parsed, list) and len(parsed) == 2 and isinstance(parsed[0], str):
            yield parsed[0], parsed[1]
        elif isinstance(parsed, Mapping):
            for out_name, out_val in parsed.items():
                yield str(out_name), out_val


def recorded_tolerated(text: str) -> tuple[tuple[str, int], ...]:
    """Extract `(step, exit_code)` pairs from `sophios-tolerated` marker lines."""
    entries: list[tuple[str, int]] = []
    prefix = f"{NF_TOLERATED_MARKER} "
    for line in text.splitlines():
        _, has_marker, record = line.partition(prefix)
        if not has_marker:
            continue
        try:
            parsed = json.loads(record)
        except ValueError:
            continue
        if isinstance(parsed, Mapping) and isinstance(parsed.get("step"), str) and isinstance(parsed.get("exit_code"), int):
            entries.append((parsed["step"], parsed["exit_code"]))
    return tuple(entries)


def cwl_objects(value: Any) -> Any:
    """Normalize Nextflow File/Directory output records into CWL File/Directory objects."""
    match value:
        case {"class": "File" | "Directory" as kind, "path": str() as path} if "location" not in value:
            return {
                "class": kind,
                "location": Path(path).as_uri(),
                "path": path,
                "basename": value.get("basename", Path(path).name),
            }
        case dict():
            return {k: cwl_objects(v) for k, v in value.items()}
        case list():
            return [cwl_objects(item) for item in value]
    return value


class NextflowBackend:
    """`nextflow` DSL2 runner backend."""

    writes_summary: Final = False

    def needs(self, documents: Sequence[Path], jobs: Sequence[preflight.Job]) -> preflight.Needs:
        """Inspect container images from `nextflow_names.json` or `container` directives in `workflow.nf`."""
        containers: list[ContainerImage] = []
        if documents:
            names_path = documents[0].parent / _NEXTFLOW_NAMES
            if names_path.is_file():
                meta = json.loads(names_path.read_text(encoding="utf-8"))
                for img in (meta.get("containers") or {}).values():
                    if isinstance(img, str):
                        containers.append(ContainerImage(pull=img))
            elif documents[0].is_file():
                text = documents[0].read_text(encoding="utf-8")
                for match in re.finditer(r'^\s*container\s+[\'"]([^\'"]+)[\'"]', text, re.MULTILINE):
                    containers.append(ContainerImage(pull=match.group(1)))
        return preflight.Needs(tuple(documents), tuple(containers), tuple(jobs))

    def check(self, needs: preflight.Needs, settings: RunSettings) -> None:
        """Run local Nextflow pre-flight checks (paths, outdir, `nextflow -version`, container engine)."""
        problems = (
            preflight.path_problems(needs.jobs)
            + preflight.outdir_problems(settings)
            + preflight.nextflow_problems(settings)
        )
        if needs.containers:
            problems += preflight.engine_problems(needs.images, settings)
        if problems:
            raise SophiosError(problems)

    def write(self, lowered: PreparedLowered, basepath: Path, *, run: RunSettings) -> setup.Prepared:
        """Write the compiled pipeline as it is into `<basepath>/nextflow_<workflow>/`, the run's config lines added."""
        engine = run.runner.container_engine
        check_nextflow_engine(engine)
        wf_name = lowered.workflow.name
        directory = nextflow_directory(basepath, wf_name)
        files = dict(lowered.artifact.files)
        extra_cfg = list(run.config)
        if run.runner.keep_going and not any("errorStrategy" in line for line in extra_cfg):
            extra_cfg.extend(answer_policy(RunPolicy(), Nextflow.name, keep_going=True).config)
        files[NEXTFLOW_CONFIG] = files.get(NEXTFLOW_CONFIG, "") + "".join(f"{line}\n" for line in extra_cfg)
        write_artifact(replace(lowered.artifact, files=files), directory)
        written_docs = [directory / rel for rel in (NEXTFLOW_SCRIPT, NEXTFLOW_CONFIG, NEXTFLOW_PARAMS) if rel in files]

        folders: list[str] = []
        for out_port in sorted(lowered.output_targets):
            raw_v = lowered.job_inputs.get(out_port)
            if isinstance(raw_v, Mapping) and raw_v.get("class") == "Directory":
                p = raw_v.get("path")
                if isinstance(p, str) and "://" not in p:
                    folders.append(p)
        return setup.Prepared(wf_name, tuple(written_docs), tuple(folders))

    def prepare(self, lowered: PreparedLowered, basepath: Path, settings: setup.Settings) -> setup.Prepared:
        """Write Nextflow bundle, verify machine pre-flight, and create writable output folders."""
        if not settings.check:
            return self._prepare(lowered, basepath, settings)
        with tempfile.TemporaryDirectory(prefix="sophios-check-") as scratch:
            return self._prepare(lowered, Path(scratch), settings)

    def _prepare(self, lowered: PreparedLowered, basepath: Path, settings: setup.Settings) -> setup.Prepared:
        written = self.write(lowered, basepath, run=settings.run)
        filtered = replace(
            settings,
            bound={name: val for name, val in settings.bound.items() if name not in lowered.output_targets},
        )
        jobs = setup.preflight_jobs(filtered, lowered.output_targets)
        self.check(self.needs(written.documents, jobs), settings.run)
        if not settings.check:
            for folder in written.folders:
                Path(folder).mkdir(parents=True, exist_ok=True)
        return written

    def launch(self, request: RunRequest) -> Launch:
        """Build `nextflow` CLI invocation running inside `nextflow_directory`."""
        directory = nextflow_directory(request.basepath, request.workflow_name)
        runner, outdir = request.run.runner, request.run.outdir
        argv = [
            runner.program,
            "-C",
            str(directory / NEXTFLOW_CONFIG),
            "run",
            str(directory / NEXTFLOW_SCRIPT),
            "-params-file",
            str(directory / NEXTFLOW_PARAMS),
            "-work-dir",
            str(directory / "work"),
            "-output-dir",
            outdir,
            "-ansi-log",
            "false",
            *runner.flags,
        ]
        return Launch(tuple(argv), {**request.env, "NXF_SYNTAX_PARSER": "v2"}, directory, outdir)

    def outcome(self, request: RunRequest, exit_code: int, stdout: str, log: str, read: Read) -> Outcome:
        """Map recorded Nextflow outputs and failed processes back to Sophios names."""
        names_file = read(str(nextflow_directory(Path(), request.workflow_name) / _NEXTFLOW_NAMES))
        names = json.loads(names_file) if names_file is not None else {"processes": {}, "outputs": {}}
        proc_map = names.get("processes", {})
        out_map = names.get("outputs", {})
        failed = {proc_map.get(proc, proc): status for proc, status in nextflow_failed_steps(log.splitlines()).items()}
        tolerated = tuple((proc_map.get(proc, proc), code) for proc, code in recorded_tolerated(stdout))
        if exit_code != 0:
            return Outcome(None, failed, tolerated)
        outputs = {out_map.get(name, name): cwl_objects(val) for name, val in recorded_outputs(stdout)}
        return Outcome(outputs, failed, tolerated)


_BACKENDS: Final[Mapping[str, Backend]] = MappingProxyType(
    {Cwltool.name: CwltoolBackend(), Toil.name: ToilBackend(), Nextflow.name: NextflowBackend()}
)


def backend(runner: Runner) -> Backend:
    """Return the `Backend` corresponding to `runner`."""
    return _BACKENDS[runner.name]
