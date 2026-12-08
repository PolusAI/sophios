"""One tool used twice: two appends, each a step under its own name."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Write two lines into greeting.txt with append.cwl, as the steps hello and goodbye."""
    append_tool = Tool.load(ADAPTERS / 'append.cwl')
    touch = Step(Tool.load(ADAPTERS / 'touch.cwl')(filename='greeting.txt'), name='touch')
    hello = Step(append_tool(file=touch.outputs.file, str='Hello, Sophios'), name='hello')
    goodbye = Step(append_tool(file=hello.outputs.file, str='Goodbye for now'), name='goodbye')
    cat = Step(Tool.load(ADAPTERS / 'cat.cwl')(file=goodbye.outputs.file), name='cat')
    return Workflow('two_lines', steps=[touch, hello, goodbye, cat], outputs=types.Outputs(message=cat.outputs.output))


if __name__ == '__main__':
    workflow().run()
