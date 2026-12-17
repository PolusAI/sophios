"""The greeting file, returned under a name of its own: a workflow output."""
from sophios.api.python import Outputs, Step, Tool, Workflow


def workflow() -> Workflow:
    """The greeting workflow, with append's file named ``greeting``."""
    touch = Step('touch', Tool.load('std/touch')).bind(filename='greeting.txt')
    append = (
        Step('append', Tool.load('std/append'))
        .bind(file=touch.outputs.file, str='Hello, Sophios')
    )
    cat = Step('cat', Tool.load('std/cat')).bind(file=append.outputs.file)
    return Workflow(
        'greeting_output',
        steps=[touch, append, cat],
        outputs=Outputs(greeting=append.outputs.file),
    )


if __name__ == '__main__':
    workflow().run()
