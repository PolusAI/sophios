"""Count the words of a file when one is given, and run nothing when it is not."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

HERE = Path(__file__).resolve().parent


def workflow() -> Workflow:
    """A match on an optional file: `Some` runs word_count.cwl on the file, `Null` runs nothing."""
    inp = types.Inputs(text=types.Opt(types.File))
    count = Step.match('count', inp.text, {types.Some: Tool.load(HERE / 'word_count.cwl'), types.Null: None})
    return Workflow('optional_file', steps=[count.bind(text=inp.text)])


if __name__ == '__main__':
    workflow().run(inputs={'text': str(HERE / 'hello.txt')})
