# Compiler Architecture & Extension Guide

This page maps the normative [kernel specification](https://github.com/PolusAI/sophios/blob/master/design_docs/kernel_spec.md) onto the `src/sophios/` package tree, explains the statically enforced layer boundaries, and shows how to add a new language door or target backend without touching the core.

---

## The compiler pipeline

Every workflow passes through strict stage barriers orchestrated by `src/sophios/driver/compile.py`:

```text
  STAGE 1: LOAD & ELABORATE       STAGE 2: CHECK               STAGE 3: LOWER
  -------------------------       --------------               --------------
  surface/wic.py                  kernel/statics.py            doors/cwl/backdoor.py
  doors/cwl/importer.py    ───>   check_workflow(wf)   ───>    doors/nextflow/backdoor.py
  doors/nextflow/importer.py      (names, types,               surface/lift.py (.wic)
  doors/legacy/ (0.0.1)           exhaustiveness)              driver/draw.py (DOT)
        E101 - E104                  E201 - E208                  E301 - E303
```

Nothing in Stage 3 runs if Stage 2 emitted an error. Back doors receive an already statically checked Kernel `abt.Workflow` and either return `Lowered(Artifact, notes)` or `Refused(diagnostics)`.

---

## Package map (bottom-up)

| Package | Responsibility |
|---|---|
| `diagnostics.py` | Pure-stdlib leaf holding all 23 `Code` values (`E101`–`E504`), `Diagnostic`, `SourceSpan`, `Locator`, and `SophiosError`. |
| `kernel/` | Pure-stdlib ~2.6k-LOC core: `types.py` (strict type equality), `abt.py` (lexical ABTs + `alpha_equiv`), `statics.py` (single static gate), `dynamics.py` (executable reference oracle), `step_outputs.py`. |
| `surface/` | Current 0.2.0 `.wic` language: `syntax.py`, `schema.py` (Draft-07 JSON Schema), `values.py` (shared structural coercer), `elaborate.py`, `lift.py` (Kernel → `.wic`), `wic.py`. |
| `doors/` | Independent language doors (`doors/protocols.py` defines `Importer`, `Backdoor`, `Artifact`, and shared Stage-3 capability auditing): `doors/cwl/`, `doors/nextflow/`, `doors/legacy/` (read-only 0.0.1 quarantine). |
| `std/` | Built-in portable `.wic` tools (`touch`, `append`, `cat`, `echo`, `list_files`, `locate`). |
| `driver/` | `frontdoor.py` (`CompositeResolver` + `load`), `compile.py`, `targets.py`, `draw.py`. |
| `config.py`, `runners/`, `settings.py` | `sophios.toml` loader, runner models (`Cwltool`, `Toil`, `Nextflow`, `RunConfig`, `SlurmSettings`), shared validation. |
| `runtime/` | Local execution: `preflight.py`, `backends.py`, `_bundle.py`, `_job_folders.py`, `local.py`, `status.py`, `realtime.py`. |
| `sites/`, `compute.py` | Zero-install SSH/Slurm sites (`Machine`, `Slurm`) and `PolusAI/compute` Unix-socket client. |
| `api/python/`, `cli.py`, `main.py` | Public Python SDK (`Workflow`, `Step`, `Tool`, `types`, `legacy`), CLI parser, entry point. |
| `contrib/` | Isolated optional integrations (FastAPI `/compile`, ICT converter, WFB payload helpers). |

---

## Enforced 10-layer dependency stack

`lint-imports` verifies four contracts from `[tool.importlinter]` in `pyproject.toml` on every CI run:

```text
  TOP    contrib | main                      Graphical-builder integrations; CLI entrypoint
         api     | cli                       Python SDK; argument parser
         compute | sites                     Compute service client; SSH & Slurm sites
         runtime                             Local execution, preflight, bundling, realtime
         settings                            Shared compile/run settings
         config  | runners                   sophios.toml; Cwltool / Toil / Nextflow / RunConfig
         utils                               Small formatting & path helpers
         driver                              Resolution, compile driver, Graphviz drawing
         surface | doors | std               0.2.0 .wic; CWL/Nextflow/Legacy doors; std tools
  BASE   (_version) | diagnostics | kernel   Pure-stdlib leaves (allowlisted stdlib imports only)
```

1. **Strict downward layers:** Modules import only from layers strictly below them; siblings separated by `|` never import one another.
2. **Pure-stdlib base:** `sophios.kernel` and `sophios.diagnostics` may import only an explicit allowlist of Python stdlib modules (`collections`, `dataclasses`, `enum`, `itertools`, `json`, `math`, `sys`, `types`, `typing`).
3. **Door independence:** `doors.cwl`, `doors.nextflow`, and `doors.legacy` never import one another.
4. **Contrib quarantine:** Nothing outside `sophios.contrib` may import `sophios.contrib`.

---

## Verification & conformance oracle

Tests are split into **laws** (`tests/properties/`) and **execution/integration runs** (`tests/core/`):

- **Kernel soundness (`tests/properties/kernel/`):** Hypothesis generates well-typed ABTs (`gen.py`) and checks progress, preservation, metadata erasure, alpha-invariance, and an adversarial topological DAG scheduler.
- **Surface round-trip (`tests/properties/surface/`):** Verifies Python ↔ `.wic` ↔ Kernel equivalence and schema validity.
- **Door conformance (`tests/properties/doors/conformance.py`):** Verifies `door <= dynamics` — every workflow lowered and executed on CWL or Nextflow matches `kernel.dynamics.evaluate_workflow`, plus verbatim third-party tests against `bio-cwl-tools`, `nextflow-io`, and `nf-core`.

---

## Adding a new front door or target back door

Because doors are isolated behind `src/sophios/doors/protocols.py`, adding a new language (for example WDL or Flyte) requires **zero changes to `kernel/`**:

1. **Create `src/sophios/doors/<lang>/`** (and add it to the `Peer doors never import one another` contract in `pyproject.toml`).
2. **Front door (`Importer`):** Implement `load(path, ref, span) -> (Task | Workflow | None, diagnostics)`. Lift declarative constructs into Kernel `ExecTask`/`ScriptTask`/`Workflow`; wrap engine-only constructs as typed `OpaqueTask('<lang>', ...)`.
3. **Back door (`Backdoor`):** Implement `check_type(typ)` and `compile(workflow) -> Lowered | Refused`. Reuse `doors.protocols.audit_workflow_common(...)` for Stage-3 capability/int-domain checks, and emit `E301` on foreign `OpaqueTask`s.
4. **Register it:** Wire the extension in `driver/frontdoor.py` (`CompositeResolver`) and the target name in `driver/targets.py` (`get_backdoor`).
5. **Prove conformance:** Add a door test module under `tests/properties/doors/` plugging into `conformance.POSITIVE_BUILDERS` and `FAILURE_BUILDERS`.
