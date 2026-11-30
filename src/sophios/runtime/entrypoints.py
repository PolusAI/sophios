"""Images without their entrypoints, as `--docker_remove_entrypoints` runs them: building each, and naming them in
the CWL the runner reads."""
import copy
from dataclasses import replace
from pathlib import Path
import tempfile
from typing import Any, Iterable, Iterator

from ..cwl.backdoor.artifacts import CompilationArtifact
from ..cwl.backdoor.artifacts import Cwl
from . import preflight


def remove_entrypoints(container_engine: str, artifacts: Iterable[CompilationArtifact]) -> None:
    """Build, in the local `container_engine` (docker or podman), a no-entrypoint copy of each image `artifacts` pull.

    https://cwl.discourse.group/t/override-docker-entrypoint-in-command-line-tool/695/2
    "I recommend changing your docker container to not use ENTRYPOINT."

    Each copy is the image's tag with -noentrypoint appended, the one
    `dockerPull_append_noentrypoint_artifact` points the tools at; no other image is touched.

    The reason is that we want to simultaneously allow
    1. release environments, where users will simply run code in a docker image and
    2. dev/test environments, where developers can run the latest code on the host machine and/or in the CI.

    With entrypoints, there is no easy way to switch between 1 and 2; developers will
    have to manually prepend the entrypoint string to the baseCommand, and/or possibly
    modify paths to be w.r.t. their host machine instead of w.r.t. the image. (/opt/.../main.py)

    Without entrypoints, to switch between 1 and 2, simply comment out DockerRequirement ... that's it!
    """
    if container_engine not in ('docker', 'podman'):
        return
    pulls = sorted({pull for artifact in artifacts for pull in _docker_pulls(artifact)
                    if _noentrypoint_tag(pull) != pull})
    for pull in pulls:
        tag = _noentrypoint_tag(pull)
        with tempfile.TemporaryDirectory() as tempdir:
            (Path(tempdir) / 'Dockerfile').write_text(f'FROM {pull}\nENTRYPOINT []\n', encoding='utf-8')
            preflight.run_engine([container_engine, 'build', '-t', tag, tempdir], f'build {tag}', container_engine)


def _docker_pulls(artifact: CompilationArtifact) -> Iterator[str]:
    """Each `dockerPull` the runner reads in `artifact` and its children."""
    for requirement in _docker_requirements(artifact.cwl):
        yield requirement['dockerPull']
    for child in artifact.children:
        yield from _docker_pulls(child)


def _docker_requirement(cwl: Cwl, section: str) -> dict[str, Any] | None:
    """The `DockerRequirement` under `cwl[section]`, in either CWL spelling.

    A hand-written adapter spells `requirements`/`hints` as a mapping keyed by
    class; cwl_utils (and so `tool_builder`) spells them as a list of
    `{class: ...}` entries. The entry is returned, not copied, so a caller
    holding a deep copy of `cwl` edits that copy in place.
    """
    entries = cwl.get(section)
    if isinstance(entries, dict):
        found = entries.get('DockerRequirement')
        return found if isinstance(found, dict) else None
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, dict) and entry.get('class') == 'DockerRequirement':
                return entry
    return None


def _noentrypoint_tag(image: str) -> str:
    """`image` with -noentrypoint appended to its tag; `latest` when it names none.

    The tag is read from the last path segment only, so a registry port is not a tag.
    A digest-pinned image has no tag and no built variant, so it is returned unchanged.
    """
    if '@' in image:
        return image
    path, _, name = image.rpartition('/')
    repo, _, tag = name.partition(':')
    if tag.endswith('-noentrypoint'):
        return image
    prefix = f'{path}/' if path else ''
    return f"{prefix}{repo}:{tag or 'latest'}-noentrypoint"


def _docker_requirements(process: Cwl) -> Iterator[dict[str, Any]]:
    """Each `DockerRequirement` with a `dockerPull`, in `requirements` or `hints`, of `process` and of every
    process embedded in its steps, at any depth. The entries are the process's own, not copies."""
    for section in ('requirements', 'hints'):
        requirement = _docker_requirement(process, section)
        if requirement is not None and requirement.get('dockerPull'):
            yield requirement
    steps = process.get('steps', [])
    for step in steps.values() if isinstance(steps, dict) else steps:
        if isinstance(step, dict) and isinstance(step.get('run'), dict):
            yield from _docker_requirements(step['run'])


def dockerPull_append_noentrypoint(cwl: Cwl) -> Cwl:
    """`cwl` naming the no-entrypoint images `--docker_remove_entrypoints` builds.

    Every `dockerPull` the runner reads gets -noentrypoint appended to its tag: under
    `requirements` or `hints`, of the document and of every process embedded in its
    steps, at any depth. `cwl` itself is not changed.
    """
    cwl_noentrypoint = copy.deepcopy(cwl)
    for requirement in _docker_requirements(cwl_noentrypoint):
        requirement['dockerPull'] = _noentrypoint_tag(requirement['dockerPull'])
    return cwl_noentrypoint


def dockerPull_append_noentrypoint_artifact(
        artifact: CompilationArtifact) -> CompilationArtifact:
    """Append the no-entrypoint tag throughout an artifact tree."""
    return replace(
        artifact,
        cwl=dockerPull_append_noentrypoint(artifact.cwl),
        children=tuple(dockerPull_append_noentrypoint_artifact(child)
                       for child in artifact.children),
    )
