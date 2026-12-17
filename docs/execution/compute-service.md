# The Compute Service (`PolusAI/compute`)

:::{admonition} Experimental module
:class: note

`sophios.compute` is experimental and tracks the `PolusAI/compute` Slurm driver contract (currently contract `3.x`; Nextflow requires `3.1.0`+). Requires macOS, Linux, or WSL 2 (native Windows raises `cmp002` because Python on Windows cannot open Unix domain sockets).
:::

When your cluster runs the `PolusAI/compute` Slurm driver, `sophios.compute.Service` compiles your Python workflow, validates the request locally against `run-request.schema.json`, and submits it over an SSH-forwarded Unix socket.

```python
from sophios.compute import RunConfig, Service, SlurmSettings
from sophios.runtime.status import RunState

config = (
    RunConfig("results")
    .relative_to("/shared/lab")
    .slurm_settings(
        SlurmSettings(time="2:00:00", memory="4G", steps_time="30:00")
    )
)

with Service("ssh://login.cluster.example.org") as service:
    run = service.submit(workflow, config)
    status = run.wait()
    if status.state is RunState.COMPLETED:
        print(run.outputs())
    else:
        print(status.state, status.reason)
        print(run.logs())
```

---

## Connecting to the service (Unix socket over SSH)

The compute service listens exclusively on a Unix socket (default `/run/slurm-driver/api.sock`), never a raw TCP port:

- **Remote host:** `Service("ssh://[user@]host[:port][/custom/api.sock]")` — Sophios launches a private `ssh -N -L` socket forward (never sharing a `ControlMaster`), honoring your `~/.ssh/config`, keys, agent, jump hosts, and interactive 2FA prompts. Closing the `Service` (or exiting Python) tears down the forward; Ctrl-C keeps it open.
- **Same host:** `Service("unix:///run/slurm-driver/api.sock")`.
- **`http://` / `https://`:** Refused (`cmp002`) — there is no HTTPS gateway in front of the service yet.

### Access model

- Anyone allowed to SSH to the host and open the socket may submit runs and read status/outputs/logs.
- Only the submitting user (or the service account) may `cancel()` a run (`cmp001` otherwise).
- All workflows execute under the service's Unix/Slurm account; final outputs in named folders are chgrp'd to the folder's group with group read/write permissions when the run ends cleanly.

---

## Configuring runs (`RunConfig` & `SlurmSettings`)

`Service.submit()` takes the same `RunConfig` and `SlurmSettings` as local runs and [Sites](sites.md):

