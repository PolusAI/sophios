# Configuration (`sophios.toml`)

A Sophios project tells the compiler where to find its `.cwl`, `.wic`, and `.nf` tools and subworkflows through a single plain TOML file named **`sophios.toml`**. Nothing is written under your home directory — keeping configuration inside your project repository makes workflows portable across teammates and CI runners.

---

## Example `sophios.toml`

Place `sophios.toml` at the root of your project repository:

```toml
[search_paths_cwl]
global = ["tools/cwl", "../shared-adapters/cwl"]

[search_paths_wic]
global = ["workflows", "tools/wic", "modules/nf"]
```

Relative paths inside `sophios.toml` are resolved relative to the directory containing `sophios.toml` itself — never relative to whatever directory you happened to run `sophios` from.

---

## How Sophios discovers `sophios.toml`

When you run the CLI (or call `sophios.config.load_config(start)`):

1. Sophios walks **upward** from the workflow file's directory to the filesystem root, taking the first `sophios.toml` it finds.
2. If none is found above the workflow file, Sophios walks upward from the current working directory.
3. If no `sophios.toml` exists anywhere in those ancestors, Sophios falls back gracefully to empty search paths — tools beside the workflow file and built-in `std/` tools still resolve normally.

### Tool lookup order

When a `0.2.0` workflow contains `run: my_tool` or `run: samtools.cwl`:

1. Exact absolute path (if given).
2. Relative to the calling workflow's directory.
3. Each directory listed under `search_paths_wic.global` / `search_paths_cwl.global` in `sophios.toml` (plus any explicit `search_dirs` passed in Python).
4. Built-in standard tools (`touch`, `append`, `cat`, `echo`, `list_files`, `locate` in `sophios.std`).

:::{admonition} No hidden recursive directory walks in `0.2.0`
:class: note

Current `0.2.0` workflows check each listed search directory directly (no silent recursive traversal), so you always know which file a `run:` reference resolved to. Only legacy `0.0.1` workflows retain recursive directory indexing inside the quarantined legacy door.
:::

---

## Configuring search paths from Python

In Python, you rarely need `sophios.toml` at all — load built-in tools directly (`Tool.load("std/touch")`), load project files by `Path` (`Tool.load(TOOLS / "samtools.cwl")`), or pass `search_dirs=[...]` to `Workflow.from_wic(...)` / `Workflow.load(...)`:

```python
from pathlib import Path
from sophios.api.python import Workflow

wf = Workflow.from_wic(
    "workflows/qc.wic",
    search_dirs=[Path("tools/cwl"), Path("tools/wic")],
)
```

To reuse the project's `sophios.toml` from Python programmatically, call `sophios.config.load_config(Path("workflows/qc.wic"))`.

---

## Editor autocomplete & live validation (JSON Schema)

Sophios ships a single-source Draft-07 JSON Schema for `0.2.0` `.wic` files (`src/sophios/surface/schema.py`). Generate it into your project for VS Code (with the Red Hat YAML extension) or JetBrains IDEs:

```bash
sophios --generate_schemas
```

Point your editor's YAML schema association (`yaml.schemas` in `.vscode/settings.json`) at the generated schema for `*.wic` files to get live key completion, required-field hints, and typo squiggles as you type.

---

## Schema reference (auto-generated from `sophios.config`)

<!-- config-schema-table -->
