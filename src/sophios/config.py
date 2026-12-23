"""Project configuration loaded from ``sophios.toml``."""

from pathlib import Path
import tomllib
from typing import Any, Final

from .diagnostics import Code, SophiosError, SourceSpan

type Json = dict[str, Any]

#: Name of the project configuration file walked upward from a workflow or working directory.
CONFIG_FILENAME: Final = 'sophios.toml'
_KNOWN_KEYS: Final = frozenset({'search_paths_cwl', 'search_paths_wic', 'converters', 'inference'})


def _config_err(config_file: Path, message: str, fix: str) -> SophiosError:
    return SophiosError.error(
        Code.E102,
        f'{config_file}: {message}',
        fix=fix,
        span=SourceSpan(str(config_file), 1, 1),
    )


def empty_config() -> Json:
    """Return graceful empty defaults when no ``sophios.toml`` exists."""
    return {
        'search_paths_cwl': {},
        'search_paths_wic': {},
        'converters': [],
    }


def find_config(start: Path | None = None) -> Path | None:
    """Walk upward from ``start``, then from the working directory, for ``sophios.toml``."""
    roots: list[Path] = []
    if start is not None:
        resolved = start.resolve()
        roots.append(resolved.parent if resolved.is_file() else resolved)
    cwd = Path.cwd()
    if cwd not in roots:
        roots.append(cwd)
    for root in roots:
        for directory in (root, *root.parents):
            candidate = directory / CONFIG_FILENAME
            if candidate.is_file():
                return candidate
    return None


def read_config_from_disk(config_file: Path) -> Json:
    """Read a ``sophios.toml`` file and resolve relative search paths against its directory."""
    try:
        raw = tomllib.loads(config_file.read_text(encoding='utf-8'))
    except tomllib.TOMLDecodeError as exc:
        raise _config_err(config_file, f'invalid TOML syntax: {exc}',
                          'Fix the TOML syntax error in sophios.toml.') from exc
    if unknown := sorted(set(raw) - _KNOWN_KEYS):
        allowed = ', '.join(sorted(_KNOWN_KEYS))
        raise _config_err(config_file, f'unknown configuration key(s): {", ".join(unknown)}', f'Use only {allowed}.')
    resolved_base = config_file.resolve().parent
    result: Json = empty_config()
    for tag in ('search_paths_cwl', 'search_paths_wic'):
        section = raw.get(tag, {})
        if not isinstance(section, dict):
            raise _config_err(
                config_file, f'{tag} must be a table, not {type(section).__name__}', f'Declare [{tag}] as a table.')
        resolved_section: dict[str, list[str]] = {}
        for namespace, paths in section.items():
            if not isinstance(paths, list):
                raise _config_err(config_file, f'{tag}.{namespace} must be a list of paths',
                                  f'Set {tag}.{namespace} to a list.')
            resolved_section[namespace] = [str((resolved_base / path).resolve()) for path in paths]
        result[tag] = resolved_section
    raw_convs = raw.get('converters')
    if raw_convs is None and isinstance(raw.get('inference'), dict):
        raw_convs = raw['inference'].get('converters')
    if raw_convs is not None:
        if not isinstance(raw_convs, list):
            raise _config_err(config_file, 'converters must be a list of paths',
                              'Set converters to a list of file paths.')
        result['converters'] = [str((resolved_base / str(path)).resolve()) for path in raw_convs]
    return result


def search_paths_from_config(project_config: Json) -> tuple[list[Path], dict[str, list[Path]]]:
    """Extract existing `(flat_global_dirs, namespace_dirs)` from a loaded `sophios.toml` dict."""
    ns_dirs: dict[str, list[Path]] = {}
    flat: list[Path] = []
    for section in ('search_paths_cwl', 'search_paths_wic'):
        for ns, paths in (project_config.get(section) or {}).items():
            for raw_p in paths:
                p = Path(str(raw_p))
                if p.is_dir():
                    ns_dirs.setdefault(str(ns), []).append(p)
                    if ns == 'global':
                        flat.append(p)
    return flat, ns_dirs


def resolve_search_paths(start: Path | None = None) -> tuple[list[Path], dict[str, list[Path]]]:
    """Load the nearest `sophios.toml` from `start` and return its existing search paths."""
    return search_paths_from_config(load_config(start))


def load_config(start: Path | None = None) -> Json:
    """Find and read the nearest ``sophios.toml``, or return graceful empty defaults."""
    found = find_config(start)
    if found is None:
        return empty_config()
    return read_config_from_disk(found)
