"""A named workflow output."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Echo a greeting and name the result ``greeting``."""
    echo = Step('echo', Tool.load(ADAPTERS / 'echo.cwl')).bind(message='Hello')
    return Workflow('named_output', steps=[echo], outputs=types.Outputs(greeting=echo.outputs.stdout))


if __name__ == '__main__':
    workflow().run()
