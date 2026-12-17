"""A step that runs a `.wic` tool beside the workflow: tally_words.wic."""
from pathlib import Path

from sophios.api.python import Outputs, Step, Tool, Workflow


def workflow() -> Workflow:
    """Create a file, append a line, and count words with tally_words.wic."""
    touch = Step('touch', Tool.load('std/touch')).bind(filename='greeting.txt')
    append = (
        Step('append', Tool.load('std/append'))
        .bind(file=touch.outputs.file, str='Hello, Sophios')
    )
    tally_tool = Tool.load(Path(__file__).with_name('tally_words.wic'))
    tally = Step('tally_words', tally_tool).bind(text=append.outputs.file)
    return Workflow(
        'tool_document',
        steps=[touch, append, tally],
        outputs=Outputs(counts=tally.outputs.counts),
    )


if __name__ == '__main__':
    workflow().run()
