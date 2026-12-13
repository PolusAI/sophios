# Get Started

These three guides assume **no prior workflow-engine experience** and **do not require Docker to begin**. They walk you step-by-step from installing Sophios to writing your first reproducible tool, chaining steps into a workflow, and running a real multi-sample pipeline.

1. **[Install](install.md)** — Install Python/Conda and Sophios in two minutes, verify immediately with a zero-Docker host run, and optionally add Docker/Podman/Singularity or Nextflow when you need them.
2. **[Quickstart](quickstart.md)** — Turn one everyday command into a reusable, reproducible tool (no container required), then chain three steps into a workflow in plain English, check it, draw it, and run it.
3. **[Guided Pipeline](guided-pipeline.md)** — Graduate to a real multi-sample lab workflow with sample tables, per-sample loops (`each`), skipping blanks (`when`), switching algorithms (`match`), surviving bad samples (`tolerate`), and watching Sophios catch a deliberate mistake before anything runs.

```{toctree}
:maxdepth: 1

install
quickstart
guided-pipeline
```
