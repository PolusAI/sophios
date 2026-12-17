"""Count words when a file is given; run nothing when omitted."""
from pathlib import Path

from sophios.api.python import Inputs, Step, Tool, Workflow
from sophios.api.python.types import File, Null, Opt, Some

HERE = Path(__file__).resolve().parent


def workflow() -> Workflow:
    """Match an optional file: `Some` runs word_count, `Null` skips it."""
    inputs = Inputs(text=Opt(File))
    cases = {
        Some: Tool.load(HERE / 'word_count.cwl'),
        Null: Null,
    }
    count = Step.match('count', inputs.text, cases).bind(text=inputs.text)
    return Workflow('optional_file', steps=[count])


if __name__ == '__main__':
    workflow().run(inputs=Inputs.of(text=str(HERE / 'hello.txt')))
