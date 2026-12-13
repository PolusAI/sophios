# Choosing a Remote Execution Mode

Sophios supports four ways to run the exact same `Workflow` object, all sharing the same `RunConfig` and `SlurmSettings` classes from `sophios.runners`:

```text
  YOUR LAPTOP / SCRIPT
    │
    ├── 1. Local             workflow.run(config=cfg)          Small runs, dev & debugging
    │
    ├── 2. sites.Machine     Machine('ssh://box', ...).submit  Workstation / EC2 over plain SSH
    │                                                          (zero Sophios install on remote)
    │
    ├── 3. sites.Slurm       Slurm('ssh://login', ...).submit  Any Slurm cluster over plain SSH
    │                                                          (runs as YOU, zero daemon)
    │
    └── 4. compute.Service   Service('ssh://svc').submit       Cluster running PolusAI/compute
                                                               (shared service account, in-place
                                                                TB outputs, per-step Slurm API)
```

---

## Decision matrix

| Question | Local (`workflow.run`) | `sites.Machine` | `sites.Slurm` | `compute.Service` |
|---|---|---|---|---|
| **Where does data live?** | This machine | Already on the remote box | Already on cluster shared FS | Already on cluster shared roots |
| **Sophios installed on remote?** | Yes | **No** | **No** | **No** (cluster runs `PolusAI/compute`) |
| **Run outlives laptop / SSH?** | No (unless `nohup`) | **Yes** (`attach(id)` anywhere) | **Yes** (`attach(id)` anywhere) | **Yes** (`attach(id)` anywhere) |
| **Unix / Slurm account** | Your user | Your SSH user | Your SSH user + `SBATCH_ACCOUNT` | Shared compute service account |
| **Targets supported** | CWL (`cwltool`, `Toil`), Nextflow | CWL (`Toil`, `cwltool`), Nextflow | CWL (`Toil`, `cwltool`), Nextflow | CWL (`Toil`), Nextflow (contract 3.1+) |
| **Containers** | Optional (host or Docker/Podman/Singularity) | Optional (host or Docker/Podman/Singularity) | Optional (host or Singularity/Docker/Podman; Singularity default) | Singularity (Apptainer) only |
| **Step parallelism** | Single machine | Up to 64 concurrent (configurable) | Each step = own Slurm job (Toil/NF) | Each step = own Slurm job (Toil/NF) |
| **Zero-copy in-place TB output folders** | Local CWL | Refused (`E401`) | Refused (`E401`) | **Yes** (CWL target, absolute paths) |
| **Output retention** | Permanent | Permanent (`<runs>/<id>/`) | Permanent (`<runs>/<id>/`) | Named outdirs permanent; unnamed runs deleted after retention window (default 14 days) |
| **Real-time analysis (`0.0.1`)** | Yes (local `cwltool` only) | Refused (`E404`) | Refused (`E404`) | Refused (`cmp001`) |
| **API stability** | Stable (`sophios.api.python`) | Experimental (`sophios.sites`) | Experimental (`sophios.sites`) | Experimental (`sophios.compute`) |
| **Windows support** | WSL 2 | WSL 2 (`E503` on native Win) | WSL 2 (`E503` on native Win) | WSL 2 (`cmp002` on native Win) |

---

## Quick rule of thumb

- **Developing or testing on a laptop:** Use [Running Locally](running-locally.md).
- **You have SSH access to a beefy workstation, EC2 box, or standard university/NIH Slurm cluster with no special daemon:** Use [Sites: SSH & Slurm](sites.md). Nothing needs to be installed except your runner (`toil-cwl-runner`, `cwltool`, or `nextflow`) and container engine.
- **Your institution runs `PolusAI/compute` (or you need zero-copy in-place output directories for multi-terabyte imaging plates):** Use [The Compute Service](compute-service.md).
