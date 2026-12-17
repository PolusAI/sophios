"""A condition: cat runs only when the workflow input ``show`` is true."""
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow
from sophios.api.python.types import Bool


def workflow() -> Workflow:
    """The greeting workflow, whose last step runs only when asked."""
    inp = Inputs(show=Bool)
    touch = Step('touch', Tool.load('std/touch')).bind(filename='greeting.txt')
    append = (
        Step('append', Tool.load('std/append'))
        .bind(file=touch.outputs.file, str='Hello, Sophios')
    )
    cat = (
        Step('cat', Tool.load('std/cat'))
        .bind(file=append.outputs.file)
        .when(inp.show)
    )
    return Workflow(
        'greeting_if',
        inputs=inp,
        steps=[touch, append, cat],
        outputs=Outputs(message=cat.outputs.stdout),
    )


if __name__ == '__main__':
    workflow().run(inputs=Inputs.load('job.yml'))
