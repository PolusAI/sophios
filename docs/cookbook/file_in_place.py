"""Count the words of a file beside the workflow, named by its path."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow

HERE = Path(__file__).resolve().parent


def workflow() -> Workflow:
    """Pass a file path directly so the workflow needs no input for it."""
    count = (
        Step('count', Tool.load(HERE / 'word_count.cwl'))
        .bind(text=HERE / 'hello.txt')
    )
    return Workflow('file_in_place', steps=[count])


if __name__ == '__main__':
    workflow().run()
