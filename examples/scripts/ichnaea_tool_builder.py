"""Build a 0.2.0 Tool for SAM2.1 OME-Zarr autosegmentation."""
from pathlib import Path

from sophios.api.python import Inputs, Needs, Outputs, Stage, Tool, glob
from sophios.api.python.types import Dir

OUTPUT_PATH = Path(__file__).with_name("ichnaea_segmentation.wic")
EMIT_CWL_DIR: Path | None = None


def build_tool() -> Tool:
    """Create the SAM2.1 autosegmentation Tool."""
    inputs = Inputs(input=Dir, output=Dir, model=Dir)
    outputs = Outputs(output=glob(inputs.output.basename, Dir))
    return Tool(
        "ichnaea_segmentation",
        inputs=inputs,
        outputs=outputs,
        container="vjaganat90/ichnaea-segmentation-plugin:devn",
        command=["--inpDir", inputs.input, "--outDir", inputs.output],
        stage=[
            Stage(inputs.output, "{output.basename}", writable=True),
            Stage(inputs.model, "models"),
        ],
        needs=Needs(
            cores=4,
            memory="64000 MiB",
            gpus=1,
            gpu_runtime="12.6",
            gpu_capability="3.0",
        ),
    )


def main() -> int:
    """Write the Tool to disk as `.wic` and optionally emit standalone CWL."""
    tool = build_tool()
    tool.write(OUTPUT_PATH)
    print(f"Wrote {OUTPUT_PATH}")
    if EMIT_CWL_DIR is not None:
        tool.emit("cwl").write(EMIT_CWL_DIR)
        print(f"Emitted CWL under {EMIT_CWL_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
