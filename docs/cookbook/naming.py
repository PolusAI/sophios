"""Summarize a text and pass `output_summary` to `report`."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'
HERE = Path(__file__).resolve().parent


def workflow() -> Workflow:
    """Write a text, summarize it, and report on the summary."""
    echo = Step(
        Tool.load(ADAPTERS / 'echo.cwl')(message='The quick brown fox jumps over the lazy dog'),
        name='echo',
    )
    summarize = Step(Tool.load(HERE / 'summarize.cwl')(text=echo.outputs.stdout), name='summarize')
    report = Step(Tool.load(HERE / 'report.cwl')(input_summary=summarize.outputs.output_summary), name='report')
    return Workflow('naming', steps=[echo, summarize, report], outputs=types.Outputs(report=report.outputs.report))


if __name__ == '__main__':
    workflow().run()
