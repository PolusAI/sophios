from pathlib import Path

from sophios.api.python import Step, Tool, Workflow, types

REPO_ROOT = Path(__file__).resolve().parents[2]
ADAPTERS = REPO_ROOT / "cwl_adapters"


def workflow() -> Workflow:
    """Build the smallest useful Sophios workflow."""
    echo = Step("echo", Tool.load(ADAPTERS / "echo.cwl")).bind(message="hello world")
    return Workflow("helloworld_pyapi_py", steps=[echo], outputs=types.Outputs(stdout=echo.outputs.stdout))


if __name__ == "__main__":
    workflow().run()
