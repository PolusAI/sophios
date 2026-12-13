"""Map and Cartesian product: run a step once per combination of list elements."""
from pathlib import Path

from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow
from sophios.api.python.types import List, String

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Echo every pairing of two lists of words."""
    echo_3 = Tool.load(ADAPTERS / 'echo_3.cwl')
    inputs = Inputs(
        greetings=List(String, default=['Hello', 'Goodbye']),
        targets=List(String, default=['sun', 'moon']),
    )
    pairs = Step.product('pairs', inputs.greetings, inputs.targets)
    mapped = Step('echo_3', echo_3).each(pair=pairs.output)
    mapped = mapped.bind(message1=lambda p: p._0, message2=lambda p: p._1, message3='and stars')
    outputs = Outputs(lines=mapped.outputs.stdout)
    return Workflow('scatter', inputs=inputs, steps=[pairs, mapped], outputs=outputs)


if __name__ == '__main__':
    workflow().run()
