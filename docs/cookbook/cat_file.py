"""A `File` input: paths enter the workflow at run time via `inputs=`."""
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow
from sophios.api.python.types import File


def workflow() -> Workflow:
    """Print the workflow input `data`."""
    inp = Inputs(data=File)
    cat = Step('cat', Tool.load('std/cat')).bind(file=inp.data)
    return Workflow(
        'cat_file',
        inputs=inp,
        steps=[cat],
        outputs=Outputs(contents=cat.outputs.stdout),
    )


if __name__ == '__main__':
    workflow().run(inputs=Inputs.of(data='data.txt'))
