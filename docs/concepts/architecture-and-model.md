# Architecture & Mental Model

Most workflow tools grow out of one execution engine — a YAML wrapper bolted onto CWL, or a Groovy DSL tightly coupled to Nextflow's scheduler. Adding a second engine to an engine-shaped compiler creates a combinatorial mess of shims and leaky abstractions.

Sophios takes a classic programming-languages compiler architecture instead: **everything enters one small, pure, typed Kernel in the middle, and every backend lowers strictly downward from that Kernel.**

```text
  FRONT DOORS (parse & elaborate)       NEUTRAL KERNEL (~2.6k LOC)        BACK DOORS (lower)
  -------------------------------       --------------------------        ------------------
  0.2.0 .wic       (surface/)    ──┐                                  ┌── CWL v1.2       (doors/cwl/)
  Python SDK       (api/python/) ──┼──> Abstract Binding Tree (ABT) ──┼── Nextflow DSL2  (doors/nextflow/)
  0.0.1 .wic       (doors/legacy)──┤    + Static checker (statics.py) └── 0.2.0 .wic     (surface/lift.py)
  CWL v1.0-v1.2    (doors/cwl/)  ──┤    + Reference oracle (dynamics)     + Graphviz DOT (driver/draw.py)
  Nextflow DSL2    (doors/nf/)   ──┘
```

A front door never talks to a back door, and peer doors (`doors/cwl/`, `doors/nextflow/`, `doors/legacy/`) never import one another. Adding a new target language (such as WDL or Flyte) or a new authoring surface requires zero edits to the Kernel.

---

## Core vocabulary

- **Tool:** A description of one executable unit (`command`, `entrypoint`, or `script`), its container image, hardware `Needs`, typed inputs, and output captures. A tool does nothing on its own.
- **Step:** One invocation of a tool, subworkflow, `match`, `choose`, or relational operator (`zip`, `product`, `flatten`, `group_by`, `join`, `box`, `unbox`) inside a workflow, with bound inputs and optional `each`, `when`, `on_failure`, and `after`.
- **Workflow:** A named, typed, lexically ordered sequence of steps mapping declared `inputs` to declared `outputs`.
- **Target:** The standalone workflow language Sophios emits (`cwl` or `nextflow`).
- **Runner:** The external engine that executes compiled target artifacts (`cwltool`, `toil-cwl-runner`, or `nextflow`).

---

## Why dependency cycles are impossible (Abstract Binding Trees)

Inside `src/sophios/kernel/abt.py`, every workflow is a **lexically bound Abstract Binding Tree** (following Robert Harper's *Practical Foundations for Programming Languages*):

- A workflow's steps form a `let`-telescope: binding `k` can reference only workflow inputs and bindings `1 .. k-1` above it.
- Loop binders (`each`), sum-case binders (`match`), and command-word binders (`.opt`/`.repeat`) are true lexical binders with alpha-equivalence (`abt.alpha_equiv`).
- File paths, YAML syntax, `step/port` strings, and global anchors do not exist inside the Kernel.

Because forward references cannot be resolved in a `let`-telescope (`E201`), **in-workflow dependency cycles are structurally unrepresentable**. Cross-workflow call cycles (`A -> B -> A`) are caught deterministically at Stage 1 by `CompositeResolver` (`E102`).

---

## The four rules of Sophios

Four invariants hold uniformly across `.wic`, the Python SDK, and both execution targets:

1. **Any step or command value can be a function of the item in scope.**
   In Python, passing a lambda to `.bind(...)`, `.each(...)`, `.when(...)`, `group_by(key=...)`, `join(on=...)`, or `port.opt(...)`/`port.repeat(...)` does **not** ship Python code to containers. Sophios calls the function **once** at graph-construction time with typed symbolic placeholders, in the positional order items were introduced (parameter names are never read; wrong arity fails with `E102`), and records the pure Kernel expression directly into the workflow.

2. **A `match` is always keyed by the matched type's own cases — never raw strings.**
   In Python, `Step.match` accepts `Mode.Fast` for an `Enum`, `types.Some`/`types.Null` for `Opt`, `types.File`/`types.Dir` for a union, and `MySum.arm` for a declared `Sum`. Any missing or invalid case fails statically with `E205`.

3. **Everything Sophios reads either lifts losslessly to `0.2.0` `.wic` or refuses loudly with `E301`.**
   Any portable `.wic` (0.2.0 or 0.0.1), `.cwl` tool, or `.nf` process round-trips through `write_wic()` / `sophios import` into a `0.2.0` `.wic` file that elaborates back to the alpha-equivalent Kernel workflow. Anything that relies on engine-specific opaque semantics refuses with `E301` naming the exact construct rather than silently approximating it.

4. **A value lives in one place.**
   An in-place literal bound to a tool's output directory (such as `outDir: results`) stays a literal on the step in the workflow. Only when running on `cwltool` or `Toil` does Sophios mirror it in the runner's job file — because those runners require a job entry to create an empty directory — while Nextflow creates the directory inside the task workdir automatically.

---

## Reference semantics & conformance

The Kernel defines a pure executable interpreter (`src/sophios/kernel/dynamics.py`) with zero external dependencies. Every back door is tested against this single oracle via Hypothesis property suites (`tests/properties/`):

- **Type soundness:** Well-typed workflows preserve types under evaluation and are invariant under metadata erasure and alpha-renaming.
- **One-way conformance (`door <= dynamics`):** Any workflow accepted and executed by the CWL or Nextflow door produces outputs agreeing with `dynamics.evaluate_workflow`, or refuses cleanly at Stage 3 with `E301`–`E303`.
