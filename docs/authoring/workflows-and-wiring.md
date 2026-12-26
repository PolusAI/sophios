# Workflows, Steps & Wiring

A Sophios workflow is a statically checked, lexically scoped dataflow graph: every input has a declared type, every step runs a tool or subworkflow, and step connections can be written explicitly or inferred automatically from their types and formats at construction time.

---

## Workflow inputs and defaults

Declare workflow-level parameters in `inputs:` (or `Inputs(...)` in Python). Inputs without a default are required at runtime; inputs with `= value` (or `default=value`) can be overridden when you run the workflow.

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} ../cookbook/greeting_input.py
:language: python
:caption: docs/cookbook/greeting_input.py
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} ../cookbook/greeting_input.wic
:language: yaml
:caption: docs/cookbook/greeting_input.wic
```

:::
::::

### Automatic edge inference (`.wic` and Python)

When a step leaves a required input unbound, Sophios can wire it automatically from lexical scope (loop items, then preceding steps newest-first, then workflow `inputs:`):

- **Format-set lattice & rich types first:** `File(f1 | f2)` defines a format-set refinement lattice (`File(A) <: File(B)` iff every format in `A` refines some format in `B`, plus matching `enc` and a companion superset). Rich types (`File(fmt, ...)`, `Dir(fmt)`, `Record`, `Enum`, `Sum`, `List`) outrank untyped `File`/`Dir`, widened `Int -> Float`, or `T -> Opt(T)` matches. An untyped `File` never satisfies a formatted `File(...)` sink.
- **State-advancement shadowing:** When a step reads an upstream output `(A, p)` of type `T` and produces an output advancing `T`, `(A, p)` becomes superseded so downstream steps bind cleanly to the live frontier output without false `E208` ambiguity. Cross-type reads (`B(T) -> U` where `U` does not advance `T`, such as reading a topology to emit a run-input `.tpr`) leave `(A, p)` live.
- **Scoped pipelines (`Step.pipe` / `pipe:`):** Group sequential `Step`s into a nested subworkflow scope so intermediate outputs stay private and never pollute outer inference. Tools never run directly—every element inside `pipe` is a named `Step` (`run:` in `.wic`).
- **Exact sibling tie-breaking, bare scalars & duplicate-sink guard:** Within the winning producer, an exact port-name match settles rich sibling ties silently while untyped `File`/`Dir` siblings keep `E208` notes. Bare scalars (`Int`, `Float`, `Bool`, `String`) wire silently on exact name and as a last resort with an **`E208`** note when names differ. Two inputs of one step can never share an inferred untyped output (**`E208`** error).
- **Depth-1 converters:** Pass `converters=[conv_tool]` on `Workflow(...)`, `converters: [...]` in `.wic`, or `[inference].converters` in `sophios.toml` to synthesize a single-hop converter step when formats differ.
- **Inspect or freeze:** Disable with `infer=False` (`--infer off`), promote `E208` notes to hard errors with `strict_inference=True` (`--infer strict`), inspect notes via `wf.notes`, or freeze every inferred edge and synthesized converter into explicit `.wic` with `wf.write(explicit=True)`.

```python
# Typed steps wire automatically; Step.pipe keeps intermediate outputs private:
prep = Step.pipe(
    "prep",
    [Step("select", select_tool), Step("to_pdbqt", convert_tool)],
)
wf = Workflow(
    "pipeline",
    steps=[prep, Step("dock", dock_tool)],
    strict_inference=True,
)
explicit_wic = wf.write(explicit=True)  # freeze inferred edges into !& / !*
```

### Automatic interface derivation in Python

In Python, `inputs=` and `outputs=` on `Workflow(...)` are optional:

- If you omit `inputs=`, Sophios first infers edges between `steps` (when `infer=True`), then collects every referenced `Inputs` handle plus any required port *still* left unbound on a step (promoting it to a workflow input of the same name; clashes fail with **`E202`**).
- If you omit `outputs=`, every step output that no downstream step consumes becomes a workflow output under its port name (refusing with **`E202`** if two unread outputs collide).

When you serialize a Python workflow with `.write()`, derived inputs and outputs are always written out explicitly (and `.write(explicit=True)` materializes inferred edges too).

---

## Connecting steps: fan-out and fan-in

In `.wic`, `!& name` binds a step output to a variable in lexical scope, and `!* name` passes that variable into any later step or into `outputs:`. In Python, `step.<port>` (or `step["<port>"]`) gives you a zero-string typed handle directly, and a single-output step can be passed bare (`Step("b", use).bind(x=a)`). When a step's still-unbound input ports exactly match a workflow's `Inputs` table (including ports with defaults), `.bind(wf_in)` wires all of them at once.

:::{admonition} Ports colliding with `Step` attributes
:class: warning

If a tool or subworkflow has an output port named like a `Step` attribute or method (`name`, `bind`, `each`, `when`, `match`, `join`, `pipe`, …), access it with `step["<port>"]`. In particular, `step.name` is the step's string identifier, so `.bind(s=a.name)` passes the literal string `"a"` instead of port `name` — write `.bind(s=a["name"])`.
:::

Because a single bound output can be read by multiple downstream steps, branching (fan-out) and joining (fan-in) require no special syntax:

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} ../cookbook/greeting_graph.py
:language: python
:caption: docs/cookbook/greeting_graph.py
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} ../cookbook/greeting_graph.wic
:language: yaml
:caption: docs/cookbook/greeting_graph.wic
```

