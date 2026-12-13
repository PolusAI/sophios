# Sophios

**Turn everyday commands, scripts, and existing tools into reproducible programs and multi-step workflows that run the same way on your laptop, a colleague's workstation, or an HPC cluster — with or without containers.**

If you run analysis commands by hand or glue them together with fragile shell scripts, Sophios gives you a clean, checkable way to describe **both** individual reproducible tools (`Tool` / `tool:`) and multi-step workflows (`Workflow` / `workflow:`). Write them in **Python** or short **`.wic` YAML**, run steps directly on your machine or inside containers (Docker, Podman, Singularity) whenever you choose, check every connection before anything executes, and emit standalone **CWL v1.2** or **Nextflow DSL2** pipelines with zero runtime lock-in.

```text
AUTHOR OR IMPORT           CHECK ONCE (NO CYCLES)     RUN ANYWHERE
----------------           ----------------------     ------------
Python   Tool / Workflow ─┐                         ┌─> CWL v1.2 (cwltool, Toil)
.wic     tool / workflow ─┼─> Neutral Typed Kernel ─┼─> Nextflow DSL2
CWL      .cwl files      ─┤   Strict types · File   └─> .wic 0.2.0 + draw()
Nextflow .nf / nf-core   ─┤   each/when/match/join
Legacy   0.0.1 .wic      ─┘   tolerate · E101-E504      Host OR Docker/Podman/
                                                        Singularity · Local,
                                                        SSH, Slurm, Compute
```

## Start where you are

Sophios serves a wide spectrum of users. Pick the path that matches what you are trying to do today:

::::{grid} 1 2 2 2
:gutter: 3

:::{grid-item-card} 1. New to workflows & bench scientists
:link: get-started/index
:link-type: doc

No Docker or compiler background required. Start from plain English: install Sophios, wrap one command into a reproducible tool, chain three steps, and see a picture of your pipeline before you run it.
:::

:::{grid-item-card} 2. Bioinformaticians & imaging practitioners
:link: authoring/index
:link-type: doc

Process real cohorts with scatter (`each`), partial-failure tolerance, `.bam`/`.bai` companions, GPUs, optional containers, and unmodified `bio-cwl-tools` + `nf-core` modules in one workflow.
:::

:::{grid-item-card} 3. Python SDK & HPC power users
:link: execution/index
:link-type: doc

Build tools and workflows programmatically, supervise local/async runs, target standalone CWL or Nextflow, or submit zero-install jobs over SSH to workstations, Slurm clusters, and `PolusAI/compute`.
:::

:::{grid-item-card} 4. Language designers & compiler developers
:link: concepts/index
:link-type: doc

Dive into the 2.6k-LOC pure-stdlib ABT kernel, strict structural types, `door <= dynamics` Hypothesis conformance, the 10-layer `import-linter` stack, and how to add a new target door.
:::

::::

---

## Why people use Sophios

- **Reproducible tools AND workflows:** Wrap a single script or CLI command into a self-contained, typed `.wic` or Python `Tool` you can share and run anywhere — or compose dozens of tools and subworkflows into a full pipeline.
- **Containers are optional, not mandatory:** Omit `container` to run host binaries and Conda scripts directly with zero container setup; add `container:` (Docker, Podman, or Singularity) on any tool where you want a pinned, portable image. Mix both freely in the same workflow.
- **Python and `.wic` say the exact same thing:** Prefer a readable declarative YAML file? Write `.wic`. Prefer programmatic loops, notebooks, and IDE autocomplete? Write Python. Convert freely in either direction (`write_wic()` / `Workflow.from_wic()`).
- **Keep the tools you already own:** Wire existing `.cwl` tools, Nextflow DSL2 `.nf` processes, and `nf-core` modules/subworkflows side by side without rewriting them. Portable tools compile to **both** CWL and Nextflow; engine-specific tools run natively on their home engine and refuse the other loudly (`E301`) rather than silently breaking.
- **Catch mistakes in seconds, not hours into a cluster job:** Static checking verifies every port name, type, file format/encoding/companion, and `match` arm before a single job starts — and lexical scoping makes dependency cycles structurally impossible.
- **Zero runtime lock-in:** Compiled CWL v1.2 and tree-shaken Nextflow DSL2 run directly with `cwltool`, `Toil`, or `nextflow` even on machines without Sophios installed.

---

## A quick taste: one branching workflow in Python and `.wic`

This workflow creates a file, runs two steps in parallel (`shout` and `word_count`), and combines their outputs into a single report. Click either tab — your choice of **Python** or **`.wic`** stays synced across the entire site:

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} cookbook/greeting_graph.py
:language: python
:caption: docs/cookbook/greeting_graph.py
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} cookbook/greeting_graph.wic
:language: yaml
:caption: docs/cookbook/greeting_graph.wic
```

:::
::::

Calling `workflow().draw()` (or `sophios --yaml greeting_graph.wic --graphviz`) turns the checked workflow straight into a diagram so you can verify the wiring by eye before running:

![The greeting graph: append feeds shout and word_count, which both feed combine](cookbook/greeting_graph.wic.gv.png)

---

## Explore all sections

::::{grid} 1 2 2 3
:gutter: 3

:::{grid-item-card} Get Started
:link: get-started/index
:link-type: doc

Install (with optional Docker & Nextflow), 5-minute Quickstart, and a 15-minute guided multi-sample pipeline.
:::

:::{grid-item-card} Authoring Guides
:link: authoring/index
:link-type: doc

Wiring, files & companions, control flow, partial failures, writing tools, mixing CWL + Nextflow, and migrating 0.0.1 `.wic`.
:::

:::{grid-item-card} Execution & HPC
:link: execution/index
:link-type: doc

Local runs, CWL target, Nextflow target, SSH & Slurm sites, `PolusAI/compute`, debugging, and `sophios.toml`.
:::

:::{grid-item-card} Concepts
:link: concepts/index
:link-type: doc

Mental model & the 4 rules, strict type system, and portable vs. opaque engine doors.
:::

:::{grid-item-card} Reference
:link: reference/index
:link-type: doc

`.wic` grammar & live schema, split Python & Developer APIs, CLI flags, `E101`–`E504` error codes, and CWL escape hatch.
:::

:::{grid-item-card} Cookbook & Developers
:link: cookbook/index
:link-type: doc

CI-verified `(.py, .wic)` recipe gallery plus compiler architecture, extension guide, and contribution workflow.
:::

::::

<!-- pdf-end -->

```{toctree}
:hidden:
:maxdepth: 2

get-started/index
authoring/index
execution/index
concepts/index
reference/index
cookbook/index
dev/index
```
