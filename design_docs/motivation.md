# Sophios 0.8.0 Motivation & Rough Rollout Plan

> **Non-normative note for reviewers:** Do not treat this document as gospel or review PRs against its prose. This file
> records loose intent, historical rationale, and a rough rollout sketch until the Phase 4 cutover finishes (after which
> it can retire). **Our north star is [`kernel_spec.md`](kernel_spec.md)** — changes to `kernel_spec.md` are a big deal
> and govern what a workflow means. Structural/executable contracts live in code (`pyproject.toml` `import-linter`,
> `src/sophios/diagnostics.py`, and `tests/`).

---

## Why a Formal Kernel, Why PFPL, and Why Now?

Sophios began as a concise YAML authoring layer (`0.0.1`) compiled directly to CWL. That shortcut let us move fast while
CWL was our only backend, because the compiler could treat CWL itself as the middle end and pass CWL concepts straight
through.

Once Nextflow became a peer first-class target—and looking ahead to WDL, Flyte 2, and native Python tasks—that
architecture hit a wall. Mutating a CWL-shaped middle end in place forces duplicate type systems, passthrough shims for
engine-specific quirks, and fragile translation layers that emulate one workflow engine inside another. Every new
feature compounds complexity across the entire compiler rather than staying localized to one backend.

### Why go to the "extreme" of a formal PFPL specification?

