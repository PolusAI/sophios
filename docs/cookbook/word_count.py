"""A step that names its tool by path: a .cwl file beside the workflow."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Create a file, append a line, and count its words with word_count.cwl."""
    touch = Step(Tool.load(ADAPTERS / 'touch.cwl')(filename='greeting.txt'), name='touch')
    append = Step(Tool.load(ADAPTERS / 'append.cwl')(file=touch.outputs.file, str='Hello, Sophios'), name='append')
    count = Step(
        Tool.load(Path(__file__).with_name('word_count.cwl'))(text=append.outputs.file),
        name='word_count',
    )
    return Workflow('word_count', steps=[touch, append, count], outputs=types.Outputs(counts=count.outputs.counts))


if __name__ == '__main__':
    workflow().run()
