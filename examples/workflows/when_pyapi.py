from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

REPO_ROOT = Path(__file__).resolve().parents[2]
ADAPTERS = REPO_ROOT / "cwl_adapters"


def workflow() -> Workflow:
    """Build a workflow with a predicate-guarded step."""
    to_string = Step(Tool.load(ADAPTERS / "toString.cwl")(input=27), name="to_string")
    echo = Step(
        Tool.load(ADAPTERS / "echo.cwl")(message=to_string.outputs.output),
        name="echo",
        when=to_string.outputs.output != "27",
    )
    return Workflow(
        "when_pyapi_py",
        steps=[to_string, echo],
        outputs=types.Outputs(printed=echo.outputs.stdout),
    )


if __name__ == "__main__":
    workflow().run()
