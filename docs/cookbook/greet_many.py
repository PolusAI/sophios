"""Lockstep scatter: the greeting pipeline, run once for each of three people."""
from pathlib import Path

from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow
from sophios.api.python.types import List, String

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Make, write, and read one greeting file per name, walking the lists side by side."""
    touch_tool = Tool.load(ADAPTERS / 'touch.cwl')
    append_tool = Tool.load(ADAPTERS / 'append.cwl')
    cat_tool = Tool.load(ADAPTERS / 'cat.cwl')

    inputs = Inputs(
        filenames=List(String, default=['alice.txt', 'bob.txt', 'carol.txt']),
        lines=List(String, default=['Hello, Alice', 'Hello, Bob', 'Hello, Carol']),
    )
    touch = Step('touch', touch_tool).each(filename=inputs.filenames)
    append = Step('append', append_tool).each(file=touch.outputs.file, str=inputs.lines)
    cat = Step('cat', cat_tool).each(file=append.outputs.file)
    outputs = Outputs(messages=cat.outputs.output)
    return Workflow('greet_many', inputs=inputs, steps=[touch, append, cat], outputs=outputs)


if __name__ == '__main__':
    workflow().run()
