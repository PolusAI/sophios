"""Project configuration loaded from ``sophios.toml``."""

import os
from pathlib import Path
import tomllib
from typing import Any, Final

type Json = dict[str, Any]

#: Name of the project configuration file walked upward from a workflow or working directory.
CONFIG_FILENAME: Final = 'sophios.toml'

#: The renamings Sophios ships when a configuration omits ``renaming_conventions``.
SHIPPED_RENAMINGS: Final[tuple[tuple[str, str], ...]] = (
    ('energy_', 'edr_'),
    ('structure_', 'tpr_'),
    ('traj_', 'trr_'),
)


def empty_config() -> Json:
    """Return graceful empty defaults when no ``sophios.toml`` exists."""
    return {
        'search_paths_cwl': {},
        'search_paths_wic': {},
        'inference_rules': {},
        'converters': [],
    }


def renamings_of(config: Json) -> list[tuple[str, str]]:
    """Return ``renaming_conventions`` from ``config``, or shipped defaults when omitted."""
    if 'renaming_conventions' not in config:
        return list(SHIPPED_RENAMINGS)
    return [(str(before), str(after)) for before, after in config['renaming_conventions']]


def find_config(start: Path | None = None) -> Path | None:
    """Walk upward from ``start``, then from the working directory, for ``sophios.toml``."""
    roots: list[Path] = []
    if start is not None:
        resolved = Path(os.path.abspath(start))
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
    resolved_base = Path(os.path.abspath(config_file)).parent
    result: Json = empty_config()
    for tag in ('search_paths_cwl', 'search_paths_wic'):
        section = raw.get(tag, {})
        if not isinstance(section, dict):
            raise TypeError(f'{tag} must be a table of namespace path lists, not {type(section).__name__}')
        resolved_section: dict[str, list[str]] = {}
        for namespace, paths in section.items():
            if not isinstance(paths, list):
                raise TypeError(f'{tag}.{namespace} must be a list of paths, not {type(paths).__name__}')
            resolved_section[namespace] = [os.path.abspath(resolved_base / path) for path in paths]
        result[tag] = resolved_section
    if 'inference_rules' in raw:
        rules = raw['inference_rules']
        if not isinstance(rules, dict):
            raise TypeError(f'inference_rules must be a table, not {type(rules).__name__}')
        result['inference_rules'] = {str(key): str(val) for key, val in rules.items()}
    if 'renaming_conventions' in raw:
        conventions = raw['renaming_conventions']
        if not isinstance(conventions, list):
            raise TypeError(
                f'renaming_conventions must be a list of [before, after] pairs, not {type(conventions).__name__}')
        result['renaming_conventions'] = [[str(before), str(after)] for before, after in conventions]
    raw_convs = raw.get('converters')
    if raw_convs is None and isinstance(raw.get('inference'), dict):
        raw_convs = raw['inference'].get('converters')
    if raw_convs is not None:
        if not isinstance(raw_convs, list):
            raise TypeError(f'converters must be a list of paths, not {type(raw_convs).__name__}')
        result['converters'] = [os.path.abspath(resolved_base / str(path)) for path in raw_convs]
    return result


def load_config(start: Path | None = None) -> Json:
    """Find and read the nearest ``sophios.toml``, or return graceful empty defaults."""
    found = find_config(start)
    if found is None:
        return empty_config()
    return read_config_from_disk(found)
