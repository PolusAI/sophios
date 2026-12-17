"""Lockstep scatter: run the greeting pipeline once per person."""
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow
from sophios.api.python.types import List, String


def workflow() -> Workflow:
    """Make, write, and read one greeting file per name in lockstep."""
    touch_tool = Tool.load('std/touch')
    append_tool = Tool.load('std/append')
    cat_tool = Tool.load('std/cat')

    inputs = Inputs(
        filenames=List(String, default=['alice.txt', 'bob.txt', 'carol.txt']),
        lines=List(
            String,
            default=['Hello, Alice', 'Hello, Bob', 'Hello, Carol'],
        ),
    )
    touch = Step('touch', touch_tool).each(filename=inputs.filenames)
    append = (
        Step('append', append_tool)
        .each(file=touch.outputs.file, str=inputs.lines)
    )
    cat = Step('cat', cat_tool).each(file=append.outputs.file)
    outputs = Outputs(messages=cat.outputs.stdout)
    return Workflow(
        'greet_many',
        inputs=inputs,
        steps=[touch, append, cat],
        outputs=outputs,
    )


if __name__ == '__main__':
    workflow().run()
