"""A nested workflow, and a later step that reads its output."""
from sophios.api.python import Outputs, Step, Tool, Workflow


def make_greeting() -> Workflow:
    """Make a file that holds a greeting."""
    touch = Step('touch', Tool.load('std/touch')).bind(filename='greeting.txt')
    append = (
        Step('append', Tool.load('std/append'))
        .bind(file=touch.file, str='Hello')
    )
    return Workflow(
        'make_greeting',
        steps=[touch, append],
        outputs=Outputs(greeting=append.file),
    )


def workflow() -> Workflow:
    """Print the greeting the nested workflow made."""
    made = Step('make_greeting', make_greeting())
    cat = Step('cat', Tool.load('std/cat')).bind(file=made.greeting)
    return Workflow(
        'nested',
        steps=[made, cat],
        outputs=Outputs(message=cat.stdout),
    )


if __name__ == '__main__':
    workflow().run()
