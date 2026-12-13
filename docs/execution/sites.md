# Sites: SSH & Slurm

:::{admonition} Experimental module
:class: note

`sophios.sites` is experimental and sits outside `sophios.api.python`. It uses the same `RunConfig` and `SlurmSettings` as local runs and `sophios.compute`, and requires macOS, Linux, or WSL 2 (native Windows raises `E503`).
:::

A **site** is any remote macOS/Linux workstation, cloud VM (`Machine`), or Slurm cluster login node (`Slurm`) you can reach with `ssh`.

```text
  YOUR LAPTOP                          REMOTE SITE (NO SOPHIOS INSTALLED, NO DAEMON)
  -----------                          ---------------------------------------------
  1. Compile locally (CWL or NF)
  2. Pre-flight over 1 SSH call  ───>  Check inputs, bin/, container engine, Slurm
  3. Upload workflow files ONLY  ───>  <runs>/<run-id>/  (never copies your data)
  4. Launch detached leader      ───>  Machine: background process group
                                       Slurm:   sbatch job.sh (leader)
                                                  ├─ Toil / NF step job 1
                                                  └─ Toil / NF step job 2 ...
  5. Detach / attach anywhere    <───  Run folder IS the state record (run.json, leader, exit)
```

Before submitting to a site, three things must be true on the remote machine:

1. **Your data is already there.** Sophios uploads only compiled workflow descriptions, never your data, and outputs stay beside your data. Point `RunConfig(...).relative_to('/data/project')` at the project folder on the site.
2. **Your runner binaries are in `bin=`.** `bin` names the absolute directory containing `toil-cwl-runner`, `cwltool`, or `nextflow` (plus Java for Nextflow). Sophios puts `bin` first on `PATH` and never guesses.
3. **Container images (if used) are pullable** from a registry the site can reach. Tools that declare no `container` execute directly on the remote host without a container runtime.

---

## Submitting to a `Machine` (workstation / cloud VM)

Never point `Machine` at a Slurm login node — `Machine` runs jobs directly on that host. Use `Slurm` for clusters.

```python
from sophios.sites import Machine, RunConfig

ec2 = Machine("ssh://me@my-ec2", runs="/data/runs", bin="/data/envs/run/bin")
config = RunConfig("results").relative_to("/data/project")

# Optional dry-run check (writes nothing locally or remotely)
problems = ec2.check(workflow, config)

run = ec2.submit(workflow, config)
status = run.wait()  # Ctrl-C detaches cleanly; the remote run keeps going
```

`submit()` prints the run ID, runner, concurrency cap, output folder, and the exact one-liner to reattach from any computer:

```text
Submitting segment-20261125T040118-82bd5020 to my-ec2: toil-cwl-runner (a site's default for cwl), at most 64 at once (Sophios's default).
Outputs: /data/project/results (RunConfig(...))
From anywhere, Machine(url='ssh://me@my-ec2', runs='/data/runs', bin='/data/envs/run/bin', container_engine='docker').attach('segment-20261125T040118-82bd5020') follows it.
```

| `Machine(...)` argument | Contract |
|---|---|
| `url` | Strictly `ssh://[user@]host[:port]` (no path, no query). Matches `Host` entries in `~/.ssh/config` (for example `ssh://my-ec2`). |
| `runs=` | Required absolute directory holding `<runs>/<id>/` and the image cache `<runs>/.images`. Restricted to `[A-Za-z0-9/._+-]` (shell-safe for Toil job stores and `#SBATCH`). |
| `bin=` | Absolute directory holding runners and Java, restricted to `[A-Za-z0-9/._+-]`. Required by `check()` and `submit()`, optional for `attach()`. |
| `container_engine=` | Default `'docker'`; accepts `'podman'`, `'singularity'`, or any Docker-compatible command. Nextflow accepts `'docker'` or `'singularity'`. |

---

## Submitting to a `Slurm` cluster

`Slurm` submits one **leader** Slurm job (`sbatch --parsable <run>/job.sh`). Under **Toil** (default for `cwl`) and **Nextflow** (`target='nextflow'`), every workflow step/task becomes its own Slurm job. Under `Cwltool`, all steps run inside the single leader job.

```python
from sophios.sites import RunConfig, Slurm, SlurmSettings

hpc = Slurm(
    "ssh://me@login.cluster.example.org",
    runs="/project/me/runs",
    bin="/project/me/envs/run/bin",
)  # container_engine='singularity' by default
config = (
    RunConfig("results")
    .relative_to("/project/me/data")
    .slurm_settings(SlurmSettings(time="12:00:00", gpu_partition="gpu"))
)

run = hpc.submit(workflow, config)                   # Toil on Slurm
run_nf = hpc.submit(workflow, config, target="nextflow")  # Nextflow on Slurm
```

