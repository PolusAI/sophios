"""Three-step pipeline feeding `echo`'s output to `cat`."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Touch `empty.txt`, echo `Hello`, and print `echo`'s file."""
    touch = Step('touch', Tool.load(ADAPTERS / 'touch.cwl')).bind(filename='empty.txt')
    echo = Step('echo', Tool.load(ADAPTERS / 'echo.cwl')).bind(message='Hello')
    cat = Step('cat', Tool.load(ADAPTERS / 'cat.cwl')).bind(file=echo.outputs.stdout)
    return Workflow('inference', steps=[touch, echo, cat], outputs=types.Outputs(printed=cat.outputs.output))


if __name__ == '__main__':
    workflow().run()
