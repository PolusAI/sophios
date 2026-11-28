"""Shared compile and run settings below ``api``, ``cli``, ``sites``, and ``compute``."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, ClassVar, Final

from .lang.diagnostics import Diagnostic, Severity, SophiosError
from .lang.error_codes import SophiosErrorCode
from .lang.spans import SourceSpan
from .runtime import runners
from .runtime.runners import Cwltool, RunSettings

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
