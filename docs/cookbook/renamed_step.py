"""Renamed steps: one tool used twice, each step under its own name."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Run `echo.cwl` twice as the steps `hello` and `goodbye`."""
    echo = Tool.load(ADAPTERS / 'echo.cwl')
    hello = Step('hello', echo).bind(message='Hello')
    goodbye = Step('goodbye', echo).bind(message='Goodbye')
    return Workflow(
        'renamed_step',
        steps=[hello, goodbye],
        outputs=types.Outputs(hello=hello.outputs.stdout, goodbye=goodbye.outputs.stdout),
    )


if __name__ == '__main__':
    workflow().run()
