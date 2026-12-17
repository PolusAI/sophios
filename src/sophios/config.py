"""Project configuration loaded from ``sophios.toml``."""

from pathlib import Path
import tomllib
from typing import Any, Final

type Json = dict[str, Any]

#: Name of the project configuration file walked upward from a workflow or working directory.
CONFIG_FILENAME: Final = 'sophios.toml'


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
    raw = tomllib.loads(config_file.read_text(encoding='utf-8'))
    resolved_base = config_file.resolve().parent
    result: Json = empty_config()
    for tag in ('search_paths_cwl', 'search_paths_wic'):
        section = raw.get(tag, {})
        if not isinstance(section, dict):
            raise TypeError(f'{tag} must be a table of namespace path lists, not {type(section).__name__}')
        resolved_section: dict[str, list[str]] = {}
        for namespace, paths in section.items():
            if not isinstance(paths, list):
                raise TypeError(f'{tag}.{namespace} must be a list of paths, not {type(paths).__name__}')
            resolved_section[namespace] = [str((resolved_base / path).resolve()) for path in paths]
        result[tag] = resolved_section
    raw_convs = raw.get('converters')
    if raw_convs is None and isinstance(raw.get('inference'), dict):
        raw_convs = raw['inference'].get('converters')
    if raw_convs is not None:
        if not isinstance(raw_convs, list):
            raise TypeError(f'converters must be a list of paths, not {type(raw_convs).__name__}')
        result['converters'] = [str((resolved_base / str(path)).resolve()) for path in raw_convs]
    return result


def load_config(start: Path | None = None) -> Json:
    """Find and read the nearest ``sophios.toml``, or return graceful empty defaults."""
    found = find_config(start)
    if found is None:
        return empty_config()
    return read_config_from_disk(found)
