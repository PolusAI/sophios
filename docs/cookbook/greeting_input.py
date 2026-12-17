"""The greeting, given when the workflow runs: a workflow input."""
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow
from sophios.api.python.types import String


def workflow() -> Workflow:
    """Write input ``message`` into greeting.txt and read it back."""
    inp = Inputs(message=String)
    touch = Step('touch', Tool.load('std/touch')).bind(filename='greeting.txt')
    append = (
        Step('append', Tool.load('std/append'))
        .bind(file=touch.outputs.file, str=inp.message)
    )
    cat = Step('cat', Tool.load('std/cat')).bind(file=append.outputs.file)
    return Workflow(
        'greeting_input',
        inputs=inp,
        steps=[touch, append, cat],
        outputs=Outputs(printed=cat.outputs.stdout),
    )


if __name__ == '__main__':
    workflow().run(inputs=Inputs.load('job.yml'))
