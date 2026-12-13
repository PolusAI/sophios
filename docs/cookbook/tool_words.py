"""A tool built in Python: a word before an optional value, a word before each item of a list, and every kind of
output source."""
from sophios.api.python import Inputs, Outputs, Tool, glob, path, stderr, stdout, text
from sophios.api.python.types import File, List, Opt, String


def tool() -> Tool:
    """`report --label L --tag A --tag B file1 file2`, with its outputs taken from five places."""
    inputs = Inputs(label=Opt(String), tags=List(String), files=List(File))
    outputs = Outputs(
        log=stdout,
        errors=stderr,
        tables=glob('*.tsv', List(File)),
        summary=path('out/summary.txt'),
        first_line=text(stdout),
    )
    return Tool(
        'tool_words',
        inputs=inputs,
        outputs=outputs,
        command=[
            'report',
            inputs.label.opt('--label'),
            inputs.tags.repeat('--tag'),
            inputs.files.repeat(lambda f: f.basename),
        ],
    )
