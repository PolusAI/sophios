"""A graph: the greeting feeds two steps, and a third joins what they made."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'
HERE = Path(__file__).resolve().parent


def workflow() -> Workflow:
    """Shout the greeting and count its words, side by side, then put both in one report."""
    touch = Step(Tool.load(ADAPTERS / 'touch.cwl')(filename='greeting.txt'), name='touch')
    append = Step(Tool.load(ADAPTERS / 'append.cwl')(file=touch.outputs.file, str='Hello, Sophios'), name='append')
    shout = Step(Tool.load(HERE / 'shout.cwl')(text=append.outputs.file), name='shout')
    word_count = Step(Tool.load(HERE / 'word_count.cwl')(text=append.outputs.file), name='word_count')
    combine = Step(
        Tool.load(HERE / 'combine.cwl')(text=shout.outputs.shouted, counts=word_count.outputs.counts),
        name='combine',
    )
    return Workflow(
        'greeting_graph',
        steps=[touch, append, shout, word_count, combine],
        outputs=types.Outputs(report=combine.outputs.report),
    )


if __name__ == '__main__':
    workflow().run()
