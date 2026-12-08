"""An inline literal: the value is written into the workflow."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Touch a file whose name is given in the workflow."""
    touch = Step(Tool.load(ADAPTERS / 'touch.cwl')(filename='empty.txt'), name='touch')
    return Workflow('inline_literal', steps=[touch], outputs=types.Outputs(created=touch.outputs.file))


if __name__ == '__main__':
    workflow().run()
