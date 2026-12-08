"""The greeting graph with omitted inputs (loaded via legacy inference until 0.2.0 inference)."""
from pathlib import Path

from sophios.api.python import Workflow

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'
HERE = Path(__file__).resolve().parent


def workflow() -> Workflow:
    """Load `greeting_graph_inferred.wic` (which stops with an ambiguity error)."""
    return Workflow.load(HERE / 'greeting_graph_inferred.wic', search_dirs=(HERE, ADAPTERS))


if __name__ == '__main__':
    workflow().run()
