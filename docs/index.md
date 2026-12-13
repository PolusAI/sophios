# Sophios

**Write typed, containerized workflows once in Python or `.wic` YAML. Compose the CWL and Nextflow tools you already own. Catch wiring, type, and machine errors before a single container starts — then emit standalone CWL v1.2 or Nextflow DSL2 pipelines that run locally, over SSH, or on Slurm with zero runtime lock-in.**

```text
  WRITE OR IMPORT                    STATICALLY CHECKED CORE          RUN STANDALONE ANYWHERE
  ---------------                    -----------------------          -----------------------
  Python SDK      (Workflow/Step) ┐                                ┌─ CWL v1.2     (cwltool, Toil)
  .wic YAML       (0.2.0)         ├─> Neutral Kernel (ABT) ────────┼─ Nextflow DSL2 (tree-shaken)
  .cwl tools/wf   (v1.0 - v1.2)   │   Strict types, Record/Sum/Opt └─ .wic 0.2.0  + Graphviz draw()
  .nf modules     (DSL2 v1 & v2)  │   each/when/match/tolerate
  legacy .wic     (0.0.1)         ┘   E101-E504 diagnostics           Local | SSH | Slurm | Compute
```

## Why Sophios exists

Scientific analyses rarely live in one program. You preprocess raw data, fan out across hundreds of samples, branch on quality metrics, tolerate the occasional failed sample without losing the rest of the cohort, and join the surviving outputs into a final report.

Writing that glue by hand breaks down the moment you need reproducibility across laptops and HPC clusters, or when half your lab's tools are CWL adapters and the other half are `nf-core` Nextflow modules. Sophios sits above the execution engines as a **small, typed workflow compiler**:

- **Two isomorphic authoring faces:** Write in Python (`sophios.api.python`) or concise `.wic` YAML. Both express the exact same workflow and round-trip cleanly (`write_wic()` / `Workflow.from_wic()`).
- **Real cross-ecosystem composition:** Wire unmodified `bio-cwl-tools` `.cwl` files, `nextflow-io` processes, `nf-core` modules/subworkflows, and inline Python `Tool(...)` definitions in the same workflow. Portable tools compile to **both** CWL and Nextflow; engine-specific tools run natively on their home target and fail loudly (`E301`) rather than silently misbehaving on the other.
- **Fail in seconds, not hours into a cluster job:** One static type and exhaustiveness checker verifies every port connection, file format/encoding/companion (`.bam` + `.bai`), and `match` branch before launch — and lexical binding makes dependency cycles structurally impossible.
- **Standalone, lock-in-free output:** Compiled CWL v1.2 and Nextflow DSL2 run directly with `cwltool`, `Toil`, or `nextflow` without Sophios installed. Emitted Nextflow pipelines are tree-shaken to include only the runtime helpers your workflow uses.
- **Zero-install remote & HPC submission:** Submit from your laptop to another workstation or a Slurm cluster over plain `ssh` (`sophios.sites`), or to a cluster's `PolusAI/compute` service (`sophios.compute`), using the same `RunConfig` as a local run.

## A first look

This branching workflow writes a greeting into a file, runs two steps in parallel (`shout` and `word_count`), and combines both results into one report. Click either tab — switching between **Python** and **`.wic`** syncs across the entire documentation site:

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} cookbook/greeting_graph.py
:language: python
:caption: greeting_graph.py
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} cookbook/greeting_graph.wic
:language: yaml
:caption: greeting_graph.wic
```

:::
::::

Calling `workflow().draw()` (or `sophios --yaml greeting_graph.wic --graphviz`) projects the checked workflow directly to Graphviz:

![The greeting graph: append feeds shout and word_count, which both feed combine](cookbook/greeting_graph.wic.gv.png)

## Where to start

::::{grid} 1 2 2 3
:gutter: 3

:::{grid-item-card} Get Started
:link: get-started/index
:link-type: doc

Install Docker/Conda/Sophios, run your first workflow in 5 minutes, and build a realistic multi-sample pipeline.
:::

:::{grid-item-card} Authoring Guides
:link: authoring/index
:link-type: doc

Deep guides on wiring, files & companions, scatter/conditions/matches, partial failures, writing tools, and mixing CWL + Nextflow.
:::

:::{grid-item-card} Execution & HPC
:link: execution/index
:link-type: doc

Run locally with cwltool, Toil, or Nextflow; submit over SSH or Slurm (`sites`); or target `PolusAI/compute`.
:::

:::{grid-item-card} Concepts & Semantics
:link: concepts/index
:link-type: doc

Understand the neutral ABT kernel, the strict type system, and how portable vs. opaque engine doors keep workflows honest.
:::

:::{grid-item-card} Reference
:link: reference/index
:link-type: doc

Authoritative lookup for `.wic` syntax, the Python & Developer APIs, CLI flags, `E101`–`E504` diagnostics, and `sophios.toml`.
:::

:::{grid-item-card} Cookbook & Developers
:link: cookbook/index
:link-type: doc

Copy CI-verified `(.py, .wic)` recipe pairs, or dive into the compiler architecture and contribution workflow.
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
