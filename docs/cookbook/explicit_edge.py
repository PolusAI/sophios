"""An explicit edge: one step's output feeds a later step's input."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Touch a file, then append a line to that file."""
    touch = Step('touch', Tool.load(ADAPTERS / 'touch.cwl')).bind(filename='hello.txt')
    append = Step('append', Tool.load(ADAPTERS / 'append.cwl')).bind(file=touch.outputs.file, str='Hello')
    return Workflow('explicit_edge', steps=[touch, append], outputs=types.Outputs(written=append.outputs.file))


if __name__ == '__main__':
    workflow().run()
