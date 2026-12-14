"""A step that runs a tool written in .wic: tally_words.wic, beside the workflow."""
from pathlib import Path

from sophios.api.python import Outputs, Step, Tool, Workflow


def workflow() -> Workflow:
    """Create a file, append a line, and count its words with tally_words.wic."""
    touch = Step('touch', Tool.load('std/touch')).bind(filename='greeting.txt')
    append = Step('append', Tool.load('std/append')).bind(file=touch.outputs.file, str='Hello, Sophios')
    tally = Step('tally_words', Tool.load(Path(__file__).with_name('tally_words.wic'))).bind(text=append.outputs.file)
    return Workflow(
        'tool_document',
        steps=[touch, append, tally],
        outputs=Outputs(counts=tally.outputs.counts),
    )


if __name__ == '__main__':
    workflow().run()
