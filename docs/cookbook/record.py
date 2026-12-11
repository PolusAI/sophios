"""Two file outputs combined into one `List(File)` input."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Concatenate the outputs of two steps into one `List(File)` input."""
    touch = Step('touch', Tool.load(ADAPTERS / 'touch.cwl')).bind(filename='empty.txt')
    echo = Step('echo', Tool.load(ADAPTERS / 'echo.cwl')).bind(message='Hello')
    concat = Step('concat', Tool.load(Path(__file__).with_name('concat.cwl')))
    concat = concat.bind(files=[touch.outputs.file, echo.outputs.stdout])
    return Workflow('record', steps=[touch, echo, concat], outputs=types.Outputs(joined=concat.outputs.joined))


if __name__ == '__main__':
    workflow().run()
