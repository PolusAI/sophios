"""Map and zip: the greeting pipeline, run once for each of three people."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Make, write, and read one greeting file per name, walking the lists side by side."""
    touch_tool = Tool.load(ADAPTERS / 'touch.cwl')
    append_tool = Tool.load(ADAPTERS / 'append.cwl')
    cat_tool = Tool.load(ADAPTERS / 'cat.cwl')

    inp = types.Inputs(
        filenames=types.List(types.String(), default=['alice.txt', 'bob.txt', 'carol.txt']),
        lines=types.List(types.String(), default=['Hello, Alice', 'Hello, Bob', 'Hello, Carol']),
    )
    touch = Step.map(
        inp.filenames,
        lambda fname: Step(touch_tool(filename=fname), name='touch_one'),
        name='touch',
    )
    paired = types.zip(touch.outputs.file, inp.lines, name='paired')
    append = Step.map(
        paired.output,
        lambda row: Step(append_tool(file=row._0, str=row._1), name='append_one'),
        name='append',
    )
    cat = Step.map(
        append.outputs.file,
        lambda gfile: Step(cat_tool(file=gfile), name='cat_one'),
        name='cat',
    )
    return Workflow(
        'greet_many',
        inputs=inp,
        steps=[touch, paired, append, cat],
        outputs=types.Outputs(messages=cat.outputs.output),
    )


if __name__ == '__main__':
    workflow().run()
