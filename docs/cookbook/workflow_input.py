"""A workflow input: the value is given when the workflow runs."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Touch a file whose name is the workflow input ``filename``."""
    inp = types.Inputs(filename=types.String())
    touch = Step(Tool.load(ADAPTERS / 'touch.cwl')(filename=inp.filename), name='touch')
    return Workflow('workflow_input', inputs=inp, steps=[touch], outputs=types.Outputs(created=touch.outputs.file))


if __name__ == '__main__':
    workflow().run()
