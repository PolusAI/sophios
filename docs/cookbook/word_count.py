"""A step that names its tool by path: a .cwl file beside the workflow."""
from pathlib import Path

from sophios.api.python import Outputs, Step, Tool, Workflow


def workflow() -> Workflow:
    """Create a file, append a line, and count its words with word_count.cwl."""
    touch = Step('touch', Tool.load('std/touch')).bind(filename='greeting.txt')
    append = (
        Step('append', Tool.load('std/append'))
        .bind(file=touch.outputs.file, str='Hello, Sophios')
    )
    count_tool = Tool.load(Path(__file__).with_name('word_count.cwl'))
    count = Step('word_count', count_tool).bind(text=append.outputs.file)
    return Workflow(
        'word_count',
        steps=[touch, append, count],
        outputs=Outputs(counts=count.outputs.counts),
    )


if __name__ == '__main__':
    workflow().run()
