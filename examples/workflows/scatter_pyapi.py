from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow, stdout
from sophios.api.python.types import List, String


def workflow() -> Workflow:
    """Map one step over the Cartesian product of two array-valued inputs."""
    echo_in = Inputs(message1=String, message2=String, message3=String)
    echo_out = Outputs(stdout=stdout("stdout"))
    echo_3 = Tool(
        "echo_3",
        inputs=echo_in,
        outputs=echo_out,
        command=["echo", echo_in.message1, echo_in.message2, echo_in.message3],
    )
    inp = Inputs(words=List(String, default=["hello world", "what world?"]))
    pairs = Step.product("pairs", inp.words, inp.words)
    echo_map = Step("echo_map", echo_3).each(pair=pairs.outputs)
    echo_map = echo_map.bind(message1=lambda words: words._0, message2=lambda words: words._1, message3="scalar")
    outputs = Outputs(printed=echo_map.outputs.stdout)
    return Workflow("scatter_pyapi_py", inputs=inp, steps=[pairs, echo_map], outputs=outputs)


if __name__ == "__main__":
    workflow().run()
