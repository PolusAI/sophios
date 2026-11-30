"""CWL job inputs as a CWL runner gets them."""

from __future__ import annotations

import copy
from collections.abc import Callable, Collection, Mapping
from pathlib import PurePath, PurePosixPath, PureWindowsPath
from typing import Any, TypeAlias

from ...edam import resolve_file_format
from ...lang.aliases import Json


#: An empty directory of a given name, as a runner takes one in a job.
EmptyDirectory: TypeAlias = Callable[[str], Json]


def directory_literal(name: str) -> Json:
    """An empty directory named `name` as CWL writes one: a Directory literal the runner creates."""
    return {"class": "Directory", "basename": name, "listing": []}


def runner_job_inputs(job_inputs: Mapping[str, Any], output_targets: Collection[str],
                      empty_directory: EmptyDirectory = directory_literal) -> Json:
    """`job_inputs` as a runner gets them: each File's format resolved, and each of `output_targets` (the root
    job keys `output_target_inputs` names) an empty directory the runner creates under the name it gave."""
    return name_output_targets(resolve_file_formats(job_inputs), output_targets, empty_directory)


def name_output_targets(job_inputs: Mapping[str, Any], output_targets: Collection[str],
                        empty_directory: EmptyDirectory = directory_literal) -> Json:
    """A copy of `job_inputs` in which each of `output_targets` is an empty directory the runner creates under the
    name it gave, as `empty_directory` writes one: a runner given an absolute path for a Directory would never
    create it."""
    job = dict(job_inputs)
    for name in output_targets:
        if name in job:
            job[name] = _output_target_directory(job[name], name, empty_directory)
    return job


def resolve_file_formats(job_inputs: Mapping[str, Any]) -> Json:
    """A copy of `job_inputs` in which each File's list of possible formats is the one its file has, or none:
    what every runner needs, local or not."""
    resolved = copy.deepcopy(dict(job_inputs))
    _normalize_file_formats(resolved)
    return resolved


def _normalize_file_formats(value: Any) -> None:
    match value:
        case {"class": "File", "format": list() as formats} as file_input:
            match resolve_file_format(file_input, formats):
                case str() as concrete_format:
                    file_input["format"] = concrete_format
                case _:
                    file_input.pop("format", None)
        case Mapping() as mapping:
            for item in mapping.values():
                _normalize_file_formats(item)
        case list() as items:
            for item in items:
                _normalize_file_formats(item)


def _output_target_directory(value: Any, source_key: str, empty_directory: EmptyDirectory) -> Any:
    """The empty directory for a name, or for a Directory read as one: its `location`, `path` or `basename`. An
    absolute path or a URL is left as written: it is a Directory as CWL reads any, and where a tool may write is the
    runner's to say (`InplaceUpdateRequirement`)."""
    match value:
        case str() as name:
            pass
        case {"class": "Directory", "location": str() as name}:
            pass
        case {"class": "Directory", "path": str() as name}:
            pass
        case {"class": "Directory", "basename": str() as name}:
            pass
        case _:
            return value
    if "://" in name or PurePosixPath(name).is_absolute() or PureWindowsPath(name).is_absolute():
        return value
    return empty_directory(_output_target_basename(name, source_key))


def _output_target_basename(location: str, source_key: str) -> str:
    basename = PurePath(location).name
    if not basename or basename != location:
        raise ValueError(
            f"output-target Directory input {source_key!r} must be a simple directory name, got {location!r}"
        )
    return basename
