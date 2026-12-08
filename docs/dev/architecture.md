# Architecture

How does Sophios compile, check, draw, and run a workflow across `.wic`, the
Python SDK, CWL, and Nextflow? Every authoring surface and importer elaborates
into one statically typed Kernel Abstract Binding Tree (`sophios.kernel`), and
every compilation target lowers from that checked Kernel representation without
re-reading source files or coupling to sibling targets.

## The compiler pipeline

1. **Kernel (`sophios.kernel`)**: the typed core calculus (`types.py`,
   `abt.py`, `statics.py`, `dynamics.py`, `equiv.py`). `abt.Workflow` and
   `abt.Task` (`ExecTask`, `ScriptTask`, `OpaqueTask`) represent lexical
   bindings, structured values, scatter/relational combinators (`MapExpr`,
   `ZipExpr`, `ProductExpr`, `FlattenExpr`, `GroupByExpr`, `JoinExpr`),
   guards/sums (`GuardExpr`, `CaseExpr`, `ChooseExpr`), exit-code tolerance
   (`TolerateExpr`), and ordering (`AfterExpr`). `statics.check_workflow` is
   the single type-and-scope gate, `dynamics.evaluate_workflow` is the
   executable reference semantics, and `equiv.alpha_equiv` checks structural
   equivalence up to binder renaming.
2. **Surface (`sophios.surface`)**: the `0.2.0` `.wic` language (`workflow:`
   and `tool:`). `parse_yaml` and `render_yaml` own YAML 1.2 parsing and
   canonical rendering with source spans (`!ii`, `!&`, `!*`), `wic_schema`
   emits the Draft 2020-12 JSON Schema, `elaborate` lowers `WicWorkflow` and
   `WicTool` into checked Kernel nodes, and `lift` projects any checked
   `abt.Workflow` back to a canonical `WicWorkflow`.
3. **Doors (`sophios.doors`)**: three peer boundary packages that never import
   one another:
   - `doors/cwl`: imports CWL v1.0–v1.2 `CommandLineTool`, `ExpressionTool`,
     and `Workflow` documents into Kernel tasks/workflows (`OpaqueTask` when
     inline JavaScript or unmodeled requirements are present) and lowers
     checked `abt.Workflow` nodes to self-contained CWL v1.2 artifact bundles.
   - `doors/nextflow`: imports Nextflow DSL2 scripts/modules via the Groovy AST
     reader into Kernel tasks/workflows and lowers checked `abt.Workflow`
     nodes to self-contained Nextflow DSL2 (`workflow.nf`, `nextflow.config`,
     `nextflow_params.json`, `nextflow_names.json`) or single-file compute
     service bundles.
   - `doors/legacy`: the quarantined `0.0.1` (`steps:` / `wic:`) reader,
     `wic: steps:` override applier, anchor linker, and EDAM/converter edge
     inference engine, elaborating `0.0.1` workflows one-way into
     `abt.Workflow`. Version dependency is strictly downward (`0.2.0` may call
     `0.0.1`, `.cwl`, or `.nf`; `0.0.1` cannot call `0.2.0`, `E207`).
4. **Driver (`sophios.driver`)**: `CompositeResolver` resolves local paths,
   `std/` built-in tools (`sophios.std`), and configured search paths across
   all dialects with cycle detection (`E105`). `compile_workflow` runs
   frontdoor resolution, `RunPolicy` capability checks and partial-failure
   rewriting, target lowering (`cwl` or `nextflow`), and artifact emission.
   `draw_workflow` projects a checked `abt.Workflow` directly to Graphviz DOT
   from Kernel lexical bindings without phantom subworkflow boxes.
5. **Python SDK (`sophios.api.python`)**: `Workflow`, `Step`, `Tool`, and
   `types` construct `0.2.0` surface ASTs directly and compile/run through the
   same `driver` and `runtime` pipeline as the CLI (`Workflow.from_wic` lifts
   any `.wic`, `.cwl`, or `.nf` workflow through `driver` + `surface.lift`).
   `sophios.api.python.legacy.CommandLineTool` bridges programmatic CWL
   `CommandLineTool` construction into `doors/cwl`.

## Around the compiler

- `sophios.main` and `sophios.cli` parse CLI arguments once (including
  `sophios import`), build `RunSettings` / `RunPolicy`, invoke `driver` and
  `runtime`, and render diagnostics (`sophios.diagnostics`, codes `E101`–`E504`)
  to stderr with exit code 1 on refusal.
- `sophios.runners` defines `Cwltool`, `Toil`, `Nextflow`, `RunSettings`,
  `RunConfig`, and `SlurmSettings` — the shared execution configuration values
  used by the CLI, `Workflow.run()`, `sites`, and `compute`.
- `sophios.runtime` handles local execution: `backends` prepares CWL (`cwltool`
  / `toil-cwl-runner`, plus single-file bundling in `_bundle.py`) and Nextflow
  run directories; `preflight` checks host binaries, input paths, and container
  images; `local` supervises child processes (`RunHandle`), logs, cancellation,
  and output summaries; and `realtime` runs sidecar `cwl_subinterpreter`
  watchers for `cwltool`.
- `sophios.sites` executes prepared backend launches over SSH on remote
  machines or Slurm clusters ([Sites](../sites.md)), and `sophios.compute`
  submits compiled CWL or Nextflow service bundles to the cluster compute
  service ([Compute](../compute.md)).

## Layers

Every module of `sophios` sits in one layer of a single stack, and imports
point downward only. Modules that share a layer (`a | b`) never import one
another, `kernel` and `diagnostics` import only a pure-stdlib allowlist, peer
doors (`doors.cwl`, `doors.nextflow`, `doors.legacy`) never import one another,
and core never imports `contrib`:

| Layer | What |
|---|---|
| `contrib \| main` | peripheral adapters (ICT, Workflow Builder, REST); CLI entry point |
| `api \| cli` | `0.2.0` Python SDK (`Workflow`, `Step`, `Tool`, `types`, `legacy`); CLI parser |
| `compute \| sites` | cluster compute-service client; SSH and Slurm remote execution |
| `runtime` | local backends, single-file CWL bundling, pre-flight, process supervision, real-time watchers |
| `settings` | shared compile and run settings |
| `config \| runners` | `sophios.toml` discovery/loading; runner and `RunConfig` dataclasses |
| `utils` | small path and formatting helpers |
| `driver` | multi-dialect `CompositeResolver`, `compile_workflow`, target registry, and `draw_workflow` |
| `surface \| doors \| std` | `0.2.0` `.wic` surface; peer `cwl`, `nextflow`, and `legacy` doors; built-in `std/` tools |
| `(_version) \| diagnostics \| kernel` | build version; stage-indexed diagnostic catalog; typed ABT, statics, dynamics, and alpha-equivalence |

`lint-imports` enforces all four contracts from `[tool.importlinter]` in
`pyproject.toml` on every CI run.
