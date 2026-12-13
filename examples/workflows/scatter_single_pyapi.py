from pathlib import Path

from sophios.api.python import Outputs, Step, Tool, Workflow
from sophios.api.python.types import List, String

REPO_ROOT = Path(__file__).resolve().parents[2]
ADAPTERS = REPO_ROOT / "cwl_adapters"


def workflow() -> Workflow:
    """Map one echo step over the selected array values."""
    array_ind = Step("array_ind", Tool.load(ADAPTERS / "array_indices.cwl"))
    array_ind = array_ind.bind(input_array=["hello world", "not", "what world?"], input_indices=[0, 1])
    selected = Step.unbox("selected", array_ind.outputs.output_array, List(String))
    echo_map = Step("echo_map", Tool.load(ADAPTERS / "echo.cwl")).each(message=selected.output)
    outputs = Outputs(printed=echo_map.outputs.stdout)
    return Workflow("scatter_single_pyapi_py", steps=[array_ind, selected, echo_map], outputs=outputs)


if __name__ == "__main__":
    workflow().run()
