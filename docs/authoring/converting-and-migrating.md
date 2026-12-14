# Converting & Migrating

Sophios treats `.wic` and Python as two spellings of the same workflow, can import foreign `.cwl` and `.nf` tools into readable `.wic`, and continues to run legacy `0.0.1` `.wic` workflows while giving you a one-command upgrade path.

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
| `Workflow.from_wic(path_or_text, search_dirs=...)` | Current 0.2.0 `workflow:` `.wic` (file or string) | When you expect native 0.2.0 `.wic` and want `tool_registry` overlays |
| `Tool.from_wic(path_or_text)` | Current 0.2.0 `tool:` `.wic` (file or string) | Reading a native `.wic` tool |
| `Workflow.load(ref, search_dirs=...)` | 0.2.0 `.wic`, legacy 0.0.1 `.wic`, `.cwl` Workflow, `.nf` workflow | Loading any workflow regardless of format |
| `Tool.load(ref, search_dirs=...)` | 0.2.0 `.wic` tool, `.cwl` `CommandLineTool`, `.nf#PROCESS`, `std/` | Loading any tool regardless of format |

```python
from pathlib import Path
from sophios.api.python import Workflow

greeting = Workflow.from_wic("greeting.wic", search_dirs=[Path("../../cwl_adapters")])
compiled = greeting.compile()
```

---

## Importing `.cwl`, `.nf`, or legacy `.wic` via the CLI (`sophios import`)

Use `sophios import` to lift a portable CWL tool, a Nextflow process/workflow, or a legacy 0.0.1 `.wic` file into canonical 0.2.0 `.wic`:

```bash
# Print lifted 0.2.0 .wic to stdout
sophios import path/to/samtools_faidx.cwl

# Write to a file
sophios import path/to/hisat2_align_pe.nf#HISAT2_ALIGN -o hisat2_align.wic

# Upgrade a legacy 0.0.1 workflow with all inferred edges made explicit
sophios import docs/tutorials/multistep2.wic -o multistep2_v2.wic
```

If the source file uses an opaque engine-specific construct that 0.2.0 `.wic` cannot express losslessly (such as inline CWL JavaScript, a legacy `cwl_subinterpreter` real-time analysis, or Groovy channel closures), `sophios import` refuses cleanly with **`E301`** and names the exact feature rather than silently dropping semantics.

---

## Migrating from legacy `0.0.1` `.wic`

Sophios `v0.7.0` shipped the `0.0.1` `.wic` dialect, which relied on implicit edge inference (`wic:` blocks, `- id:` step lists, and automatic output-to-input matching). Sophios still reads and executes those files through the quarantined legacy door (`doors/legacy/`), so existing workflows keep working without forced rewrites.

### How to tell `0.0.1` and `0.2.0` apart

| Clue | Legacy `0.0.1` | Current `0.2.0` |
|---|---|---|
| Top-level header | No `workflow:` or `tool:` key; starts with `steps:` (often a list) | Starts with `workflow: <name>` or `tool: <name>` |
| Step connections | Implicitly inferred by CWL type/format/name (`wic:` block) | Explicit `!&` / `!*` lexical bindings **and** typed Stage-2a edge inference (`E208` notes/errors) |
| Subworkflow boundary | Auto-bubbles inner outputs across levels | Strict typed `inputs:` / `outputs:` interface (zero auto-bubbling) |

### Cross-version coexistence rule (`E207`)

A **0.2.0 workflow may call a legacy 0.0.1 workflow** as a step, so you can migrate incrementally from the top down (or bottom up). A **legacy 0.0.1 workflow may NOT call a 0.2.0 workflow** — attempting to do so fails with **`E207` (`version_direction`)** to keep legacy inference strictly quarantined.

### What `sophios import` does to a `0.0.1` workflow

When you run `sophios import old_workflow.wic -o new_workflow.wic`:

1. Sophios runs the legacy edge-inference engine once and freezes every inferred connection into explicit `!&` / `!*` bindings.
2. Each step gets an explicit, unique step name (for example `s1_touch`, `s2_append`) and an explicit `run:` target.
3. Every step output is exposed under `outputs:` so nothing is lost; prune any intermediate outputs you don't need afterwards.
4. Sophios's own property tests verify that lifting a legacy workflow and re-reading the generated `0.2.0` `.wic` produces the exact same Kernel workflow (`alpha_equiv`).

:::{admonition} Keeping real-time analyses in `0.0.1`
:class: note

Legacy `cwl_subinterpreter` real-time analysis declarations exist only in `0.0.1` `.wic` and run only under local `cwltool`. `sophios import` refuses such files with `E301` rather than silently dropping the real-time watcher; keep those files in `0.0.1` format.
:::
