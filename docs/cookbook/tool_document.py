"""A step that runs a tool written in .wic: tally_words.wic, beside the workflow."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Create a file, append a line, and count its words with tally_words.wic."""
    touch = Step(Tool.load(ADAPTERS / 'touch.cwl')(filename='greeting.txt'), name='touch')
    append = Step(Tool.load(ADAPTERS / 'append.cwl')(file=touch.outputs.file, str='Hello, Sophios'), name='append')
    tally = Step(
        Tool.load(Path(__file__).with_name('tally_words.wic'))(text=append.outputs.file),
        name='tally_words',
    )
    return Workflow(
        'tool_document',
        steps=[touch, append, tally],
        outputs=types.Outputs(counts=tally.outputs.counts),
    )


if __name__ == '__main__':
    workflow().run()
