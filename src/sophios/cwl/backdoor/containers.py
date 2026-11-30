"""Scan CWL documents for their container image requirements."""
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urldefrag

import cwl_utils.parser as cwl

from ...lang.tools import ContainerImage


def cwl_containers(documents: Sequence[Path]) -> tuple[ContainerImage, ...]:
    """Every DockerRequirement across `documents`, as cwl-docker-extract reads them (no `$schemas` are fetched)."""
    return tuple(
        ContainerImage(req.dockerPull, req.dockerImageId, req.dockerLoad, req.dockerImport)
        for document in documents
        for req in _containers(_load(document.absolute().as_uri()))
    )


def _load(uri: str) -> Any:
    """The process at `uri`; a fragment names one process of a packed document.

    Not `cwl.load_document_by_uri`: it turns a `file:` URI back into a path with
    `Path(unquote_plus(...))`, which reads a '+' as a space and, on Windows, `/C:/...` as a
    path on the current drive. schema_salad's fetcher reads a `file:` URI on every platform.
    """
    document, fragment = urldefrag(uri)
    text = cwl.cwl_v1_2.LoadingOptions().fetcher.fetch_text(document)
    return cwl.load_document_by_string(text, document, id_=fragment or None)


def _containers(process: Any) -> list[cwl.DockerRequirement]:
    """Every DockerRequirement `process` declares, then each step's own and its process's, in order.

    The traversal of `cwl_utils.docker_extract`, which is not imported: importing it imports
    `cwl_utils.image_puller`, which calls `logging.basicConfig(level=logging.INFO)` and so prints
    every library's INFO records in this process.
    """
    found = _declared(process)
    if isinstance(process, cwl.WorkflowTypes):
        for step in process.steps:
            run = _load(step.run) if isinstance(step.run, str) else step.run
            found += _declared(step) + _containers(run)
    return found


def _declared(node: Any) -> list[cwl.DockerRequirement]:
    """The DockerRequirements a process or step declares itself: its requirements, then its hints."""
    return [requirement for requirement in (*(node.requirements or ()), *(node.hints or ()))
            if isinstance(requirement, cwl.DockerRequirementTypes)]
