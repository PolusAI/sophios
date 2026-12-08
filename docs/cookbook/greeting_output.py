"""The greeting file, returned under a name of its own: a workflow output."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """The greeting workflow, with append's file named ``greeting``."""
    touch = Step(Tool.load(ADAPTERS / 'touch.cwl')(filename='greeting.txt'), name='touch')
    append = Step(Tool.load(ADAPTERS / 'append.cwl')(file=touch.outputs.file, str='Hello, Sophios'), name='append')
    cat = Step(Tool.load(ADAPTERS / 'cat.cwl')(file=append.outputs.file), name='cat')
    return Workflow(
        'greeting_output',
        steps=[touch, append, cat],
        outputs=types.Outputs(greeting=append.outputs.file),
    )


if __name__ == '__main__':
    workflow().run()
