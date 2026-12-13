# Concepts

Read these three chapters once to build a rock-solid mental model of how Sophios thinks. Once you understand the neutral Kernel, the strict type system, and the portable-vs-opaque door boundary, every error message (`E101`–`E504`) and target behavior becomes completely predictable.

- **[Architecture & Mental Model](architecture-and-model.md)** — How one small, typed neutral Kernel decouples authoring surfaces from execution engines, why dependency cycles are structurally impossible, and the four rules that govern every Sophios workflow.
- **[The Type System](type-system.md)** — Strict scalars, typed `File`/`Dir` contracts, closed `Record` products, closed `Sum` tagged unions (`Opt`, `Enum`, unions), dynamic `Any`/`box`/`unbox`, and exhaustiveness checking.
- **[Portable vs. Opaque Tools](portable-vs-opaque.md)** — How the CWL, Nextflow, and Legacy doors work, what lifts into portable Kernel tasks, what stays `OpaqueTask`, and why `E301` is a safety net rather than a surprise.

```{toctree}
:maxdepth: 1

architecture-and-model
type-system
portable-vs-opaque
```
