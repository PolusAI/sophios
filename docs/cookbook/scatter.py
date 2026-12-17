"""Map and Cartesian product: run a step once per combination."""
from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow, stdout
from sophios.api.python.types import List, String


def workflow() -> Workflow:
    """Echo every pairing of two lists of words."""
    echo_in = Inputs(message1=String, message2=String, message3=String)
    echo_out = Outputs(stdout=stdout('stdout'))
    echo_3 = Tool(
        'echo_3',
        inputs=echo_in,
        outputs=echo_out,
        command=['echo', echo_in.message1, echo_in.message2, echo_in.message3],
    )
    inputs = Inputs(
        greetings=List(String, default=['Hello', 'Goodbye']),
        targets=List(String, default=['sun', 'moon']),
    )
    pairs = Step.product('pairs', inputs.greetings, inputs.targets)
    mapped = (
        Step('echo_3', echo_3)
        .each(pair=pairs.outputs)
        .bind(
            message1=lambda p: p._0,
            message2=lambda p: p._1,
            message3='and stars',
        )
    )
    outputs = Outputs(lines=mapped.outputs.stdout)
    return Workflow(
        'scatter',
        inputs=inputs,
        steps=[pairs, mapped],
        outputs=outputs,
    )


if __name__ == '__main__':
    workflow().run()
