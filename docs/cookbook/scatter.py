"""Map and Cartesian product: run a step once per combination of list elements."""
from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

ADAPTERS = Path(__file__).resolve().parents[2] / 'cwl_adapters'


def workflow() -> Workflow:
    """Echo every pairing of two lists of words."""
    echo_3 = Tool.load(ADAPTERS / 'echo_3.cwl')
    inp = types.Inputs(
        greetings=types.List(types.String(), default=['Hello', 'Goodbye']),
        targets=types.List(types.String(), default=['sun', 'moon']),
    )
    pairs = types.product(inp.greetings, inp.targets, name='pairs')
    mapped = Step.map(
        pairs.output,
        lambda pair: Step(
            echo_3(message1=pair._0, message2=pair._1, message3='and stars'),
            name='echo_one',
        ),
        name='echo_3',
    )
    return Workflow(
        'scatter',
        inputs=inp,
        steps=[pairs, mapped],
        outputs=types.Outputs(lines=mapped.outputs.stdout),
    )


if __name__ == '__main__':
    workflow().run()
