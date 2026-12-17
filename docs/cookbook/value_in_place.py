"""A value written in place: the file name is written into the workflow."""
from sophios.api.python import Outputs, Step, Tool, Workflow


def workflow() -> Workflow:
    """Touch a file whose name is given in the workflow."""
    touch = Step('touch', Tool.load('std/touch')).bind(filename='empty.txt')
    return Workflow(
        'value_in_place',
        steps=[touch],
        outputs=Outputs(created=touch.outputs.file),
    )


if __name__ == '__main__':
    workflow().run()
