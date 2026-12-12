# See https://docs.pytest.org/en/7.1.x/example/simple.html
import sys
from pathlib import Path
from typing import Any

from hypothesis import is_hypothesis_test
import pytest

# Zone membership is defined by directory: anything under tests/contrib/ is
# contrib. The marker is derived from that rather than applied by hand, so the
# directory stays the single source of truth and the two cannot drift.
CONTRIB_DIR = Path(__file__).resolve().parent / 'tests' / 'contrib'

# `import cwltool.main` pulls in spython, which imports `pwd` at module scope —
# a POSIX-only module. A test that runs or imports cwltool therefore cannot run
# on Windows whatever lane names it. The test declares the dependency with
# `needs_cwltool`; this is the one place that knows what the dependency costs,
# so a second platform limitation does not mean editing every test that has one.
NO_CWLTOOL = sys.platform == 'win32'


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register the `--cwl_runner` choice on the pytest command line."""
    parser.addoption('--cwl_runner', type=str, required=False, default='cwltool',
                     choices=['cwltool', 'toil-cwl-runner'],
                     help='The CWL runner to use for running workflows locally.')


@pytest.fixture
def cwltool_available() -> bool:
    """Whether a cross-platform test can also validate its output with cwltool."""
    return not NO_CWLTOOL


@pytest.fixture
def cwl_runner(request: pytest.FixtureRequest) -> Any:
    """The CWL runner the suite was invoked with."""
    return request.config.getoption("--cwl_runner")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark every test under tests/contrib/ with the `contrib` marker, and every Hypothesis test with `property`.

    This hook is repo-wide by nature: pytest passes it every collected item
    regardless of where the conftest lives, which is why the zone is selected
    by path here rather than by placing the hook in a subdirectory.

    Both selection styles therefore agree:

        pytest tests/contrib          # by location
        pytest -m contrib             # by marker
        pytest tests/ -m "not contrib"

    It also skips `needs_cwltool` tests where cwltool cannot be imported, for
    the reason `NO_CWLTOOL` gives. Skipping at collection rather than asking
    each test to guard itself keeps the platform fact in one place.
    """
    for item in items:
        if item.path.resolve().is_relative_to(CONTRIB_DIR):
            item.add_marker(pytest.mark.contrib)
        if is_hypothesis_test(getattr(item, 'obj', None)):
            item.add_marker(pytest.mark.property)
        if NO_CWLTOOL and 'needs_cwltool' in item.keywords:
            item.add_marker(pytest.mark.skip(
                reason='cwltool imports spython, which imports pwd: POSIX only'))
