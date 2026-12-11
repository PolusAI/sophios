"""Summarize a text and pass `output_summary` to `abstract`."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'
HERE = Path(__file__).resolve().parent


def workflow() -> Workflow:
    """Write a text, summarize it, and write an abstract from the summary."""
    echo = Step('echo', Tool.load(ADAPTERS / 'echo.cwl')).bind(message='The quick brown fox jumps over the lazy dog')
    summarize = Step('summarize', Tool.load(HERE / 'summarize.cwl')).bind(text=echo.outputs.stdout)
    abstract = Step('abstract', Tool.load(HERE / 'abstract.cwl')).bind(input_abstract=summarize.outputs.output_summary)
    return Workflow(
        'naming_renamed',
        steps=[echo, summarize, abstract],
        outputs=types.Outputs(abstract=abstract.outputs.abstract),
    )


if __name__ == '__main__':
    workflow().run()
