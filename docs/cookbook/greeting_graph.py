"""A graph: the greeting feeds two steps, and a third joins what they made."""
from pathlib import Path

from sophios.api.python import Outputs, Step, Tool, Workflow

HERE = Path(__file__).resolve().parent


def workflow() -> Workflow:
    """Shout and word-count in parallel, then join both into one report."""
    touch = Step('touch', Tool.load('std/touch')).bind(filename='greeting.txt')
    append = (
        Step('append', Tool.load('std/append'))
        .bind(file=touch.outputs.file, str='Hello, Sophios')
    )
    shout = (
        Step('shout', Tool.load(HERE / 'shout.cwl'))
        .bind(text=append.outputs.file)
    )
    word_count = (
        Step('word_count', Tool.load(HERE / 'word_count.cwl'))
        .bind(text=append.outputs.file)
    )
    combine = (
        Step('combine', Tool.load(HERE / 'combine.cwl'))
        .bind(text=shout.outputs.shouted, counts=word_count.outputs.counts)
    )
    return Workflow(
        'greeting_graph',
        steps=[touch, append, shout, word_count, combine],
        outputs=Outputs(report=combine.outputs.report),
    )


if __name__ == '__main__':
    workflow().run()
