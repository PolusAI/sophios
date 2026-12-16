# Execution & Targets

Once a workflow passes static checks, Sophios compiles it into standalone artifacts for either **CWL v1.2** or **Nextflow DSL2** and runs it locally, over plain SSH on another workstation or Slurm cluster, or through `PolusAI/compute`.

- **[Running Locally](running-locally.md)** — The 4-stage local lifecycle, `check`/`compile`/`run`/`start`/`run_async`, inputs, output paths, container engines, caching, and legacy real-time watchers.
- **[The CWL Target](cwl-target.md)** — `cwltool` and `Toil`, emitted CWL v1.2 directory layout, single-file inlining/packing, and standalone execution.
- **[The Nextflow Target](nextflow-target.md)** — Nextflow DSL2 output, tree-shaken standalone pipelines, Docker & Singularity GPUs, `-resume`, and exact target boundaries.
- **[Choosing a Remote Execution Mode](choosing-remote.md)** — Side-by-side comparison of Local, `sites.Machine`, `sites.Slurm`, and `compute.Service`.
- **[Sites: SSH & Slurm](sites.md)** — Zero-install remote execution over SSH and Slurm, job placement & `SBATCH_*` precedence, folder safety, detach/attach, and cleanup.
- **[The Compute Service](compute-service.md)** — Submitting to `PolusAI/compute` over SSH-forwarded Unix sockets, in-place outputs, and service contracts.
- **[Debugging & Drawing](debugging-and-drawing.md)** — `draw()` / `sophios draw`, reading `E1xx`–`E5xx` diagnostics, `sophios explain`, `--diagnostics json`, and runtime failure triage.
- **[Configuration (`sophios.toml`)](configuration.md)** — Project configuration discovery, tool search paths, and editor JSON Schema setup.

```{toctree}
:maxdepth: 1

running-locally
cwl-target
nextflow-target
choosing-remote
sites
compute-service
debugging-and-drawing
configuration
```