### Slurm placement & precedence rules

| `SlurmSettings` field | Sets | Fallback when omitted | Applies to |
|---|---|---|---|
| `partition=` | Leader job partition | Remote `SBATCH_PARTITION` → cluster default (`sinfo -a`) | Toil, Nextflow, cwltool (non-GPU) |
| `time=` | Leader wall-clock limit (required) | Remote `SBATCH_TIMELIMIT` → partition max (`E403` if infinite) | All runners |
| `memory=` | Leader memory | None (Toil/NF); largest step `ramMin`/`ramMax` (cwltool) | All runners |
| `steps_partition=` | Step/task job partition | Leader's partition | Toil, Nextflow |
| `steps_time=` | Step/task wall-clock limit | Shorter of leader time and step partition limits | Toil, Nextflow |
| `gpu_partition=` | GPU step/task partition | Unique GPU partition from `sinfo -a` (`E403` if 0 or >1) | Toil, Nextflow; cwltool leader |

#### How `SBATCH_*` environment variables interact

- Your remote `SBATCH_ACCOUNT` is read during `check()` and written explicitly into the leader's `#SBATCH` header and every Toil `--slurmArgs` / Nextflow `clusterOptions`.
- Extra profile settings such as `export SBATCH_QOS=...` in `~/.bash_profile` or `~/.profile` propagate naturally to the leader and step jobs.
- Before invoking `sbatch` (and inside the Nextflow leader before launching tasks), Sophios unsets any `SBATCH_*` variables that correspond to options Sophios explicitly sets in `#SBATCH` headers (`SBATCH_PARTITION`, `SBATCH_TIMELIMIT`, `SBATCH_MEM_PER_*`, `SBATCH_GRES`, `SBATCH_ACCOUNT`, etc.) so login-profile defaults cannot silently override your `SlurmSettings`.
- `SBATCH_CLUSTERS` and `SLURM_CLUSTERS` are refused (`E403`) because multi-cluster federation breaks runner job tracking.

#### Nextflow on Slurm

Sophios appends a focused Slurm executor block to the run's `nextflow.config`:

```groovy
executor {
    queueSize = 64
}
process {
    executor = 'slurm'
    queue = { task.accelerator ? 'gpu' : 'normal' }
    time = '43200s'
    memory = '4 GB'
    clusterOptions = { '--comment=sophios:<run-id> --account=lab' + (task.accelerator ? ' --gres=gpu:' + task.accelerator.request : '') }
}
```

Every task whose tool omits `Needs(memory=...)` gets 4 GiB by default (with an `E403` note during `check()`). Container GPUs are bound with `--nv` under Singularity and `--gpus all` under Docker (`doors/nextflow/backdoor.py`).

#### Single-job cwltool on Slurm

When you pass `runner=Cwltool(...)` to `Slurm`, the entire workflow runs inside one Slurm allocation sized to the largest literal step requirement (`--cpus-per-task`, `--mem`, and `--gres=gpu:<n>` on `gpu_partition`). `steps_partition` and `steps_time` are ignored.

---

## SSH transport & security model

- Sophios invokes your system `ssh` with `BatchMode=yes`, honoring `~/.ssh/config`, SSH agents, jump hosts, and VPNs — Sophios never reads or stores credentials.
- For clusters requiring a password or 2FA token, configure a `ControlMaster` connection in `~/.ssh/config` and authenticate once in a terminal before running Python:

  ```text
  Host my-cluster
      HostName login.cluster.example.org
      User me
      ControlMaster auto
      ControlPath ~/.ssh/control-%C
      ControlPersist 8h
  ```

- Every remote call runs inside a login `bash` shell so module profiles load. To guard against login profiles that accidentally read stdin, Sophios sends each script with its SHA-256 digest and refuses execution (`E503`) if anything mangled the stream.
- All paths and flags interpolated into remote scripts are strictly shell-quoted; `runs` and `bin` reject shell metacharacters at construction time.

---

(sites-outputs)=
## Where outputs go & folder safety

| Workflow output | `RunConfig()` (unnamed) | `RunConfig('/data/run7')` |
|---|---|---|
| File output (`glob`/`stdout`) | `<runs>/<id>/out/<basename>` | `/data/run7/<basename>` |
| Directory output (`glob='tiles'`) | `<runs>/<id>/out/tiles/` | `/data/run7/tiles/` |
| Output folder given a name (`'masks'`) | `<runs>/<id>/out/masks/` | `/data/run7/masks/` |
| Output folder given an absolute path (`'/data/masks'`) | Refused (`E401`) | Refused (`E401`) |

