"""A conditional step, deciding on a value its tool does not take."""
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow
from sophios.api.python.types import Bool


def workflow() -> Workflow:
    """Echo only when the workflow input ``loud`` is true."""
    inp = Inputs(loud=Bool)
    echo = (
        Step('echo', Tool.load('std/echo'))
        .bind(message='Hello')
        .when(inp.loud)
    )
    return Workflow(
        'when_wf',
        inputs=inp,
        steps=[echo],
        outputs=Outputs(printed=echo.outputs.stdout),
    )


if __name__ == '__main__':
    workflow().run()
