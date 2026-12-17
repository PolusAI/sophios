"""Renamed steps: one tool used twice, each step under its own name."""
from sophios.api.python import Outputs, Step, Tool, Workflow


def workflow() -> Workflow:
    """Run `echo.wic` twice as the steps `hello` and `goodbye`."""
    echo = Tool.load('std/echo')
    hello = Step('hello', echo).bind(message='Hello')
    goodbye = Step('goodbye', echo).bind(message='Goodbye')
    return Workflow(
        'renamed_step',
        steps=[hello, goodbye],
        outputs=Outputs(
            hello=hello.outputs.stdout,
            goodbye=goodbye.outputs.stdout,
        ),
    )


if __name__ == '__main__':
    workflow().run()
