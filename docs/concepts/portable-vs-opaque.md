# Portable vs. Opaque Tools

When a compiler supports multiple target engines (CWL and Nextflow), there are two ways to handle engine-specific features like CWL JavaScript expressions or `nf-core` Groovy closures:

1. **The fragile approach:** Attempt best-effort regex/AST transpilation from JavaScript to Groovy (or Groovy to JavaScript), silently producing subtly wrong pipelines on edge cases.
2. **Sophios's approach:** Lift everything with exact target-independent semantics into the **portable Kernel**, keep everything engine-specific as a typed **`OpaqueTask(dialect)`**, and fail loudly at compile time (`E301`) if you try to lower an opaque task to a foreign target.

```text
  FOREIGN FILE                      STAGE 1 (IMPORTER)               STAGE 3 (BACK DOOR)
  ------------                      ------------------               -------------------
  Declarative .cwl CLT     ───>  ExecTask (portable)     ───>  CWL: YES   | Nextflow: YES
  Declarative .nf process  ───>  ExecTask / ScriptTask   ───>  CWL: YES   | Nextflow: YES
  Native 0.2.0 .wic / Tool ───>  ExecTask / ScriptTask   ───>  CWL: YES   | Nextflow: YES

  .cwl with JS / Workflow  ───>  OpaqueTask('cwl')       ───>  CWL: YES   | Nextflow: E301
  .nf with Groovy / nf-core───>  OpaqueTask('nextflow')  ───>  CWL: E301  | Nextflow: YES
```

---

## What lifts into a portable Kernel task?

### From CWL (`src/sophios/doors/cwl/importer.py`)

A CWL v1.0 / v1.1 / v1.2 `CommandLineTool` lifts to a portable **`ExecTask`** when it uses declarative CWL features:

- `baseCommand`, `arguments`, `inputs`, `outputs`, `stdin`, `stdout`, `stderr`
- Declarative `inputBinding` (`position`, `prefix`, `separate`, `shellQuote`, and plain `$(inputs.x)` / `$(runtime.cores)` / `.basename` / `.nameroot` / `.nameext` parameter references)
- Declarative `outputBinding` (`glob`)
- Standard requirements/hints: `DockerRequirement`, `ResourceRequirement`, `EnvVarRequirement`, `InitialWorkDirRequirement`, `NetworkAccess`, `ToolTimeLimit`, `cwltool:CUDARequirement`
- Standard types, `format` (including EDAM IRIs), and `secondaryFiles` (companions)

It stays **`OpaqueTask('cwl')`** if it uses:
- Arbitrary JavaScript expressions (`$(...)` with computation or `${ ... }` function bodies)
- `ShellCommandRequirement` with unquoted shell pipelines
- `outputEval` JavaScript transforms
- A CWL `Workflow` document (imported as an opaque subworkflow callable on the CWL target)

### From Nextflow (`src/sophios/doors/nextflow/importer.py`)

A Nextflow DSL2 (v1 or typed v2) process lifts to a portable **`ScriptTask` / `ExecTask`** when it has:

- Typed or cleanly inferred `val` / `path` / `env` / `stdout` inputs and outputs
- Plain shell/script body without arbitrary Groovy interpolation closures
- Standard directives (`container`, `cpus`, `memory`, `time`, `accelerator`)

It stays **`OpaqueTask('nextflow')`** when it uses:
- Groovy `task.ext.args` / `task.ext.prefix` / Groovy expressions inside the process block (typical of `nf-core/modules`)
- Brace-glob output patterns (such as `*.{bam,bai}`)
- `nf-core` subworkflows with complex channel operators (`branch`, `mix`, `join`, `map` closures)
- Helper executables in `bin/` that depend on Nextflow module bundling

---

## Why `OpaqueTask` is still typed and composable

Even when a tool or subworkflow stays `OpaqueTask('cwl')` or `OpaqueTask('nextflow')`, **its input and output ports are still fully typed in the Kernel**:

- You still get Stage 2 static checking (`E201`–`E206`) across every edge entering and leaving the opaque step.
- You can wrap an opaque `nf-core` subworkflow with portable BioCWL tools, `each` loops, `when` guards, and exhaustive `match` dispatch — and compile the whole hybrid to Nextflow (`hybrid_nfcore_bam_qc.wic` in [Mixing CWL & Nextflow Ecosystems](../authoring/mixing-ecosystems.md)).
- Conversely, you can mix portable Nextflow processes with JS-heavy CWL tools and compile the whole hybrid to CWL.
- And if you ever ask the wrong target to compile an opaque step, `E301` tells you *which* step and *why* before a single file is written — and gives you the exact two options: target its native engine, or rewrite that one leaf tool in portable 0.2.0 `.wic` / `Tool(...)`.
