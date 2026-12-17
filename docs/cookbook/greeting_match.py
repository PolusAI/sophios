"""A match: count words or lines based on the ``count`` input."""
from pathlib import Path

from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow
from sophios.api.python.types import Enum, symbol

HERE = Path(__file__).resolve().parent


class Count(Enum):
    """What to count."""

    Words = symbol()
    Lines = symbol()


def workflow() -> Workflow:
    """Write the greeting, then run word_count.cwl or line_count.cwl on it."""
    inp = Inputs(count=Count(default=Count.Words))
    touch = Step('touch', Tool.load('std/touch')).bind(filename='greeting.txt')
    append = (
        Step('append', Tool.load('std/append'))
        .bind(file=touch.outputs.file, str='Hello, Sophios')
    )
    tools = {
        Count.Words: Tool.load(HERE / 'word_count.cwl'),
        Count.Lines: Tool.load(HERE / 'line_count.cwl'),
    }
    measure = (
        Step.match('measure', inp.count, tools)
        .bind(text=append.outputs.file)
    )
    return Workflow(
        'greeting_match',
        inputs=inp,
        steps=[touch, append, measure],
        outputs=Outputs(counts=measure.outputs.counts),
    )


if __name__ == '__main__':
    workflow().run(inputs=Inputs.of(count='Lines'))
