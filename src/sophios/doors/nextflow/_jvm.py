"""Nextflow JVM / `nf-lang` locator, AST extraction runner, and companion config/params reader."""
import ast
from collections.abc import Mapping
import contextlib
from dataclasses import dataclass, field, replace
import functools
from importlib import resources
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any

from sophios import diagnostics
from .. import programs
from .codec import nf_diag

__all__ = [
    "CompanionConfig",
    "ProcessConfig",
    "extract_nf_ast",
    "has_nextflow_jvm",
    "read_companion_config",
    "unit_texts",
]

_VER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")
_FLAT_PARAM_RE = re.compile(r"^params\.([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)$")
_FLAT_ENV_RE = re.compile(r"^env\.([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)$")
_FLAT_SHELL_RE = re.compile(r"^process\.shell\s*=\s*(\[.*\])$")
_FLAT_DIRECTIVE_RE = re.compile(
    r"^process\.(?:'withName:([A-Za-z_][A-Za-z0-9_]*)'\.)?(container|cpus|memory|time)\s*=\s*(.+)$"
)


@dataclass(frozen=True, slots=True)
class ProcessConfig:
    """The directives one `process` scope of the config sets, as Nextflow printed them."""

    container: str | None = None
    cpus: int | None = None
    memory: str | int | None = None
    time: str | int | None = None


@dataclass(frozen=True, slots=True)
class CompanionConfig:
    """What the importer takes from a project's `nextflow.config` and `nextflow_params.json`.

    `units` holds the bytes and milliseconds of the memory and time values, once Nextflow's own parsers gave them.
    """

    params: Mapping[str, Any] = field(default_factory=dict)
    shell: tuple[str, ...] | None = None
    env: tuple[tuple[str, str], ...] = ()
    every_process: ProcessConfig = ProcessConfig()
    named: Mapping[str, ProcessConfig] = field(default_factory=dict)
    units: Mapping[str, int] = field(default_factory=dict)


def _ver_key(name: str) -> tuple[int, int, int]:
    m = _VER_RE.match(name)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else (0, 0, 0)


@functools.cache
def _find_java_bin() -> str | None:
    for env_key in ("NXF_JAVA_HOME", "JAVA_HOME"):
        if (jhome := os.environ.get(env_key)) and (cand := Path(jhome) / "bin/java").is_file():
            return str(cand)
    if (on_path := shutil.which("java")) is not None:
        return on_path
    jhome_tool = Path("/usr/libexec/java_home")
    if jhome_tool.is_file():
        proc = subprocess.run([str(jhome_tool), "-v", "17+"], capture_output=True, text=True, check=False)
        if proc.returncode == 0 and (cand := Path(proc.stdout.strip()) / "bin/java").is_file():
            return str(cand)
    return None


def _scan_dist_root(dist_root: Path, preferred_ver: str | None) -> Path | None:
    if not dist_root.is_dir():
        return None
    if preferred_ver:
        exact = dist_root / preferred_ver / f"nextflow-{preferred_ver}-one.jar"
        if exact.is_file():
            return exact
    jars = sorted(
        (
            jar
            for sub in dist_root.iterdir()
            if sub.is_dir() and _ver_key(sub.name) >= (25, 0, 0)
            for jar in sub.glob("nextflow-*-one.jar")
        ),
        key=lambda p: _ver_key(p.parent.name),
        reverse=True,
    )
    return jars[0] if jars else None


@functools.cache
def _find_nextflow_jar(nf_exe: str) -> Path | None:
    """The one-jar the `nextflow` at `nf_exe` runs, from the places its launcher keeps it."""
    if (nxf_bin := os.environ.get("NXF_BIN")) and nxf_bin.endswith(".jar") and Path(nxf_bin).is_file():
        return Path(nxf_bin).resolve()
    pref_ver = os.environ.get("NXF_VER")
    roots: list[Path] = []
    if nxf_dist := os.environ.get("NXF_DIST"):
        roots.append(Path(nxf_dist))
    roots.append(Path(nf_exe).resolve().parent.parent / "share/nextflow/dist")
    nxf_home = Path(os.environ.get("NXF_HOME", Path.home() / ".nextflow"))
    roots.append(nxf_home / "framework")

    for root in roots:
        if (jar_path := _scan_dist_root(root, pref_ver)) is not None:
            return jar_path

    subprocess.run(
        [nf_exe, "-version"],
        env=os.environ | {"NXF_ANSI_LOG": "false"},
        capture_output=True,
        text=True,
        check=False,
    )
    for root in roots:
        if (jar_path := _scan_dist_root(root, pref_ver)) is not None:
            return jar_path
    return None


