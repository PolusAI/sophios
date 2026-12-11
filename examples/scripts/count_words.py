"""Build a tool in Python, then run it in a workflow."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'

wc_inputs = types.Inputs(text=types.File)
word_count = Tool(
    'word_count',
    inputs=wc_inputs,
    outputs=types.Outputs(counts=types.Output(types.File, types.stdout)),
    container='debian:bookworm-slim',
    command=['wc', '-w', wc_inputs.text],
    stdout='counts.txt',
)


def workflow() -> Workflow:
    """Create a file, write a line into it, and count its words."""
    touch = Step('touch', Tool.load(ADAPTERS / 'touch.cwl')).bind(filename='greeting.txt')
    append = Step('append', Tool.load(ADAPTERS / 'append.cwl')).bind(file=touch.outputs.file, str='Hello, Sophios')
    count = Step('word_count', word_count).bind(text=append.outputs.file)
    return Workflow('count_words', steps=[touch, append, count], outputs=types.Outputs(counts=count.outputs.counts))


if __name__ == '__main__':
    Path('word_count.wic').write_text(word_count.write_wic(), encoding='utf-8')
    workflow().run()
