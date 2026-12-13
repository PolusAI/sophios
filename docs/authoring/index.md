# Authoring Guides

These guides cover everything you need to write production workflows and tools in Python or `.wic`. Every multi-line example comes from tested files in `docs/cookbook/` or `tests/`, and switching between **Python** and **`.wic`** tabs stays synced across the whole site.

- **[Workflows, Steps & Wiring](workflows-and-wiring.md)** — Declaring inputs and outputs, explicit edges, reusing tools, ordering-only dependencies (`after`), and nesting subworkflows.
- **[Files, Directories & Paths](files-and-paths.md)** — How `File` and `Dir` values actually move through containers, relative path resolution, formats/encodings, companions (`.bam`/`.bai`), staging, and writable output folders.
- **[Control Flow & Data Shaping](control-flow.md)** — Loops (`each`, lockstep, nested, `drop_nulls`), relational ops (`zip`, `product`, `flatten`, `group_by`, `join`), guards (`when`), exhaustive `match`, and `choose`.
- **[Partial Failures](partial-failures.md)** — Surviving failing items in large cohorts with `on_failure: tolerate`, exit-code whitelists, and `Opt` propagation.
- **[Writing Tools](writing-tools.md)** — Describing your own CLI programs and scripts as portable 0.2.0 tools (`command`, `entrypoint`, `script`, `flag`/`opt`/`repeat`, staging, captures, `Needs`/GPUs).
- **[Mixing CWL & Nextflow Ecosystems](mixing-ecosystems.md)** — Composing unmodified `bio-cwl-tools`, `nextflow-io`, and `nf-core` modules/subworkflows in one workflow, with exact portability boundaries.
- **[Converting & Migrating](converting-and-migrating.md)** — Round-tripping Python ↔ `.wic`, importing `.cwl`/`.nf` files with `sophios import`, and migrating legacy 0.0.1 `.wic` workflows.

```{toctree}
:maxdepth: 1

workflows-and-wiring
files-and-paths
control-flow
partial-failures
writing-tools
mixing-ecosystems
converting-and-migrating
```
