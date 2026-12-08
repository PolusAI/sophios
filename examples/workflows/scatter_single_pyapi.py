from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

REPO_ROOT = Path(__file__).resolve().parents[2]
ADAPTERS = REPO_ROOT / "cwl_adapters"


def workflow() -> Workflow:
    """Map one echo step over the selected array values."""
    array_ind = Step(
        Tool.load(ADAPTERS / "array_indices.cwl")(
            input_array=["hello world", "not", "what world?"],
            input_indices=[0, 1],
        ),
        name="array_ind",
    )
    selected = types.unbox(array_ind.outputs.output_array, types.List(types.String()), name="selected")
    echo_tool = Tool.load(ADAPTERS / "echo.cwl")
    echo_map = Step.map(
        selected.output,
        lambda msg: Step(echo_tool(message=msg), name="echo"),
        name="echo_map",
    )
    return Workflow(
        "scatter_single_pyapi_py",
        steps=[array_ind, selected, echo_map],
        outputs=types.Outputs(printed=echo_map.outputs.stdout),
    )


if __name__ == "__main__":
    workflow().run()
