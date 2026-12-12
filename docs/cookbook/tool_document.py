"""A step that runs a tool written in .wic: tally_words.wic, beside the workflow."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Create a file, append a line, and count its words with tally_words.wic."""
    touch = Step('touch', Tool.load(ADAPTERS / 'touch.cwl')).bind(filename='greeting.txt')
    append = Step('append', Tool.load(ADAPTERS / 'append.cwl')).bind(file=touch.outputs.file, str='Hello, Sophios')
    tally = Step('tally_words', Tool.load(Path(__file__).with_name('tally_words.wic'))).bind(text=append.outputs.file)
    return Workflow(
        'tool_document',
        steps=[touch, append, tally],
        outputs=types.Outputs(counts=tally.outputs.counts),
    )


if __name__ == '__main__':
    workflow().run()
