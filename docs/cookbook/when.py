"""A conditional step, deciding on a value its tool does not take."""
from pathlib import Path

from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow
from sophios.api.python.types import Bool

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Echo only when the workflow input ``loud`` is true."""
    inp = Inputs(loud=Bool)
    echo = Step('echo', Tool.load(ADAPTERS / 'echo.cwl')).bind(message='Hello').when(inp.loud)
    return Workflow('when_wf', inputs=inp, steps=[echo], outputs=Outputs(printed=echo.outputs.stdout))


if __name__ == '__main__':
    workflow().run()
