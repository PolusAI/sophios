"""A named workflow output."""
from sophios.api.python import Outputs, Step, Tool, Workflow


def workflow() -> Workflow:
    """Echo a greeting and name the result ``greeting``."""
    echo = Step('echo', Tool.load('std/echo')).bind(message='Hello')
    return Workflow(
        'named_output',
        steps=[echo],
        outputs=Outputs(greeting=echo.outputs.stdout),
    )


if __name__ == '__main__':
    workflow().run()
