"""A `File` input: paths enter the workflow at run time via `inputs=`."""
from pathlib import Path

from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow
from sophios.api.python.types import File

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Print the workflow input `data`."""
    inp = Inputs(data=File)
    cat = Step('cat', Tool.load(ADAPTERS / 'cat.cwl')).bind(file=inp.data)
    return Workflow('cat_file', inputs=inp, steps=[cat], outputs=Outputs(contents=cat.outputs.output))


if __name__ == '__main__':
    workflow().run(inputs={'data': 'data.txt'})
