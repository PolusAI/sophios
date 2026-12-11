"""A graph: the greeting feeds two steps, and a third joins what they made."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'
HERE = Path(__file__).resolve().parent


def workflow() -> Workflow:
    """Shout the greeting and count its words, side by side, then put both in one report."""
    touch = Step('touch', Tool.load(ADAPTERS / 'touch.cwl')).bind(filename='greeting.txt')
    append = Step('append', Tool.load(ADAPTERS / 'append.cwl')).bind(file=touch.outputs.file, str='Hello, Sophios')
    shout = Step('shout', Tool.load(HERE / 'shout.cwl')).bind(text=append.outputs.file)
    word_count = Step('word_count', Tool.load(HERE / 'word_count.cwl')).bind(text=append.outputs.file)
    combine = Step('combine', Tool.load(HERE / 'combine.cwl'))
    combine = combine.bind(text=shout.outputs.shouted, counts=word_count.outputs.counts)
    return Workflow(
        'greeting_graph',
        steps=[touch, append, shout, word_count, combine],
        outputs=types.Outputs(report=combine.outputs.report),
    )


if __name__ == '__main__':
    workflow().run()
