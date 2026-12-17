"""A workflow input: the value is given when the workflow runs."""
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow
from sophios.api.python.types import String


def workflow() -> Workflow:
    """Touch a file whose name is the workflow input ``filename``."""
    inp = Inputs(filename=String)
    touch = Step('touch', Tool.load('std/touch')).bind(filename=inp.filename)
    return Workflow(
        'workflow_input',
        inputs=inp,
        steps=[touch],
        outputs=Outputs(created=touch.outputs.file),
    )


if __name__ == '__main__':
    workflow().run()
