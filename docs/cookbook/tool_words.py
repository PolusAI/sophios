"""A tool built in Python: optional flags, repeated flags, and every output."""
from sophios.api.python import (
    Inputs,
    Outputs,
    Tool,
    glob,
    path,
    read,
    stderr,
    stdout,
)
from sophios.api.python.types import File, List, Opt, String


def tool() -> Tool:
    """`report --label L --tag A --tag B files...` with five output kinds."""
    inputs = Inputs(label=Opt(String), tags=List(String), files=List(File))
    outputs = Outputs(
        log=stdout,
        errors=stderr,
        tables=glob('*.tsv', List(File)),
        summary=path('out/summary.txt'),
        first_line=read(stdout),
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
