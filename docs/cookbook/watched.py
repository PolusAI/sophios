"""A real-time analysis: `watched.wic` runs `cat` beside `cwltool` via legacy `cwl_subinterpreter`."""
from pathlib import Path

from sophios.api.python import Workflow

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Load `watched.wic` alongside its `cwl_subinterpreter` sidecar declaration."""
    return Workflow.load(Path(__file__).with_name('watched.wic'), search_dirs=(ADAPTERS,))


if __name__ == '__main__':
    workflow().run()
