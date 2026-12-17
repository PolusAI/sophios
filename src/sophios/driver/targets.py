"""Stage 3 target back-door registry and multi-file artifact writer."""
from pathlib import Path

from sophios.doors.cwl import CwlBackdoor, inline_cwl_artifact
from sophios.doors.nextflow import NextflowBackdoor
from sophios.doors.protocols import Artifact, Backdoor

__all__ = ["get_backdoor", "write_artifact"]


def get_backdoor(target: str) -> Backdoor | None:
    """Return the registered `Backdoor` implementation for `target`, or `None`.

    Args:
        target: Compilation target name (`'cwl'` or `'nextflow'`).

    Returns:
        A `Backdoor` instance, or `None` if `target` is not registered.
    """
    registry: dict[str, Backdoor] = {
        "cwl": CwlBackdoor(),
        "nextflow": NextflowBackdoor(),
    }
    return registry.get(target)


def write_artifact(artifact: Artifact, out: Path, *, inline: bool = False) -> Path:
    """Write all files in `artifact` under `out`, preserving executable bits on Nextflow `bin/`.

    Args:
        artifact: Compiled target `Artifact` mapping relative paths to UTF-8 text.
        out: Destination directory (created if missing).
        inline: When `True` and `artifact.target == 'cwl'`, inline all step tools and
            subworkflows into one self-contained `<workflow>.cwl` file.

    Returns:
        Path to the written root artifact file.
    """
    eff = inline_cwl_artifact(artifact)[1] if (inline and artifact.target == "cwl") else artifact
    return eff.write(out)
