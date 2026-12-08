"""A conditional step, deciding on a value its tool does not take."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Echo only when the workflow input ``loud`` is true."""
    inp = types.Inputs(loud=types.Bool())
    echo = Step(Tool.load(ADAPTERS / 'echo.cwl')(message='Hello'), name='echo', when=inp.loud)
    return Workflow('when_wf', inputs=inp, steps=[echo], outputs=types.Outputs(printed=echo.outputs.stdout))


if __name__ == '__main__':
    workflow().run()