:::
::::

### Why cycles are impossible

In `.wic`, steps are elaborated top-to-bottom as a lexical `let`-telescope: step `B` may only reference `!&` bindings introduced by steps **above** it. In Python, step `B` can only pass `A.<port>` after `A` has already been constructed. Trying to read an undefined or forward name fails immediately with **`E201` (`unbound_name`)** — dependency cycles cannot even be constructed.

---

## Reusing one tool in multiple steps

A tool is just a reusable specification; step names distinguish each invocation. Two steps in the same workflow can run the exact same tool with different bindings:

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} ../cookbook/two_lines.py
:language: python
:caption: docs/cookbook/two_lines.py
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} ../cookbook/two_lines.wic
:language: yaml
:caption: docs/cookbook/two_lines.wic
```

:::
::::

Step names must be unique within a workflow (`E202` on duplicate). To give a step a human-friendly label in `draw()` diagrams without changing its identifier, set `title: "Append second line"` (or `Step("second", ..., title="Append second line")`).

---

## Feeding multiple outputs into one list input

When a tool expects `List(T)` (for example `concat.cwl` taking a list of files), construct the list inline from multiple upstream outputs — Sophios checks that every element matches `T`:

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} ../cookbook/record.py
:language: python
:caption: docs/cookbook/record.py
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} ../cookbook/record.wic
:language: yaml
:caption: docs/cookbook/record.wic
```

:::
::::

---

## Ordering without dataflow (`after`)

Sometimes step `B` must wait for step `A` even though `B` does not read any output port from `A` (for example, `A` performs a validation or side-effect check that produces zero outputs). Declare an ordering-only dependency with `after`:

::::{tab-set}
:::{tab-item} Python
:sync: python

```python
verify = Step("verify", check_tool).bind(data=wf_in.raw_dir)
train = Step("train", train_tool, after=[verify]).bind(data=wf_in.raw_dir)
```

:::
:::{tab-item} .wic
:sync: wic

```yaml
steps:
  verify:
    run: check_tool
    in:
      data: !* raw_dir
  train:
    run: train_tool
    after: [verify]
    in:
      data: !* raw_dir
```

:::
::::

In Graphviz drawings, `after` edges render as dashed blue arrows. Both the CWL and Nextflow targets lower `after` into a real execution barrier so `train` never starts unless `verify` succeeds.

---

## Subworkflows: using a workflow as a step

Any workflow — whether written in Python, `.wic`, `.cwl`, or `.nf` — can be invoked as a step inside a larger workflow. From the caller's perspective, a subworkflow looks identical to a `Tool`: its `inputs:` become the step's input ports, and its `outputs:` become the step's output ports.

::::{tab-set}
:::{tab-item} Python
:sync: python

```{literalinclude} ../cookbook/nested.py
:language: python
:caption: docs/cookbook/nested.py
```

:::
:::{tab-item} .wic
:sync: wic

```{literalinclude} ../cookbook/nested.wic
:language: yaml
:caption: docs/cookbook/nested.wic
```

The called subworkflow `make_greeting.wic` sits beside it:

```{literalinclude} ../cookbook/make_greeting.wic
:language: yaml
:caption: docs/cookbook/make_greeting.wic
```

:::
::::

### How `run:` resolves targets

When a step names a target (for example `run: make_greeting` or `run: touch.cwl` or `run: tools.nf#ALIGN`):

1. **Extension decides the door:** `.cwl` goes to the CWL importer; `.nf` (with optional `#PROCESS` or `#WORKFLOW` fragment) goes to the Nextflow importer; `.wic` or a bare stem without an extension looks for `<stem>.wic`.
2. **Search order:** First beside the calling workflow file, then the directories configured under `search_paths_wic.global` / `search_paths_cwl.global` in the nearest `sophios.toml`, then any explicit `search_dirs` passed in Python, and finally Sophios's built-in standard tools (`touch`, `append`, `cat`, `echo`, `list_files`, `locate` in `std/`).
3. **Cycle guard:** If workflow `A` calls `B` which calls `A` (directly or transitively), `CompositeResolver` catches the cycle at Stage 1 and fails with **`E102`**.

---

## Common wiring errors

| Code | What happened | How to fix it |
|---|---|---|
| `E104` | Referenced tool or subworkflow file was not found | Check the relative path or add its folder to `sophios.toml` / `search_dirs` |
| `E201` | Referenced `!&` name or port does not exist in scope | Ensure the producer step appears *above* the consumer and spelling matches |
| `E202` | Duplicate step name, duplicate binder, or ambiguous derived input/output | Rename the step/binder or pass explicit `inputs=` / `outputs=` |
| `E203` | Connected output type does not match the consumer's input type | Inspect both port types (for example `Opt(File)` vs. `File`) |
| `E204` | Required input port on a step was omitted | Bind the port in `in:` / `.bind(...)` |
