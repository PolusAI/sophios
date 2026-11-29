from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import pytest

from sophios import config as sophios_config
import sophios.plugins
from sophios.lang.aliases import Json
from sophios.wic_types import Tools

REPO_ROOT = Path(__file__).resolve().parents[2]
_SIBLING_CWL = (
    ('global', 'image-workflows/cwl_adapters'),
    ('global', 'biobb_adapters/biobb_adapters'),
    ('global', 'mm-workflows/cwl_adapters'),
    ('gpu', 'mm-workflows/gpu'),
)
_SIBLING_WIC = (
    ('global', 'image-workflows/workflows'),
    ('global', 'mm-workflows/examples'),
)


@dataclass(frozen=True, slots=True)
class CorpusRegistry:
    """The explicit environment-dependent inputs used by corpus tests."""

    tools: Tools
    workflows: dict[str, dict[str, Path]]


def corpus_config() -> Json:
    """Load repo ``sophios.toml`` and include any sibling corpus repos checked out beside it."""
    loaded = sophios_config.load_config(REPO_ROOT)
    workspace = REPO_ROOT.parent
    cwl_paths: dict[str, list[str]] = {ns: list(paths) for ns, paths in loaded.get('search_paths_cwl', {}).items()}
    wic_paths: dict[str, list[str]] = {ns: list(paths) for ns, paths in loaded.get('search_paths_wic', {}).items()}
    for ns, rel in _SIBLING_CWL:
        candidate = workspace / rel
        if candidate.is_dir():
            cwl_paths.setdefault(ns, []).insert(0, str(candidate))
    for ns, rel in _SIBLING_WIC:
        candidate = workspace / rel
        if candidate.is_dir():
            wic_paths.setdefault(ns, []).append(str(candidate))
    return {**loaded, 'search_paths_cwl': cwl_paths, 'search_paths_wic': wic_paths}


@lru_cache(maxsize=1)
def workflow_paths() -> dict[str, dict[str, Path]]:
    """Discover workflow source paths without loading any process plugins."""
    return sophios.plugins.get_yml_paths(corpus_config())


@lru_cache(maxsize=1)
def load_test_registry() -> CorpusRegistry:
    """The corpus registry, discovered on first use and never at collection, so importing this module writes nothing."""
    return CorpusRegistry(sophios.plugins.get_tools_cwl(corpus_config()), workflow_paths())


@pytest.fixture(scope='session')
def corpus_registry() -> CorpusRegistry:
    """Explicit registry fixture for tests that exercise the discovered corpus."""
    return load_test_registry()