Writing formal Abstract Binding Trees, typing rules, and big-step operational semantics for a scientific workflow
compiler can look heavy-handed at first glance. We borrow this discipline from Robert Harper's
[*Practical Foundations for Programming Languages* (PFPL, 2nd ed., Cambridge University Press)](https://www.cs.cmu.edu/~rwh/pfpl/)
and Guy Steele's [*Growing a Language*](https://doi.org/10.1023/A:1010085415024) for three concrete engineering reasons:

1. **Delete accidental complexity before writing code.** Workflow compilers accumulate most of their bugs in three
   places: stringly-typed graph wiring (`step/port` paths and global edge bags), ad-hoc subtyping over untagged unions
   (where runtime values like `[]`, `{}`, or JSON strings collide ambiguously), and implicit target-specific coercions.
   PFPL gives us a tiny, battle-tested core—lexically bound Abstract Binding Trees, labeled products (`Record`), labeled
   sums (`Sum`), explicit dynamic boundaries (`Any` / `box` / `unbox`), and strict type equality (`τ₁ == τ₂`)—where
   cycles are unrepresentable, canonical forms hold by construction, and front-door conveniences elaborate into an
   explicitly checked core.
2. **Make every backend a small, independent door.** Instead of defining Nextflow's behavior by replicating `cwltool`'s
   quirks (or vice versa), the Kernel defines one pure, executable reference semantics (`kernel/dynamics.py`). Each
   backend proves soundness one-way against that oracle and erases Kernel constructs to idiomatic target code without
   `sophios:` runtime wrappers.
3. **Keep the codebase small enough for one human to audit.** A small core lets us retire the legacy CWL-coupled middle
   end (`ir/`, `lang/`, `cwl/`, `nextflow/`) cleanly while making each workflow engine a self-contained door
   (`doors/<lang>/`) that touches no core code.

### Why now, and what gets superseded?

`v0.7.0` shipped only `0.0.1` workflows (no `.wic` tool definitions), and our `0.2.0` surface is intentionally unfrozen
before `1.0`. Once external users, large corpora, and Python workflows depend on `0.2.0`, fixing foundational binding,
type, or wire-semantics mistakes becomes permanent compatibility debt. Doing one clean architectural reset now—while
keeping existing `0.0.1` workflows running behind a quarantined legacy door—is the last low-cost window to get the
foundation right.

In practice, this work supersedes `design_docs/sophios_nextflow_backend.md` (the legacy CWL-passthrough Nextflow
backend) and `docs/dev/language_spec.md` (unshipped `0.1.0` on a CWL substrate). Unshipped `lang_version: 0.1.0` is
dropped outright (`0.0.1 → 0.2.0`). At cutover, `docs/wic-reference.md` absorbs the `0.2.0` `.wic` syntax and grammar
from `kernel_spec.md` §6.1, and the cookbook migrates to `0.2.0`.

---

## Rough Architecture & Door Boundaries

The mental model is a thin hourglass: independent authoring surfaces and language doors on top, a tiny pure-stdlib
Kernel in the waist, and independent back doors and runners below. Adding a new language door edits no core code.

### Pipeline Flow

```text
  STAGE 1: LOAD (Parse & Resolve — E101–E104)  ──►  STAGE 2a: ELABORATE (E203–E208)
  ┌───────────────────────────┐  ┌──────────────────┐  ┌──────────────────────────┐
  │ src/sophios/surface/      │  │ doors/legacy/    │  │ Foreign Importers        │
  │ • syntax.py (+ ToolRes.)  │◄─┤ (quarantined     │  │ • doors/cwl/importer     │
  │ • schema · wic · elaborate│  │  0.0.1 only)     │  │ • doors/nextflow/importer│
  │ • lift.py                 │  └────────┬─────────┘  └────────────┬─────────────┘
  └─────────────┬─────────────┘           │                         │
                └─────────────────────────┼────────────┬────────────┘
                                          ▼            │ (sophios.std: 0.2.0 .wic tools)
  ╔════════════════════════════════════════════════════════════════════════════════════════╗
  ║  SOPHIOS KERNEL (src/sophios/kernel/ — 4 PURE-STDLIB PFPL FILES: abt/types/statics/dyn)║
  ║  No YAML, no I/O, no filenames, no diagnostics prose, no doors or runners              ║
  ║                                                                                        ║
  ║  ABT (lexical binders) ─► STAGE 2b: Statics (τ₁==τ₂ -> StaticError) ─► Pure dynamics   ║
  ╚════════════════════════════════════════════╤═══════════════════════════════════════════╝
                                               │  STAGE 3: LOWER  [driver/targets.py] (E3xx)
                     ┌─────────────────────────┼─────────────────────────┐
                     ▼                         ▼                         ▼
  ┌─────────────────────────┐  ┌─────────────────────────┐  ┌──────────────────────┐
  │ doors/cwl/backdoor      │  │ doors/nextflow/backdoor │  │ doors/<future>/      │
  │ • native CWL v1.2       │  │ • idiomatic DSL2        │  │ • importer.py        │
  │ • Opaque("cwl") verbatim│  │ • single-file compute   │  │ • backdoor.py        │
  │ • other Opaque -> E301  │  │ • other Opaque -> E301  │  │ (doors/protocols.py) │
  └────────────┬────────────┘  └────────────┬────────────┘  └──────────────────────┘
               └──────────────┬─────────────┘
                              ▼  (runtime/ coordinates driver/ + runners/ — doors/ & runners/ are peers)
  ┌────────────────────────────────────────────────────────────────────────────────────────┐
  │  EXECUTION  (runtime/ + runners/{protocols,cwltool,toil,nextflow}.py + sites + compute)│
  │  Stage 4 Preflight (RunPolicy, E4xx) · Stage 5 Run (Local/SSH/Slurm/Compute, E5xx)     │
  └────────────────────────────────────────────────────────────────────────────────────────┘
  [Top-level pure-stdlib leaf: src/sophios/diagnostics.py (E1xx–E5xx) — never imported by kernel/]
```

### Physical Module Layout (Target Shape)

New packages are built beside the frozen legacy pipeline with no top-level filename collisions and no Phase 4 renames
(enforced incrementally by `import-linter` contracts in `pyproject.toml`):

```text
  src/sophios/
  ├── kernel/                    # LAYER 0 — 4 pure-stdlib PFPL files (abt, types, statics, dynamics)
  │   └── abt.py · types.py · statics.py · dynamics.py
  ├── diagnostics.py             # LAYER 0 — standalone pure-stdlib leaf (E1xx–E5xx, SourceSpan, Locator)
  ├── std/                       # `sophios.std` — packaged 0.2.0 .wic cookbook tools (no .cwl in wheel)
  ├── surface/                   # LAYER 1 — 0.2.0 authoring surface (kernel + diagnostics + ruamel.yaml + jsonschema)
  │   ├── syntax.py              # YAML 1.2 (ruamel.yaml), !&/!*/!ii, type_expr, Pred, quantity, cmd_tpl, ToolResolver
  │   ├── schema.py              # single-source Draft-07 JSON Schema (--generate_schemas + Stage-1 validation)
  │   ├── wic.py                 # 0.2.0 TypedDict surface AST, Stage-1 parse_wic, format_type, write_wic, from_wic
  │   ├── elaborate.py           # Stage-2a literal checking, §3.2 coercions, Kernel task/workflow elaboration
  │   └── lift.py                # Kernel task/workflow -> one 0.2.0 .wic document that loads back (inverse of elaborate)
  ├── doors/                     # LAYER 1 — independent siblings (no door imports another door)
  │   ├── protocols.py           # Importer, Backdoor, TargetReport protocols (kernel + diagnostics)
  │   ├── legacy/                # quarantined 0.0.1 (isolated from surface/ and doors/cwl/)
  │   │   └── parse.py · wire.py · infer.py · schema.py
  │   ├── cwl/                   # EDAM mapping confined here
  │   │   └── importer.py · backdoor.py
  │   ├── nextflow/              # nf-lang invoked only when importing .nf
  │   │   └── importer.py · backdoor.py
  │   └── <future: wdl / flyte>/ # new targets touch no core code
  │       └── importer.py · backdoor.py
  ├── runners/                   # LAYER 1 PEER (imports diagnostics; peer to doors/)
  │   ├── protocols.py           # Runner protocol, RunPolicy, PolicySupport, require(), RunSettings, RunConfig
  │   └── cwltool.py · toil.py · nextflow.py · <future>.py
  ├── driver/                    # LAYER 2 — straight-line compiler driver (Stages 1 -> 2 -> 3)
  │   ├── frontdoor.py           # Stage 1 LOAD: CompositeResolver (surface + importers + legacy + std)
  │   ├── targets.py             # Stage 3 LOWER: closed target capability table + artifact writer
  │   └── compile.py             # frontdoor -> elaborate -> kernel.statics -> targets
  └── api/python/                # LAYER 3 — 0.2.0 Python SDK (imports surface/ and driver/)
      ├── _model.py              # Workflow, Step, Tool: zero-string builders -> canonical 0.2.0 dicts -> wic.elaborate_*
      ├── types.py               # types, port schemas, tool specs, labels, relational and dynamic combinators
      └── legacy.py              # quarantined CWL v1.2 CommandLineTool builder, bridged by Tool.from_clt
```

Foreign tools (`.cwl`, `.nf`) follow a two-tier import philosophy: declarative tools flatten automatically to portable
Kernel `Exec`/`Script`, while target-specific features (JS expressions, Groovy closures, shell-quoting quirks) wrap in
`Opaque(dialect)` so they run verbatim on their native target and refuse loudly (`E301`) on foreign targets (with
`sophios import --scaffold` to help port them).

Existing `0.0.1` corpora (`mm-workflows`, `image-workflows`, `nextflow_corpus`, `cookbook`) stay working through the
quarantined `doors/legacy/` door (including `steps:`-root syntax, global anchors, nested `wic: steps:` overrides,
automatic edge inference, and `--generate_schemas` composing `0.2.0` and `0.0.1` schemas without leaking `0.0.1`
knowledge into `surface/`).

---

## Rough Rollout Plan (4 Phases, ~7 PRs)

The legacy pipeline (`frontdoor.py`, `compiler.py`, `targets.py`, `ir/`, `lang/`, `cwl/`, `nextflow/`) stays frozen
untouched alongside the new packages until Phase 4 proves everything end-to-end and deletes the old code in one cutover:

1. **Phase 1 — Specification (1 PR, merged):** Establish `design_docs/kernel_spec.md` as the semantic north star.
2. **Phase 2 — Clean Kernel & Surface (2 PRs):**
   - **PR 2A (merged):** Pure-stdlib `kernel/` + `diagnostics.py` + property/oracle test suite (`tests/kernel/`).
   - **PR 2B (merged):** `surface/` (`.wic` YAML 1.2, Draft-07 schema, coercion elaboration, zero-string Python API,
     `tests/surface/`).
3. **Phase 3 — Clean Doors & Corpus Proof (3 PRs):**
   - **PR 3A-1 (Clean CWL Door + Driver + `std/`):** `doors/protocols.py`, `std/` (packaged `0.2.0` `.wic` cookbook
     tools), `doors/cwl/` (`cwl-utils`-backed importer + CWL v1.2 backdoor with representation injectivity and closed
     capability table), and `driver/` (`frontdoor.py`, `targets.py`, `compile.py`). Proves `0.2.0` workflows calling
     `.wic` and `.cwl` tools/workflows compile to standard CWL v1.2, pass `cwltool --validate`, import all valid `.cwl`
     files across `sophios`/`image-workflows`/`mm-workflows`/`biobb_adapters`, and match `kernel/dynamics.py` one-way in
     real `cwltool` runs.
   - **PR 3A-2 (Quarantined `doors/legacy/` + Legacy Corpus Gate):** `doors/legacy/` (`0.0.1` `steps:`-root parser,
     global anchors, `wic: steps:` overrides, edge inference `E208`, `0.0.1` schema) plugged into `driver/frontdoor.py`
     with zero edits to `doors/cwl/`. Proves `mm-workflows`, `image-workflows`, `nextflow_corpus`, and `cookbook`
     compile through `sophios.driver.compile`.
   - **PR 3B (Nextflow Door):** `doors/nextflow/` (strict DSL2 importer + idiomatic backdoor + single-file compute
     output), proven against Nextflow conformance fixtures and `nextflow_corpus`.
4. **Phase 4 — Cutover & Legacy Deletion (1 PR):** Wire `runners/`, `runtime/`, `sites/`, `compute.py`, `api/python/`,
   and `cli.py`/`main.py` to `driver/` + `runners/` + `diagnostics.py`; move legacy CWL `tool_builder` under
   `sophios.api.python.legacy`; delete the old CWL-coupled middle end (`frontdoor.py`, `compiler.py`, `targets.py`,
   `ir/`, `lang/`, `cwl/`, `nextflow/`); rewrite `docs/wic-reference.md` and cookbook for `0.2.0`; retire this file and
   cut `0.8.0`.
