"""Three-step pipeline feeding `echo`'s output to `cat`."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Touch `empty.txt`, echo `Hello`, and print `echo`'s file."""
    touch = Step(Tool.load(ADAPTERS / 'touch.cwl')(filename='empty.txt'), name='touch')
    echo = Step(Tool.load(ADAPTERS / 'echo.cwl')(message='Hello'), name='echo')
    cat = Step(Tool.load(ADAPTERS / 'cat.cwl')(file=echo.outputs.stdout), name='cat')
    return Workflow('inference', steps=[touch, echo, cat], outputs=types.Outputs(printed=cat.outputs.output))


if __name__ == '__main__':
    workflow().run()
