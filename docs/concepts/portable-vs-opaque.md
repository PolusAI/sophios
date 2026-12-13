# Portable vs. Opaque Tools

Sophios guarantees **native execution within each ecosystem** and **portable dual-target compilation** wherever semantics match:

- **Within one ecosystem (no opacity limitations):** Any imported Nextflow DSL2 or `nf-core` process/subworkflow mixed with other Nextflow steps, native `.wic`/Python tools, or declarative `.cwl` tools runs natively on `--target nextflow`. Any imported CWL tool or workflow mixed with other CWL steps, native tools, or declarative `.nf` processes runs natively on `--target cwl`.
- **Across ecosystems (exact lifting, zero silent approximation):** Declarative tools from `.cwl` or `.nf` lift into portable Kernel `ExecTask`/`ScriptTask` values that compile identically to **both** CWL and Nextflow. Engine-specific features (CWL JavaScript expressions, CWL workflows, `nf-core` Groovy closures and channel plumbing) stay typed `OpaqueTask(dialect)` nodes — preserved verbatim on their home target, and refused loudly with `E301` only if you cross-compile them to the opposite target or mix opposite-engine opaque tasks in one workflow.

```text
IMPORTED / AUTHORED STEP          STAGE 1 (IMPORTER)            --target cwl   --target nextflow
------------------------          ------------------            ------------   -----------------
Native 0.2.0 .wic / Tool     ──>  ExecTask / ScriptTask    ──>  YES            YES
Declarative .cwl CLT         ──>  ExecTask (portable)      ──>  YES            YES
Declarative .nf process      ──>  ExecTask / ScriptTask    ──>  YES            YES

.cwl with JS / Workflow      ──>  OpaqueTask('cwl')        ──>  YES (native)   E301 (cross)
.nf with Groovy / nf-core    ──>  OpaqueTask('nextflow')   ──>  E301 (cross)   YES (native)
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
- Non-shell scripts calling helper text files in `bin/` (shell processes calling text scripts in `bin/` are carried and lifted cleanly; compiled non-text binaries in `bin/` are rejected with `E103` — ship those inside the container image)

---

## Why `OpaqueTask` is still typed and composable

Even when a tool or subworkflow stays `OpaqueTask('cwl')` or `OpaqueTask('nextflow')`, **its input and output ports are still fully typed in the Kernel**:

- You still get Stage 2 static checking (`E201`–`E206`) across every edge entering and leaving the opaque step.
- You can wrap an opaque `nf-core` subworkflow with portable BioCWL tools, `each` loops, `when` guards, and exhaustive `match` dispatch — and compile the whole hybrid to Nextflow (`hybrid_nfcore_bam_qc.wic` in [Mixing CWL & Nextflow Ecosystems](../authoring/mixing-ecosystems.md)).
- Conversely, you can mix portable Nextflow processes with JS-heavy CWL tools and compile the whole hybrid to CWL.
- And if you ever ask the wrong target to compile an opaque step, `E301` tells you *which* step and *why* before a single file is written — and gives you the exact two options: target its native engine, or rewrite that one leaf tool in portable 0.2.0 `.wic` / `Tool(...)`.
