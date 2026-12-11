"""The greeting, given when the workflow runs: a workflow input."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Write the workflow input ``message`` into greeting.txt, and read it back."""
    inp = types.Inputs(message=types.String)
    touch = Step('touch', Tool.load(ADAPTERS / 'touch.cwl')).bind(filename='greeting.txt')
    append = Step('append', Tool.load(ADAPTERS / 'append.cwl')).bind(file=touch.outputs.file, str=inp.message)
    cat = Step('cat', Tool.load(ADAPTERS / 'cat.cwl')).bind(file=append.outputs.file)
    return Workflow(
        'greeting_input',
        inputs=inp,
        steps=[touch, append, cat],
        outputs=types.Outputs(printed=cat.outputs.output),
    )


if __name__ == '__main__':
    workflow().run(inputs_file='job.yml')
