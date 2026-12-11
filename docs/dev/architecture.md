# Architecture

This page is for developers. After it you will know which package does each
part of the work, from reading a file to running a workflow, and where to
look for a stage you want to change. The design of record is the
[kernel specification](https://github.com/PolusAI/sophios/blob/master/design_docs/kernel_spec.md);
this page says where its parts live in the code.

## One form in the middle

Everything Sophios reads becomes one typed form, the kernel workflow
(`sophios.kernel`), and everything it writes is made from that form:

```text
.wic (current)  --+
Python SDK      --+                                +--> CWL       --> cwltool, Toil
.wic (0.0.1)    --+--> kernel workflow --> check --+--> Nextflow  --> Nextflow
CWL file        --+                                +--> .wic (current)
Nextflow file   --+
```

A reader never talks to a writer, and two readers never talk to each other.
So a new reader works with every target, and a new target works with every
reader.

## The packages, from the bottom up

1. **`sophios.kernel`**: the kernel workflow and its rules. `abt.py` holds
   the values, tasks (`ExecTask`, `ScriptTask`, `OpaqueTask`) and
   expressions: calls, loops (`MapExpr`), `zip`, `product`, `flatten`,
   `group_by`, `join`, conditions (`GuardExpr`), matches (`CaseExpr`,
   `ChooseExpr`), failure tolerance (`TolerateExpr`) and ordering
   (`AfterExpr`). `statics.check_workflow` checks names and types, the one
   gate every workflow passes. `dynamics.evaluate_workflow` runs a workflow
   on stand-in tools, the reference for what a workflow means.
   `abt.alpha_equiv` says whether two workflows are the same up to their
   names.
2. **`sophios.surface`**: the current `.wic` language. `wic.parse_wic` reads
   a file, `schema` holds its JSON Schema, `elaborate` turns a file into a
   kernel workflow, and `lift.to_wic_doc` turns any kernel workflow back
   into a file; `wic.write_wic` writes it.
3. **`sophios.doors`**: one package per foreign language, none importing
   another:
   - `doors/cwl` reads CWL tools and workflows. A tool it cannot express in
     the kernel's own terms, such as one with JavaScript, becomes an
     `OpaqueTask` that only the CWL target can run. It also writes the CWL
     target.
   - `doors/nextflow` reads Nextflow processes and workflows, and writes the
     Nextflow target.
   - `doors/legacy` reads the old `.wic` format (0.0.1), including the
     connections that format found for the author. It reads only: the
     current language may call an old file, and an old file may not call a
     current one (`E207`).
4. **`sophios.std`**: the few tools Sophios carries itself (`touch`,
   `append`, `cat`, `echo`, `list_files`, `locate`), as `.wic` files.
5. **`sophios.driver`**: `frontdoor.CompositeResolver` finds the file a
   `run:` names, in any of the languages, and stops a workflow that calls
   itself (`E102`). `compile.compile_workflow` reads, checks and writes for
   a target. `draw.draw_workflow` draws a checked workflow.
6. **`sophios.config`**, **`sophios.runners`**, **`sophios.settings`**:
   `sophios.toml`, the runner classes (`Cwltool`, `Toil`, `Nextflow`) and
   `RunConfig`, and the settings a compile and a run share.
7. **`sophios.runtime`**: runs on this machine. `preflight` checks the
   machine before a run, `backends` prepares what each runner reads,
   `_bundle` lays out the CWL files and the job, `_job_folders` names a
   folder written in place in the CWL job, `local` starts and watches the
   runner, and `realtime` runs the real-time analyses beside cwltool.
8. **`sophios.sites`**, **`sophios.compute`**: run on another machine over
   ssh, or on Slurm ([Sites](../sites.md)), and submit to a cluster's compute
   service ([Compute](../compute.md)).
9. **`sophios.api.python`**, **`sophios.cli`**: the Python SDK (`Workflow`,
   `Step`, `Tool`, and `types`) and the command-line parser. The SDK builds
   the same `.wic` documents the language reads, so both go through
   `surface` and `driver` alike.
10. **`sophios.main`**, **`sophios.contrib`**: the command's entry point,
    and the graphical-builder adapters ([Contrib](../contrib.md)).

`sophios.diagnostics` holds every code, `E101` to `E504`, with its meaning
and fix.

## Layers

Every module of `sophios` sits in one layer, and imports only from the
layers below it. Modules that share a layer (`a | b`) never import each
other:

| Layer | What |
|---|---|
| `contrib \| main` | graphical-builder adapters; the command's entry point |
| `api \| cli` | the Python SDK; the command-line parser |
| `compute \| sites` | the compute-service client; ssh and Slurm |
| `runtime` | running on this machine |
| `settings` | settings a compile and a run share |
| `config \| runners` | `sophios.toml`; the runner classes |
| `utils` | small path and formatting helpers |
| `driver` | finding files, compiling, drawing |
| `surface \| doors \| std` | the current `.wic` language; the readers and writers of other languages; Sophios's own tools |
| `(_version) \| diagnostics \| kernel` | the version; the codes; the kernel workflow |

`lint-imports` enforces four rules from `[tool.importlinter]` in
`pyproject.toml` on every CI run: the layers above; `kernel` and
`diagnostics` import only a few standard-library modules; the three doors
never import one another; and nothing outside `contrib` imports it.
