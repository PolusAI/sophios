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
        filenames=types.List(types.String, default=['alice.txt', 'bob.txt', 'carol.txt']),
        lines=types.List(types.String, default=['Hello, Alice', 'Hello, Bob', 'Hello, Carol']),
    )
    touch = Step('touch', touch_tool).each(filename=inp.filenames)
    paired = types.zip('paired', touch.outputs.file, inp.lines)
    append = Step('append', append_tool).each(row=paired.output).bind(file=lambda row: row._0, str=lambda row: row._1)
    cat = Step('cat', cat_tool).each(file=append.outputs.file)
    return Workflow(
        'greet_many',
        inputs=inp,
        steps=[touch, paired, append, cat],
        outputs=types.Outputs(messages=cat.outputs.output),
    )


if __name__ == '__main__':
    workflow().run()
