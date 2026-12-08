"""The greeting workflow constructed via the 0.2.0 Python SDK."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Three-step greeting pipeline."""
    touch = Step(Tool.load(ADAPTERS / 'touch.cwl')(filename='greeting.txt'), name='touch')
    append = Step(Tool.load(ADAPTERS / 'append.cwl')(file=touch.outputs.file, str='Hello, Sophios'), name='append')
    cat = Step(Tool.load(ADAPTERS / 'cat.cwl')(file=append.outputs.file), name='cat')
    return Workflow(
        'greeting_inferred',
        steps=[touch, append, cat],
        outputs=types.Outputs(message=cat.outputs.output),
    )


if __name__ == '__main__':
    workflow().run()
