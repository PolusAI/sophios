"""An explicit edge: one step's output feeds a later step's input."""
from sophios.api.python import Outputs, Step, Tool, Workflow


def workflow() -> Workflow:
    """Touch a file, then append a line to that file."""
    touch = Step('touch', Tool.load('std/touch')).bind(filename='hello.txt')
    append = (
        Step('append', Tool.load('std/append'))
        .bind(file=touch.outputs.file, str='Hello')
    )
    return Workflow(
        'explicit_edge',
        steps=[touch, append],
        outputs=Outputs(written=append.outputs.file),
    )


if __name__ == '__main__':
    workflow().run()