def has_nextflow_jvm() -> bool:
    """Return True iff the `nextflow` a run uses, its `nf-lang` one-jar and Java 17+ are available."""
    nf_exe = programs.runner_program("nextflow")
    return nf_exe is not None and _find_java_bin() is not None and _find_nextflow_jar(nf_exe) is not None


@functools.cache
def _ast_dump_script_path() -> Path:
    src = resources.files(__package__).joinpath("ast_dump.groovy").read_text(encoding="utf-8")
    digest = hex(hash(src) & 0xFFFFFFFF)[2:]
    out = Path(tempfile.gettempdir()) / f"sophios_nf_ast_dump_{os.getpid()}_{digest}.groovy"
    out.write_text(src, encoding="utf-8")
    return out


def extract_nf_ast(
    entry_path: Path, span: diagnostics.SourceSpan | None = None, units: tuple[str, ...] = ()
) -> tuple[dict[str, Any] | None, tuple[diagnostics.Diagnostic, ...]]:
    """Run Nextflow's `nf-lang` v2 `ScriptParser` on `entry_path`; it also converts the `units` texts."""
    nf_exe = programs.runner_program("nextflow")
    java_bin = _find_java_bin()
    nf_jar = _find_nextflow_jar(nf_exe) if nf_exe is not None else None
    if java_bin is None or nf_jar is None:
        return None, (
            nf_diag(
                diagnostics.Code.E103,
                f"Cannot import Nextflow script {str(entry_path)!r}: Java 17+ and Nextflow 26+ are required",
                "Install Java 17+ and Nextflow 26+ so `nf-lang` can parse `.nf` scripts.",
                span,
            ),
        )
    command = [
        java_bin,
        "-Dfile.encoding=UTF-8",
        "-cp",
        str(nf_jar),
        "groovy.ui.GroovyMain",
        str(_ast_dump_script_path()),
        str(entry_path),
        *units,
    ]
    proc = subprocess.run(
        command,
        cwd=entry_path.parent,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        detail = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
        return None, (
            diagnostics.Diagnostic(
                diagnostics.Severity.ERROR,
                diagnostics.Code.E103,
                f"Nextflow AST extractor failed on {entry_path.name!r}",
                fix="Verify the `.nf` file is readable UTF-8 and Nextflow 26+ is installed.",
                span=span or diagnostics.SourceSpan(str(entry_path), 1, 1),
                target="nextflow",
                upstream=detail,
            ),
        )
    return dict(json.loads(proc.stdout)), ()


def _parse_flat_val(raw: str) -> Any:
    txt = raw.strip()
    if txt in ("true", "false"):
        return txt == "true"
    if txt == "null":
        return None
    if len(txt) >= 2 and txt[0] == txt[-1] and txt[0] in ("'", '"'):
        return txt[1:-1]
    if txt.startswith("[") and txt.endswith("]"):
        try:
            items = ast.literal_eval(txt)
        except (ValueError, SyntaxError):
            return txt
        return items if isinstance(items, list) else txt
    with contextlib.suppress(ValueError):
        return int(txt)
    try:
        return float(txt)
    except ValueError:
        return txt


def _flat_scalar(raw: str) -> str | int | None:
    """A quoted string or a whole number as `nextflow config -flat` prints it; None for anything else."""
    txt = raw.strip()
    if len(txt) >= 2 and txt[0] == txt[-1] and txt[0] in ("'", '"'):
        return txt[1:-1]
    return int(txt) if txt.isdecimal() else None


def _process_config(values: Mapping[str, str | int]) -> ProcessConfig:
    container = values.get("container")
    cpus = values.get("cpus")
    return ProcessConfig(
        container if isinstance(container, str) else None,
        cpus if isinstance(cpus, int) else None,
        values.get("memory"),
        values.get("time"),
    )


def _unreadable_config(
    cfg_file: Path, detail: str, span: diagnostics.SourceSpan | None
) -> tuple[diagnostics.Diagnostic, ...]:
    return (
        diagnostics.Diagnostic(
            diagnostics.Severity.ERROR,
            diagnostics.Code.E103,
            f"Cannot read {cfg_file.name!r} beside the Nextflow script",
            fix="Install Nextflow 26+ where Sophios runs and check that `nextflow config` accepts the file.",
            span=span or diagnostics.SourceSpan(str(cfg_file), 1, 1),
            target="nextflow",
            upstream=detail,
        ),
    )


def _flat_config(
    cfg_file: Path, span: diagnostics.SourceSpan | None
) -> tuple[str | None, tuple[diagnostics.Diagnostic, ...]]:
    """What `nextflow config -flat` prints for the project of `cfg_file`, run by the `nextflow` a run uses."""
    nf_exe = programs.runner_program("nextflow")
    if nf_exe is None:
        return None, _unreadable_config(cfg_file, "no `nextflow` in this Python environment or on PATH", span)
    proc = subprocess.run(
        [nf_exe, "config", "-flat", str(cfg_file.parent)],
        cwd=cfg_file.parent,
        env=os.environ | {"NXF_ANSI_LOG": "false", "NXF_OFFLINE": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
        return None, _unreadable_config(cfg_file, detail, span)
    return proc.stdout, ()


def _config_from_flat(flat: str) -> CompanionConfig:
    """Keep the params, env, shell and process directives among the lines `nextflow config -flat` printed."""
    params: dict[str, Any] = {}
    env: dict[str, str] = {}
    shell: tuple[str, ...] | None = None
    scopes: dict[str | None, dict[str, str | int]] = {}
    for line in flat.splitlines():
        stripped = line.strip()
        if (param := _FLAT_PARAM_RE.match(stripped)) is not None:
            params[param.group(1)] = _parse_flat_val(param.group(2))
        elif (variable := _FLAT_ENV_RE.match(stripped)) is not None:
            value = _flat_scalar(variable.group(2))
            if value is not None:
                env[variable.group(1)] = str(value)
        elif (shell_line := _FLAT_SHELL_RE.match(stripped)) is not None:
            words = _parse_flat_val(shell_line.group(1))
            if isinstance(words, list) and all(isinstance(word, str) for word in words):
                shell = tuple(words)
        elif (directive := _FLAT_DIRECTIVE_RE.match(stripped)) is not None:
            value = _flat_scalar(directive.group(3))
            if value is not None:
                scopes.setdefault(directive.group(1), {})[directive.group(2)] = value
    every_process = _process_config(scopes.pop(None, {}))
    named = {str(name): _process_config(values) for name, values in scopes.items()}
    return CompanionConfig(params, shell, tuple(env.items()), every_process, named)


def _params_file(directory: Path) -> dict[str, Any]:
    """The values in `nextflow_params.json`, the params file a Sophios bundle writes; empty when there is none."""
    params_json = directory / "nextflow_params.json"
    if not params_json.is_file():
        return {}
    try:
        loaded = json.loads(params_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def read_companion_config(
    directory: Path, span: diagnostics.SourceSpan | None = None
) -> tuple[CompanionConfig | None, tuple[diagnostics.Diagnostic, ...]]:
    """Read `nextflow.config` and `nextflow_params.json` beside a script; a config Nextflow cannot print is refused."""
    config = CompanionConfig()
    cfg_file = directory / "nextflow.config"
    if cfg_file.is_file():
        flat, refusal = _flat_config(cfg_file, span)
        if flat is None:
            return None, refusal
        config = _config_from_flat(flat)
    return replace(config, params={**config.params, **_params_file(directory)}), ()


def unit_texts(config: CompanionConfig) -> tuple[str, ...]:
    """The config's `memory=` and `time=` values, for the parser step to convert with Nextflow's own unit code."""
    scopes = (config.every_process, *config.named.values())
    memories = [f"memory={scope.memory}" for scope in scopes if scope.memory is not None]
    times = [f"time={scope.time}" for scope in scopes if scope.time is not None]
    return tuple(dict.fromkeys([*memories, *times]))