| `RunConfig` / `SlurmSettings` | Request JSON field | Behavior on the compute service |
|---|---|---|
| `RunConfig(folder)` | `workflowOutDir` | Output folder on the cluster (relative to `relative_to`, or absolute). Must be missing (parent exists, created mode `2775`) or empty and unused by any active run. |
| `RunConfig()` | *(omitted)* | Outputs go to `<runs>/<account>/<run-id>/out`, auto-deleted after retention (default 14 days). |
| `.relative_to(path)` | `basepath` | Absolute directory anchoring relative input paths and `workflowOutDir` (required if any input or output folder is relative). |
| `.slurm_settings(SlurmSettings(...))` | `leader.*`, `steps.*` | `partition`, `time`, `memory` map to `leader`; `steps_partition`, `steps_time`, `gpu_partition` map to `steps`. Omitted fields fall back to the service's cluster defaults. |
| `.log_level(level)` | `logLevel` | Toil log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`); ignored on Nextflow. |

All paths must reside under the cluster's configured shared roots and contain no `~` or `$VARIABLE` expansions.

---

(compute-outputs)=
## Output folders & zero-copy in-place writes

| Workflow output | `RunConfig()` (unnamed) | `RunConfig('/lab/run7')` |
|---|---|---|
| File output (`glob` / `stdout`) | `<run>/out/<basename>` | `/lab/run7/<basename>` |
| Directory output (`glob='tiles'`) | `<run>/out/tiles/` | `/lab/run7/tiles/` |
| Output folder given a name (`'masks'`) | `<run>/out/masks/` | `/lab/run7/masks/` |
| Output folder given an absolute path (`'/lab/masks/p1'`) | **Written in place on CWL** (zero copy); refused on Nextflow | Refused: in-place runs cannot also name `workflowOutDir` |

### Rules for zero-copy in-place output folders (CWL only)

For multi-terabyte imaging/segmentation outputs where copying files at the end of a run is prohibitive, bind the tool's output directory to an **absolute path** (for example `Path('/lab/masks/p1')`) and pass `RunConfig()` (no `workflowOutDir`):

- All output folders in the run must be either all absolute paths (in-place) or all plain names (copied).
- An in-place run may return only its output folders and plain scalar values (no extra standalone files).
- The service refuses in-place writes if a step loops over the same path, shares the folder with another step, stages another input writable, or routes the folder through `when` / `linkMerge` — name the folder instead so it copies cleanly.
- On failure, standard `workflowOutDir` folders are left empty; an in-place folder keeps whatever the tool wrote (including partial attempt files if Toil retried the step).

---

## Submitting Nextflow workflows (`target='nextflow'`)

Pass `target="nextflow"` to run a Singularity-configured Nextflow DSL2 pipeline on Slurm (requires service contract `3.1.0`+):

```python
run = service.submit(workflow, config, target="nextflow")
```

Key differences from CWL on the compute service:

- **Single-file pipeline:** Sophios sends one self-contained Singularity `main.nf` (`{'files': {'main.nf': ...}}`).
- **Explicit output names:** Declare workflow outputs explicitly with valid Nextflow identifiers (`outputs=Outputs(masks=...)`); undeclared or incompatible names are refused with `E303`.
- **No absolute in-place output folders:** Give output folders a plain name (for example `'masks'`); they are filled in the run and published into `workflowOutDir`.
- **Containers & GPUs:** Every step runs under Singularity/Apptainer with GPU binding (`--nv`) when `Needs(gpus=...)` is declared, and task `HOME` is isolated to the task workdir.

---

## Following runs, inspecting requests, and error codes

### `Run` methods & properties

| Member | Behavior |
|---|---|
| `run.id`, `run.slurm_job`, `run.warnings` | Run ID, leader Slurm job ID, and any warnings returned at acceptance |
| `run.status()` | Polls `GET /runs/<id>`; `status.steps` lists live per-step Slurm job states while running |
| `run.wait(timeout=None)` | Polls every 10 s, printing state changes for both the run and individual steps; Ctrl-C detaches without cancelling |
| `run.outputs()` | Parsed outputs dict once `COMPLETED` (paths + metadata), else `None` |
| `run.logs()` | Contents of `leader.log` (`''` until Slurm starts the leader) |
| `run.cancel()` | Cancels the run and all queued/running Slurm step jobs, waiting up to 300 s |
| `service.attach(run_id)` | Reattaches from any session or machine |

Call `sophios.compute.build_request(workflow, config, inputs=..., target=...)` to inspect the exact JSON payload (validated locally against `run-request.schema.json`) without submitting anything.

### Compute client exceptions (`ComputeError`)

Compilation errors still raise `SophiosError` (`E1xx`–`E3xx`). Service-layer failures raise `ComputeError` subclasses with `.code` and `.messages`:

| Code | Exception | Meaning & fix |
|---|---|---|
| `cmp001` | `RequestRefused` | Invalid `RunConfig`, bad path/root, non-empty/locked folder, full disk (`MAX_DISK_PERCENT`), real-time analysis, contract `3.0.0` on Nextflow, cancelling someone else's run, or expired/deleted run ID. Each problem is reported on its own line. |
| `cmp002` | `ServiceUnavailable` | Native Windows (use WSL), unsupported URL scheme (`http://`/`https://`), SSH forward failed or dropped, closed `Service`, contract major-version mismatch, or service unreachable/502–504 for 5 minutes (Sophios retries safely every 5 s; if a POST timed out, the error prints the `Service(...).attach(...)` command). |
