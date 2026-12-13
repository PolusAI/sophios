from pathlib import Path

from sophios.api.python import Outputs, Step, Tool, Workflow
from sophios.api.python.types import List, String

REPO_ROOT = Path(__file__).resolve().parents[2]
ADAPTERS = REPO_ROOT / "cwl_adapters"


def workflow() -> Workflow:
    """Map one step over the Cartesian product of two array-valued inputs."""
    array_ind = Step("array_ind", Tool.load(ADAPTERS / "array_indices.cwl"))
    array_ind = array_ind.bind(input_array=["hello world", "not", "what world?"], input_indices=[0, 2])
    selected = Step.unbox("selected", array_ind.outputs.output_array, List(String))
    pairs = Step.product("pairs", selected.output, selected.output)
    echo_3 = Tool.load(ADAPTERS / "echo_3.cwl")
    echo_map = Step("echo_map", echo_3).each(pair=pairs.output)
    echo_map = echo_map.bind(message1=lambda words: words._0, message2=lambda words: words._1, message3="scalar")
    outputs = Outputs(printed=echo_map.outputs.stdout)
    return Workflow("scatter_pyapi_py", steps=[array_ind, selected, pairs, echo_map], outputs=outputs)


if __name__ == "__main__":
    workflow().run()
