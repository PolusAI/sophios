"""Shared compile and run settings below ``api``, ``cli``, ``sites``, and ``compute``, and the compute service's
request schema, which judges the Slurm settings of both ``compute`` and a Slurm site."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from importlib import resources
import json
from types import MappingProxyType
from typing import Any, ClassVar, Final

from jsonschema import Draft202012Validator

from .lang.diagnostics import Diagnostic, Severity, SophiosError
from .lang.error_codes import SophiosErrorCode
from .lang.spans import SourceSpan
from . import runners
from .runners import Cwltool, RunSettings, SlurmSettings
from .lang.aliases import Json

_FORMAT_RULES: Final = ('continue', 'break')

#: CLI option names belonging exclusively to ``--target cwl`` (used by deprecated ``run_args_dict``).
CWL_ONLY_CLI_OPTIONS: Final = frozenset({
    'inputs_file', 'pull_dir', 'no_provenance', 'cwl_inline_runtag', 'cwl_runner',
    'ignore_docker_install', 'ignore_docker_processes', 'docker_remove_entrypoints',
    'partial_failure_enable', 'partial_failure_success_codes', 'partial_failure_success_codes_range',
    'generate_cwl_workflow', 'quiet', 'cwl_inline_subworkflows', 'cachedir', 'graphviz',
    'graph_label_edges', 'graph_label_stepname', 'graph_inline_depth', 'graph_dark_theme',
})

#: CLI option names recognized as non-runner options when converting deprecated ``run_args_dict``.
IGNORED_CLI_OPTIONS: Final = frozenset({
    'h', 'help', 'yaml', 'generate_schemas', 'explain', 'version', 'insert_steps_automatically',
    'lang_version', 'allow_raw_cwl', 'target', 'inference_disable', 'no_inference_naming_conventions',
    'inference_strict', 'validate_plugins', 'diagnostics', 'check', 'run_local',
    'passthrough_flags', 'basepath', 'cwl_inline_runtag', 'partial_failure_enable',
    'partial_failure_success_codes', 'partial_failure_success_codes_range',
    'generate_cwl_workflow', 'cwl_inline_subworkflows', 'graphviz', 'graph_label_edges',
    'graph_label_stepname', 'graph_inline_depth', 'graph_dark_theme',
})

_RUN_BOOL_OPTIONS: Final = frozenset({
    'no_provenance', 'ignore_docker_install', 'ignore_docker_processes',
    'docker_remove_entrypoints', 'quiet', 'generate_run_script',
})

_RUN_STR_OPTIONS: Final = frozenset({
    'cwl_runner', 'container_engine', 'pull_dir', 'cachedir', 'outdir', 'inputs_file',
})


class ApiError(SophiosError):
    """A call the Python API could not carry out."""

    code: ClassVar[SophiosErrorCode]

    def __init__(self, *messages: str, span: SourceSpan | None = None) -> None:
        super().__init__(Diagnostic(Severity.ERROR, self.code, message, span) for message in messages)


class InvalidInferenceError(ApiError):
    """An ``Inference`` whose settings the compiler cannot be given."""

    code = SophiosErrorCode.INVALID_INFERENCE


@dataclass(frozen=True, slots=True)
class Inference:  # pylint: disable=too-many-instance-attributes
    """Every choice that alters how an unbound input is connected to an earlier output."""

    enabled: bool = True
    strict: bool = False
    naming_conventions: bool = True
    renamings: Sequence[tuple[str, str]] | None = None
    insert_steps: bool = False
    format_rules: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        for renaming in self.renamings or ():
            if not (isinstance(renaming, (tuple, list)) and len(renaming) == 2
                    and all(isinstance(part, str) for part in renaming)):
                raise InvalidInferenceError(
                    f"Inference.renamings holds {renaming!r}, which is not a pair of strings",
                    "write each renaming as (before, after), such as ('structure_', 'tpr_')")
        if self.renamings and not self.naming_conventions:
            raise InvalidInferenceError(
                "Inference.renamings is given but naming_conventions is False, so the renamings would do nothing",
                "set naming_conventions=True, or drop renamings")
        if self.format_rules and not self.insert_steps:
            raise InvalidInferenceError(
                "Inference.format_rules is given but insert_steps is False, so the format rules would do nothing",
                "set insert_steps=True, or drop format_rules")
        for name, rule in self.format_rules.items():
            if not isinstance(name, str) or rule not in _FORMAT_RULES:
                raise InvalidInferenceError(
                    f"Inference.format_rules maps {name!r} to {rule!r}, which is not 'continue' or 'break'",
                    "map each format to 'continue' or 'break'")
        if self.renamings is not None:
            object.__setattr__(self, 'renamings', tuple((before, after) for before, after in self.renamings))
        object.__setattr__(self, 'format_rules', MappingProxyType(dict(self.format_rules)))


def _enabled(value: Any) -> bool:
    """Return whether a yes/no style ``run_args_dict`` value is truthy."""
    return str(value).strip().lower() in {'1', 'true', 'yes', 'on'}


def from_run_args_dict(target: str, run_args_dict: Mapping[str, Any], given: RunSettings) -> RunSettings:
    """Convert deprecated ``run_args_dict`` entries over ``given`` into ``RunSettings``."""
    if target != 'cwl':
        refused = [key for key in run_args_dict if key in CWL_ONLY_CLI_OPTIONS]
        if refused:
            raise ValueError(
                f"target={target!r} runs no CWL runner, so it takes none of the run_args_dict keys "
                f"only a CWL run reads: {', '.join(map(repr, refused))}")
    defaults = Cwltool()
    values: dict[str, Any] = {
        'cwl_runner': runners.runners_of('cwl')[0].name,
        'container_engine': defaults.container_engine,
        'pull_dir': defaults.pull_dir,
        'ignore_docker_install': defaults.ignore_install,
        'ignore_docker_processes': defaults.ignore_processes,
        'no_provenance': not defaults.provenance,
        'docker_remove_entrypoints': defaults.remove_entrypoints,
        'cachedir': defaults.cachedir,
        'quiet': given.runner.quiet,
        'outdir': given.outdir,
        'inputs_file': given.inputs_file,
        'generate_run_script': given.generate_run_script,
    }
    flags: list[str] = []
    for key, value in run_args_dict.items():
        if key in _RUN_BOOL_OPTIONS:
            values[key] = _enabled(value)
        elif key in _RUN_STR_OPTIONS:
            values[key] = str(value)
        elif key in IGNORED_CLI_OPTIONS:
            continue
        elif target == 'cwl':
            flags.extend([f'--{key}', str(value)])
        else:
            flags.append(f'-{key}')
            if value:
                flags.append(str(value))
    runner_name = values['cwl_runner'] if target == 'cwl' else None
    runner = runners.build(
        target,
        runner_name,
        flags,
        container_engine=values['container_engine'],
        pull_dir=values['pull_dir'],
        ignore_install=values['ignore_docker_install'],
        ignore_processes=values['ignore_docker_processes'],
        provenance=not values['no_provenance'],
        remove_entrypoints=values['docker_remove_entrypoints'],
        cachedir=values['cachedir'],
        quiet=values['quiet'],
    )
    return RunSettings(runner, values['outdir'], values['inputs_file'], values['generate_run_script'])


#: The schema every request is checked against: the service's own, as Sophios was released with.
SCHEMA: Final[Json] = json.loads(resources.files('sophios').joinpath('run-request.schema.json').read_text('utf-8'))
#: Where the request holds each field of `SlurmSettings`: the leader's job, or each step's.
SLURM_FIELDS: Final = {'partition': ('leader', 'partition'), 'time': ('leader', 'time'),
                       'memory': ('leader', 'memory'), 'steps_partition': ('steps', 'partition'),
                       'steps_time': ('steps', 'time'), 'gpu_partition': ('steps', 'gpuPartition')}
#: What the user wrote, by where the request holds it: `SLURM_FIELDS` read backwards, and the rest of a RunConfig.
_WRITTEN: Final = {**{f'{job}.{key}': f'SlurmSettings({name}=...)' for name, (job, key) in SLURM_FIELDS.items()},
                   'basepath': 'relative_to(...)', 'workflowOutDir': 'RunConfig(...)', 'logLevel': 'log_level(...)'}
#: The schema's judge of the request's `leader` and `steps` alone, which hold the Slurm settings.
_SLURM_VALIDATOR: Final = Draft202012Validator({'$defs': SCHEMA['$defs'], 'properties': {
    job: SCHEMA['properties'][job] for job in ('leader', 'steps')}})


def slurm_problems(settings: SlurmSettings) -> list[str]:
    """The lines the compute client refuses `settings` with, each naming the field as the user wrote it: a value in a
    form the vendored schema does not take, and a time of 0, which the service refuses as it takes the run, since
    Slurm reads 0 as no limit. A Slurm site (`sophios.sites.Slurm`) refuses the same, in the same words."""
    jobs = slurm_jobs(settings)
    errors = list(_SLURM_VALIDATOR.iter_errors(jobs))
    refused = {tuple(error.absolute_path) for error in errors}
    return [*map(schema_problem, errors), *(
        _refused(_WRITTEN[f'{job}.time'], limit, SCHEMA['$defs'][job.capitalize()]['properties']['time']['description'])
        for job, fields in jobs.items() if isinstance(limit := fields.get('time'), str)
        and (job, 'time') not in refused and set(limit) <= set('0:-'))]


def slurm_jobs(settings: SlurmSettings) -> Json:
    """`settings` as the request holds them (`SLURM_FIELDS`), each job only when one of its fields is given."""
    jobs: Json = {}
    for name, (job, key) in SLURM_FIELDS.items():
        if (value := getattr(settings, name)) is not None:
            jobs.setdefault(job, {})[key] = value
    return jobs


def schema_problem(error: Any) -> str:
    """One line for a value the schema refuses: where it is, as the user wrote it, and what the field is, in the
    schema's words."""
    pointer = ''.join('/' + str(part).replace('~', '~0').replace('/', '~1') for part in error.absolute_path)
    where = request_field(pointer)
    where = _WRITTEN.get(where, where)
    what = error.schema.get('description') if isinstance(error.schema, dict) else None
    if what and error.validator in ('type', 'enum', 'pattern'):
        return _refused(where, error.instance, what)
    return f'{where}: {error.message}'


def _refused(where: str, value: Any, what: str) -> str:
    """The line for `value` at `where`, which is not `what`, in the schema's words."""
    return f'{where}: {value!r} is not {what}'


def request_field(pointer: str) -> str:
    """Where `pointer` (RFC 6901, into a request) is, as the author wrote it: an input by its name, or a field."""
    parts = [part.replace('~1', '/').replace('~0', '~') for part in pointer.split('/')[1:]]
    if len(parts) > 1 and parts[0] == 'inputs':
        return f'input {parts[1]}'
    return '.'.join(parts) or 'the request'
