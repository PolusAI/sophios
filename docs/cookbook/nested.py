"""A nested workflow, and a later step that reads its output."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def make_greeting() -> Workflow:
    """Make a file that holds a greeting."""
    touch = Step('touch', Tool.load(ADAPTERS / 'touch.cwl')).bind(filename='greeting.txt')
    append = Step('append', Tool.load(ADAPTERS / 'append.cwl')).bind(file=touch.outputs.file, str='Hello')
    return Workflow('make_greeting', steps=[touch, append], outputs=types.Outputs(greeting=append.outputs.file))


def workflow() -> Workflow:
    """Print the greeting the nested workflow made."""
    made = Step('make_greeting', make_greeting())
    cat = Step('cat', Tool.load(ADAPTERS / 'cat.cwl')).bind(file=made.outputs.greeting)
    return Workflow('nested', steps=[made, cat], outputs=types.Outputs(message=cat.outputs.output))


if __name__ == '__main__':
    workflow().run()
