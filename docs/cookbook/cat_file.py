"""A File literal: the workflow names a file that exists before it runs."""
from pathlib import Path

from sophios.api.python.workflow import Step, Workflow


#: The example CWL tools in this repository.
ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Print data.txt, read from the working directory."""
    cat = Step(clt_path=ADAPTERS / 'cat.cwl')
    cat.inputs.file = {'class': 'File', 'location': 'data.txt'}
    return Workflow([cat], 'cat_file')


if __name__ == '__main__':
    workflow().run()
