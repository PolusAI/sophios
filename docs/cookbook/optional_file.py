"""Count the words of a file when one is given, and run nothing when it is not."""
from pathlib import Path

from sophios.api.python import Inputs, Step, Tool, Workflow
from sophios.api.python.types import File, Null, Opt, Some

HERE = Path(__file__).resolve().parent


def workflow() -> Workflow:
    """A match on an optional file: `Some` runs word_count.cwl on the file, `Null` runs nothing."""
    inputs = Inputs(text=Opt(File))
    count = Step.match('count', inputs.text, {Some: Tool.load(HERE / 'word_count.cwl'), Null: Null})
    return Workflow('optional_file', steps=[count.bind(text=inputs.text)])


if __name__ == '__main__':
    workflow().run(inputs=Inputs.of(text=str(HERE / 'hello.txt')))
