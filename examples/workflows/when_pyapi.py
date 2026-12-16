from sophios.api.python import Inputs, Outputs, Step, Tool, Workflow, stdout, text
from sophios.api.python.types import Int


def workflow() -> Workflow:
    """Build a workflow with a predicate-guarded step."""
    ts_in = Inputs(input=Int)
    ts_out = Outputs(output=text(stdout))
    to_string_tool = Tool(
        "toString",
        inputs=ts_in,
        outputs=ts_out,
        command=["printf", "%s", ts_in.input],
    )
    to_string = Step("to_string", to_string_tool).bind(input=27)
    echo = Step("echo", Tool.load("std/echo")).bind(message=to_string.outputs.output)
    echo = echo.when(to_string.outputs.output != "27")
    return Workflow(
        "when_pyapi_py",
        steps=[to_string, echo],
        outputs=Outputs(printed=echo.outputs.stdout),
    )


if __name__ == "__main__":
    workflow().run()
