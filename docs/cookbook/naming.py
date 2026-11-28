"""Naming conventions: the report should read the summary, not the details."""
from pathlib import Path

from sophios.api.python.workflow import Step, Workflow


#: The example CWL tools in this repository.
ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Write a text, summarize it, and report on it, every connection left to inference."""
    echo = Step(clt_path=ADAPTERS / 'echo.cwl')
    echo.inputs.message = 'The quick brown fox jumps over the lazy dog'
    summarize = Step(clt_path=Path(__file__).with_name('summarize.cwl'))
    report = Step(clt_path=Path(__file__).with_name('report.cwl'))
    return Workflow([echo, summarize, report], 'naming')


if __name__ == '__main__':
    workflow().run()
