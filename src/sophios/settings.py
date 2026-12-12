"""Compute-service request schema and Slurm settings validation shared by ``compute`` and ``sites``."""
from importlib import resources
import json
from typing import Any, Final

from jsonschema import Draft202012Validator

from .runners import SlurmSettings

type Json = dict[str, Any]

#: The schema every request is checked against: the service's own, as Sophios was released with.
SCHEMA: Final[Json] = json.loads(resources.files("sophios").joinpath("run-request.schema.json").read_text("utf-8"))
#: Where the request holds each field of `SlurmSettings`: the leader's job, or each step's.
SLURM_FIELDS: Final = {
    "partition": ("leader", "partition"),
    "time": ("leader", "time"),
    "memory": ("leader", "memory"),
    "steps_partition": ("steps", "partition"),
    "steps_time": ("steps", "time"),
    "gpu_partition": ("steps", "gpuPartition"),
}
#: What the user wrote, by where the request holds it: `SLURM_FIELDS` read backwards, and the rest of a RunConfig.
_WRITTEN: Final = {
    **{f"{job}.{key}": f"SlurmSettings({name}=...)" for name, (job, key) in SLURM_FIELDS.items()},
    "basepath": "relative_to(...)",
    "workflowOutDir": "RunConfig(...)",
    "logLevel": "log_level(...)",
}
#: The schema's judge of the request's `leader` and `steps` alone, which hold the Slurm settings.
_SLURM_VALIDATOR: Final = Draft202012Validator(
    {"$defs": SCHEMA["$defs"], "properties": {job: SCHEMA["properties"][job] for job in ("leader", "steps")}}
)


def slurm_problems(settings: SlurmSettings) -> list[str]:
    """Return human-readable validation errors for `settings` against the vendored request schema."""
    jobs = slurm_jobs(settings)
    errors = list(_SLURM_VALIDATOR.iter_errors(jobs))
    refused = {tuple(error.absolute_path) for error in errors}
    zero_times = [
        _refused(_WRITTEN[f"{job}.time"], limit, SCHEMA["$defs"][job.capitalize()]["properties"]["time"]["description"])
        for job, fields in jobs.items()
        if isinstance(limit := fields.get("time"), str) and (job, "time") not in refused and set(limit) <= set("0:-")
    ]
    return [*map(schema_problem, errors), *zero_times]


def slurm_jobs(settings: SlurmSettings) -> Json:
    """Encode non-None fields of `settings` under `leader` and `steps` as the request schema expects."""
    jobs: Json = {}
    for name, (job, key) in SLURM_FIELDS.items():
        value = getattr(settings, name)
        if value is not None:
            jobs.setdefault(job, {})[key] = value
    return jobs


def schema_problem(error: Any) -> str:
    """Format one jsonschema validation error using user-facing field names."""
    pointer = "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in error.absolute_path)
    where = request_field(pointer)
    where = _WRITTEN.get(where, where)
    what = error.schema.get("description") if isinstance(error.schema, dict) else None
    if what and error.validator in ("type", "enum", "pattern"):
        return _refused(where, error.instance, what)
    return f"{where}: {error.message}"


def _refused(where: str, value: Any, what: str) -> str:
    return f"{where}: {value!r} is not {what}"


def request_field(pointer: str) -> str:
    """Convert an RFC 6901 JSON Pointer into a user-facing request field label."""
    parts = [part.replace("~1", "/").replace("~0", "~") for part in pointer.split("/")[1:]]
    if len(parts) > 1 and parts[0] == "inputs":
        return f"input {parts[1]}"
    return ".".join(parts) or "the request"
