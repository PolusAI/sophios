"""Build a tool in Python, then run it in a workflow."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'

wc_inputs = types.Inputs(text=types.File())
word_count = Tool(
    'word_count',
    inputs=wc_inputs,
    outputs=types.Outputs(counts=types.Output(types.File(), stdout=True)),
    container='debian:bookworm-slim',
    command=['wc', '-w', wc_inputs.text],
    stdout='counts.txt',
)


def workflow() -> Workflow:
    """Create a file, write a line into it, and count its words."""
    touch = Step(Tool.load(ADAPTERS / 'touch.cwl')(filename='greeting.txt'), name='touch')
    append = Step(Tool.load(ADAPTERS / 'append.cwl')(file=touch.outputs.file, str='Hello, Sophios'), name='append')
    count = Step(word_count(text=append.outputs.file), name='word_count')
    return Workflow('count_words', steps=[touch, append, count], outputs=types.Outputs(counts=count.outputs.counts))


if __name__ == '__main__':
    Path('word_count.wic').write_text(word_count.write_wic(), encoding='utf-8')
    workflow().run()
