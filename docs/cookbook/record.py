"""Two file outputs combined into one `List(File)` input."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Concatenate the outputs of two steps into one `List(File)` input."""
    touch = Step(Tool.load(ADAPTERS / 'touch.cwl')(filename='empty.txt'), name='touch')
    echo = Step(Tool.load(ADAPTERS / 'echo.cwl')(message='Hello'), name='echo')
    concat = Step(
        Tool.load(Path(__file__).with_name('concat.cwl'))(files=[touch.outputs.file, echo.outputs.stdout]),
        name='concat',
    )
    return Workflow('record', steps=[touch, echo, concat], outputs=types.Outputs(joined=concat.outputs.joined))


if __name__ == '__main__':
    workflow().run()
