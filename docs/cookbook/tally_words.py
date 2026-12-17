"""A standalone Tool (not a Workflow): count the words of a file."""
from sophios.api.python import Inputs, Outputs, Tool, stdout
from sophios.api.python.types import File


def tool() -> Tool:
    """`wc -w` on a file, in a container, with stdout captured as counts.txt."""
    inputs = Inputs(text=File)
    outputs = Outputs(counts=stdout('counts.txt'))
    return Tool(
        'tally_words',
        inputs=inputs,
        outputs=outputs,
        container='debian:bookworm-slim',
        command=['wc', '-w', inputs.text],
    )
