"""A nested workflow, and a later step that reads its output."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def make_greeting() -> Workflow:
    """Make a file that holds a greeting."""
    touch = Step(Tool.load(ADAPTERS / 'touch.cwl')(filename='greeting.txt'), name='touch')
    append = Step(Tool.load(ADAPTERS / 'append.cwl')(file=touch.outputs.file, str='Hello'), name='append')
    return Workflow('make_greeting', steps=[touch, append], outputs=types.Outputs(greeting=append.outputs.file))


def workflow() -> Workflow:
    """Print the greeting the nested workflow made."""
    made = Step(make_greeting()(), name='make_greeting')
    cat = Step(Tool.load(ADAPTERS / 'cat.cwl')(file=made.outputs.greeting), name='cat')
    return Workflow('nested', steps=[made, cat], outputs=types.Outputs(message=cat.outputs.output))


if __name__ == '__main__':
    workflow().run()
