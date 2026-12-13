"""Build a tool in Python, then run it in a workflow."""
from pathlib import Path

from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow, stdout
from sophios.api.python.types import File

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'

wc_inputs = Inputs(text=File)
wc_outputs = Outputs(counts=stdout('counts.txt'))
word_count = Tool(
    'word_count',
    inputs=wc_inputs,
    outputs=wc_outputs,
    container='debian:bookworm-slim',
    command=['wc', '-w', wc_inputs.text],
)


def workflow() -> Workflow:
    """Create a file, write a line into it, and count its words."""
    touch = Step('touch', Tool.load(ADAPTERS / 'touch.cwl')).bind(filename='greeting.txt')
    append = Step('append', Tool.load(ADAPTERS / 'append.cwl')).bind(file=touch.outputs.file, str='Hello, Sophios')
    count = Step('word_count', word_count).bind(text=append.outputs.file)
    outputs = Outputs(counts=count.outputs.counts)
    return Workflow('count_words', steps=[touch, append, count], outputs=outputs)


if __name__ == '__main__':
    word_count.write('word_count.wic')
    workflow().run()
