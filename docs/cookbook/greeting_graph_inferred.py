"""The greeting graph with its connections left out: inference reads the list in order."""
from pathlib import Path

from sophios.api.python.workflow import Step, Workflow


#: The example CWL tools in this repository.
ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """The steps of greeting_graph.py, with no input connected by hand."""
    touch = Step(clt_path=ADAPTERS / 'touch.cwl')
    touch.inputs.filename = 'greeting.txt'
    append = Step(clt_path=ADAPTERS / 'append.cwl')
    append.inputs.str = 'Hello, Sophios'
    shout = Step(clt_path=Path(__file__).with_name('shout.cwl'))
    word_count = Step(clt_path=Path(__file__).with_name('word_count.cwl'))
    combine = Step(clt_path=Path(__file__).with_name('combine.cwl'))
    return Workflow([touch, append, shout, word_count, combine], 'greeting_graph_inferred')


if __name__ == '__main__':
    workflow().run()
