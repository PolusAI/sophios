"""A tool, not a workflow: count the words of a file. The .wic beside it says the same."""
from sophios.api.python import Tool, types


def tool() -> Tool:
    """`wc -w` on a file, in a container, with stdout captured as counts.txt."""
    inputs = types.Inputs(text=types.File())
    return Tool(
        'tally_words',
        inputs=inputs,
        outputs=types.Outputs(counts=types.Output(types.File(), stdout=True)),
        container='debian:bookworm-slim',
        command=['wc', '-w', inputs.text],
        stdout='counts.txt',
    )
