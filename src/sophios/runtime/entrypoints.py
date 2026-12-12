"""Images without their entrypoints (`--docker_remove_entrypoints`): rebuild locally and rewrite `dockerPull` tags."""
from collections.abc import Iterable, Iterator
import copy
from pathlib import Path
import tempfile
from typing import Any

from sophios.doors.cwl.codec import dump_cwl, load_cwl_yaml
from sophios.doors.protocols import Artifact
from . import preflight

type Cwl = dict[str, Any]


def remove_entrypoints(container_engine: str, artifacts: Iterable[Artifact]) -> None:
    """Build a `-noentrypoint` copy of each `dockerPull` image referenced across `artifacts`."""
    if container_engine not in ("docker", "podman"):
        return
    pulls = sorted({
        pull
        for artifact in artifacts
        for pull in _artifact_docker_pulls(artifact)
        if _noentrypoint_tag(pull) != pull
    })
    for pull in pulls:
        tag = _noentrypoint_tag(pull)
        with tempfile.TemporaryDirectory() as tempdir:
            (Path(tempdir) / "Dockerfile").write_text(f"FROM {pull}\nENTRYPOINT []\n", encoding="utf-8")
            preflight.run_engine([container_engine, "build", "-t", tag, tempdir], f"build {tag}", container_engine)


def _artifact_docker_pulls(artifact: Artifact) -> Iterator[str]:
    for text in artifact.files.values():
        loaded = load_cwl_yaml(text)
        if isinstance(loaded, dict):
            for req in _docker_requirements(loaded):
                yield req["dockerPull"]


def _docker_requirement(cwl: Cwl, section: str) -> dict[str, Any] | None:
    entries = cwl.get(section)
    if isinstance(entries, dict):
        hit = entries.get("DockerRequirement")
        return hit if isinstance(hit, dict) else None
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, dict) and entry.get("class") == "DockerRequirement":
                return entry
    return None


def _noentrypoint_tag(image: str) -> str:
    if "@" in image:
        return image
    path, _, name = image.rpartition("/")
    repo, _, tag = name.partition(":")
    if tag.endswith("-noentrypoint"):
        return image
    prefix = f"{path}/" if path else ""
    return f"{prefix}{repo}:{tag or 'latest'}-noentrypoint"


def _docker_requirements(process: Cwl) -> Iterator[dict[str, Any]]:
    for section in ("requirements", "hints"):
        req = _docker_requirement(process, section)
        if req is not None and req.get("dockerPull"):
            yield req
    steps = process.get("steps", [])
    for step in steps.values() if isinstance(steps, dict) else steps:
        if isinstance(step, dict) and isinstance(step.get("run"), dict):
            yield from _docker_requirements(step["run"])


def dockerPull_append_noentrypoint(cwl: Cwl) -> Cwl:
    """Return a deep copy of `cwl` with `-noentrypoint` appended to every `dockerPull` tag."""
    rewritten = copy.deepcopy(cwl)
    for req in _docker_requirements(rewritten):
        req["dockerPull"] = _noentrypoint_tag(req["dockerPull"])
    return rewritten


def dockerPull_append_noentrypoint_artifact(artifact: Artifact) -> Artifact:
    """Return a new `Artifact` with `-noentrypoint` appended across every `.cwl` file."""
    new_files: dict[str, str] = {}
    for rel, text in artifact.files.items():
        loaded = load_cwl_yaml(text)
        if isinstance(loaded, dict):
            new_files[rel] = dump_cwl(dockerPull_append_noentrypoint(loaded))
        else:
            new_files[rel] = text
    return Artifact(artifact.target, artifact.root_file, new_files)
