from pathlib import Path

from sophios.api.python import Outputs, Step, Tool, Workflow

REPO_ROOT = Path(__file__).resolve().parents[2]
ADAPTERS = REPO_ROOT / "cwl_adapters"


def workflow() -> Workflow:
    """Build the smallest useful Sophios workflow."""
    echo = Step("echo", Tool.load(ADAPTERS / "echo.cwl")).bind(message="hello world")
    return Workflow("helloworld_pyapi_py", steps=[echo], outputs=Outputs(stdout=echo.outputs.stdout))


if __name__ == "__main__":
    workflow().run()
