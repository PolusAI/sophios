"""A `File` input: paths enter the workflow at run time via `inputs=`."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Print the workflow input `data`."""
    inp = types.Inputs(data=types.File())
    cat = Step(Tool.load(ADAPTERS / 'cat.cwl')(file=inp.data), name='cat')
    return Workflow('cat_file', inputs=inp, steps=[cat], outputs=types.Outputs(contents=cat.outputs.output))


if __name__ == '__main__':
    workflow().run(inputs={'data': 'data.txt'})
