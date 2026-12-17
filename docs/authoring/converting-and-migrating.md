# Converting & Migrating

Sophios treats `.wic` and Python as two spellings of the same workflow and can import foreign `.cwl` and `.nf` tools into readable `0.2.0` `.wic`.

---

## Python ↔ `.wic` round-tripping

### Export a Python workflow or tool to `.wic`

Call `.write()` on any `Workflow` or `Tool` (pass a file path to write directly to disk, or omit it to get the UTF-8 `.wic` string):

```python
from greeting import workflow

workflow().write("greeting_out.wic")
```

How `.write()` handles steps and tools:

- Tools or subworkflows **built in Python** are serialized in full in place under `run:`.
- Tools or subworkflows **loaded from disk** (`Tool.load(...)`) stay as `run: <path>` references so you don't duplicate external definitions.
- Pass **`convert=True`** to convert and inline every loaded portable tool/subworkflow into `.wic` (raising `E301` if any step is an opaque foreign tool).
- Pass **`scaffold=True`** to emit an editable `.wic` stub wherever an opaque foreign tool cannot be converted losslessly.
- Any workflow inputs or outputs that Python derived automatically are written explicitly in the `.wic` file.

### Load `.wic`, `.cwl`, or `.nf` into Python

| Method | What it reads | When to use it |
|---|---|---|
| `Workflow.load(ref, search_dirs=..., tool_registry=..., text=...)` | 0.2.0 `.wic`, `.cwl` Workflow, `.nf` workflow, or inline `.wic` string | Loading any workflow regardless of format (with optional `tool_registry` overlays) |
| `Tool.load(ref, search_dirs=..., text=...)` | 0.2.0 `.wic` tool, `.cwl` `CommandLineTool`, `.nf#PROCESS`, `std/*`, inline `.wic` string, or CWL mapping | Loading any tool regardless of format |

```python
from pathlib import Path
from sophios.api.python import Workflow

greeting = Workflow.load("greeting.wic", search_dirs=[Path("tools")])
compiled = greeting.compile()
```

---

## Importing `.cwl` or `.nf` via the CLI (`sophios import`)

Use `sophios import` to lift a portable CWL tool or a Nextflow process/workflow into canonical 0.2.0 `.wic`:

```bash
# Print lifted 0.2.0 .wic to stdout
sophios import path/to/samtools_faidx.cwl

# Write to a file
sophios import path/to/hisat2_align_pe.nf#HISAT2_ALIGN -o hisat2_align.wic
```

If the source file uses an opaque engine-specific construct that 0.2.0 `.wic` cannot express losslessly (such as inline CWL JavaScript or Groovy channel closures), `sophios import` refuses cleanly with **`E301`** and names the exact feature rather than silently dropping semantics.

---

## Legacy `0.0.1` `.wic` removal

The `0.0.1` `.wic` dialect (top-level `steps:` lists, `wic:` blocks, and implicit untyped edge inference) was removed prior to `0.8.0` after 14/14 corpus cutover verification. All `.wic` files must declare a top-level `workflow: <name>` or `tool: <name>` header (older files fail cleanly with `E102`). Live observation uses `RunConfig.watch(Watch(...))` or `--watch <file.yml>` (see {ref}`Live observation <local-realtime>`).
