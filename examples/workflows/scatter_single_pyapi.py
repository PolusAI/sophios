from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow
from sophios.api.python.types import List, String


def workflow() -> Workflow:
    """Map one echo step over a list of strings."""
    inp = Inputs(words=List(String, default=["hello world", "not"]))
    echo_map = Step("echo_map", Tool.load("std/echo")).each(message=inp.words)
    outputs = Outputs(printed=echo_map.outputs.stdout)
    return Workflow("scatter_single_pyapi_py", inputs=inp, steps=[echo_map], outputs=outputs)


if __name__ == "__main__":
    workflow().run()
