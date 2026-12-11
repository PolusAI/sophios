"""A tool built in Python: a word before an optional value, a word before each item of a list, and every kind of
output source."""
from sophios.api.python import Tool, types


def tool() -> Tool:
    """`report --label L --tag A --tag B file1 file2`, with its outputs taken from five places."""
    inp = types.Inputs(label=types.Opt(types.String), tags=types.List(types.String), files=types.List(types.File))
    return Tool(
        'tool_words',
        inputs=inp,
        outputs=types.Outputs(
            log=types.Output(types.File, types.stdout),
            errors=types.Output(types.File, types.stderr),
            tables=types.Output(types.List(types.File), types.glob('*.tsv')),
            summary=types.Output(types.File, types.path('out/summary.txt')),
            first_line=types.Output(types.String, types.text(types.stdout)),
        ),
        command=['report', inp.label.opt('--label'), inp.tags.repeat('--tag'), inp.files.repeat(lambda f: f.basename)],
    )
