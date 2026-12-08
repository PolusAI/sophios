"""Summarize a text and pass `output_summary` to `abstract`."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'
HERE = Path(__file__).resolve().parent


def workflow() -> Workflow:
    """Write a text, summarize it, and write an abstract from the summary."""
    echo = Step(
        Tool.load(ADAPTERS / 'echo.cwl')(message='The quick brown fox jumps over the lazy dog'),
        name='echo',
    )
    summarize = Step(Tool.load(HERE / 'summarize.cwl')(text=echo.outputs.stdout), name='summarize')
    abstract = Step(Tool.load(HERE / 'abstract.cwl')(input_abstract=summarize.outputs.output_summary), name='abstract')
    return Workflow(
        'naming_renamed',
        steps=[echo, summarize, abstract],
        outputs=types.Outputs(abstract=abstract.outputs.abstract),
    )


if __name__ == '__main__':
    workflow().run()