### Protecting named output folders

When you pass `RunConfig(folder)`, Sophios enforces strict anti-clobber rules at both `check()` and launch time:

- Must be **missing** (with an existing parent, created one level deep) or **empty** and not claimed by any active run under the same `runs` directory.
- Refused (`E401`) if non-empty, a symlink, inside an input folder, or overlapping `runs` itself.
- If a run fails or is cancelled, its job trap empties the outputs folder so you can safely re-submit with the exact same `RunConfig`. If a job is `SIGKILL`-ed before its trap runs, the first `status()` call that detects the dead job cleans up the folder and records `reason`, keeping the folder locked until then.

---

## Runners, flags, and cleanup

Minimum runner versions checked in `bin/`: `cwltool >= 3.1.20241217163858`, `Toil >= 9.5.0`, `Nextflow >= 26.04.2`.

- **Default concurrency:** 64 simultaneous steps/tasks (`Toil('--maxJobs', '8')` or `Nextflow('-qs', '8')` to adjust).
- **Toil scratch cleanup:** Defaults to `--clean always` (cleans `jobStore_<workflow>/` and `toil/{work,tmp}`). Override with `Toil('--clean', 'onSuccess' | 'onError' | 'never')`.
- **Site-managed flags are protected:** Passing flags the site controls (`--outdir`, `--jobStore`, `--batchSystem`, `-output-dir`, `-work-dir`, `-process.queue`, or `Toil(container_engine=...)`) raises `ValueError` before compilation.

---

## Following, detaching, and cancelling runs

`Run` exposes the same core interface as a local `RunHandle`:

| Method / Property | Behavior on a site |
|---|---|
| `run.id` | `<workflow>-<YYYYMMDD>T<HHMMSS>-<8 hex>` (UTC) |
| `run.status()` | Reads `<runs>/<id>/` (and `squeue`/`sacct` on Slurm while active). Auto-stops runs whose Slurm jobs are stuck on impossible limits (such as `PartitionTimeLimit`) and cancels orphaned step jobs if a leader died. |
| `run.wait(timeout=None)` | Polls every 5 s for the first minute, then every 60 s, streaming new `run.log` lines. Returns `RunStatus` on `COMPLETED`, `FAILED`, or `CANCELLED` (never raises on failure). Ctrl-C detaches cleanly. |
| `run.outputs()` | Parsed outputs dict once `COMPLETED`, else `None`. |
| `run.logs()` | Accumulated `run.log` text (job script + runner stdout/stderr). |
| `run.cancel()` | Marks run `cancelled`, sends `TERM` to the process group (Machine) or `scancel` to all run jobs (Slurm), and waits up to 120 s. |
| `site.attach(run_id)` | Reattaches from any machine given the same site class, `url`, and `runs`. |

### Run folder layout on the remote host

```text
<runs>/<id>/
├── run.json                Immutable run record (site, target, runner, Slurm placement, outdir)
├── job.sh                  Generated launcher script (with #SBATCH header on Slurm)
├── <workflow>.cwl          Packed CWL document + <workflow>_inputs.yml (CWL target)
├── nextflow_<workflow>/    workflow.nf, nextflow.config, work/ (Nextflow target)
├── leader                  Symlink to PID / Slurm job ID / `cancelled` / `none`
├── run.log                 Combined job + runner log
├── stdout                  Runner stdout (parsed for outputs)
├── batch/                  Toil step Slurm logs (Slurm only)
├── toil/ & jobStore_*/     Toil scratch (cleaned per --clean)
├── out                     Output folder (or symlink to named RunConfig outdir)
├── reason                  Failure / refusal explanation when ended abnormally
└── exit                    Final exit code (written last, after cleanup)
```

---

## What a site does NOT do

- Does not transfer data or download outputs back (`rsync` handles both cleanly).
- Does not auto-resume failed runs (re-submit fresh).
- Does not delete `<runs>/<id>/` folders automatically (you own the files and your umask applies).
- Does not run legacy `0.0.1` real-time analyses (`E404`).
- For key behavioral differences vs. `PolusAI/compute` (service account ownership, zero-copy absolute in-place output folders, per-step live `status().steps`, and retention auto-deletion), see [Choosing a Remote Execution Mode](choosing-remote.md) and [The Compute Service](compute-service.md).
