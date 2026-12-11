"""A condition: cat reads the greeting back only when the workflow input ``show`` is true."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """The greeting workflow, whose last step runs only when asked."""
    inp = types.Inputs(show=types.Bool)
    touch = Step('touch', Tool.load(ADAPTERS / 'touch.cwl')).bind(filename='greeting.txt')
    append = Step('append', Tool.load(ADAPTERS / 'append.cwl')).bind(file=touch.outputs.file, str='Hello, Sophios')
    cat = Step('cat', Tool.load(ADAPTERS / 'cat.cwl')).bind(file=append.outputs.file).when(inp.show)
    return Workflow(
        'greeting_if',
        inputs=inp,
        steps=[touch, append, cat],
        outputs=types.Outputs(message=cat.outputs.output),
    )


if __name__ == '__main__':
    workflow().run(inputs_file='job.yml')
