"""Stage 3 target back-door registry and multi-file artifact writer."""
from pathlib import Path
import subprocess

from sophios.doors.cwl import CwlBackdoor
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


def write_artifact(artifact: Artifact, out_dir: Path, *, pack: bool = False) -> Path:
    """Write all files in `artifact` under `out_dir`, preserving executable bits on Nextflow `bin/`.

    Args:
        artifact: Compiled target `Artifact` mapping relative paths to UTF-8 text.
        out_dir: Destination directory (created if missing).
        pack: When `True` and `artifact.target == 'cwl'`, invoke `cwltool --pack` and
            return the packed `.cwl` file path instead of the root workflow file.

    Returns:
        Path to the written root artifact (or packed CWL file when `pack=True`).

    Raises:
        subprocess.CalledProcessError: If `pack=True` and `cwltool --pack` fails.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    for rel, text in artifact.files.items():
        dest = out_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
        if artifact.target == "nextflow" and rel.startswith("bin/"):
            dest.chmod(0o755)
    root_path = out_dir / artifact.root_file
    if pack and artifact.target == "cwl":
        packed = subprocess.run(
            ["cwltool", "--pack", str(root_path)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        packed_path = out_dir / f"{root_path.stem}_packed.cwl"
        packed_path.write_text(packed, encoding="utf-8")
        return packed_path
    return root_path
