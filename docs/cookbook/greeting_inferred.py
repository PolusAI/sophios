"""The greeting workflow constructed via the 0.2.0 Python SDK."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Three-step greeting pipeline."""
    touch = Step('touch', Tool.load(ADAPTERS / 'touch.cwl')).bind(filename='greeting.txt')
    append = Step('append', Tool.load(ADAPTERS / 'append.cwl')).bind(file=touch.outputs.file, str='Hello, Sophios')
    cat = Step('cat', Tool.load(ADAPTERS / 'cat.cwl')).bind(file=append.outputs.file)
    return Workflow(
        'greeting_inferred',
        steps=[touch, append, cat],
        outputs=types.Outputs(message=cat.outputs.output),
    )


if __name__ == '__main__':
    workflow().run()
