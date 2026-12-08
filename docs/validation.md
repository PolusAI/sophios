# Validation and testing

What does Sophios validate, at which layer, and how is the compiler itself
tested? This page is for people who change Sophios. Each layer answers one
question about one artifact, and the test suite holds the compiler to the
promises the user pages make.

## The layers

| Layer | Artifact | Question | Where |
|---|---|---|---|
| Parser & schema | a `.wic` file | is it well-formed YAML matching the `.wic` schema? | `sophios.surface.wic` (`0.2.0`) and `sophios.doors.legacy` (`0.0.1`); stage-1 codes `E101`–`E104` |
| Elaborator & kernel statics | the surface AST and referenced tools | does every port, step, binder, predicate, and type check cleanly? | `sophios.surface.elaborate` and `sophios.kernel.statics.check_workflow`; stage-2 codes `E201`–`E208` |
| Target lowering | a checked `abt.Workflow` | can the chosen target (`cwl` or `nextflow`) represent every step and type? | `sophios.doors.cwl.emit` and `sophios.doors.nextflow.emit`; stage-3 codes `E301`–`E303` |
| Tool builder | a `CommandLineTool` document | is it a valid CWL v1.2 tool? | `CommandLineTool.validate()` and `write_cwl(validate=True)`, which load it with cwltool; `--validate_plugins` runs the compiler's check on every tool on the search paths |
| Editor schema | a `.wic` file in an editor | is its shape right? | `sophios --generate_schemas`, a JSON Schema generated from the AST |
| Pre-flight | this machine | can it run the compiled CWL? | `sophios.runtime.preflight`, before every local run |
| Runner | the compiled CWL | does the runner accept it? | cwltool or Toil, when the document is loaded |

The parser and the compiler report with `wic0NN` codes and positions; the
pre-flight with `wic0NN` codes of kind `machine`; the tool builder raises
`ToolBuilderValidationError` naming the field. The editor schema is an
over-approximation on purpose: JSON has no YAML tags and passthrough CWL is
open, so it describes the desugared projection, closes only the `wic:` block,
and admits everything else. It says nothing about which tools exist here;
that is the compiler's question.

## The Python API's own checks

`Step` and `Workflow` check a call as it is made: a value an input cannot
take, a link to a step outside the workflow or later in it, a scatter over an
input that is not array-valued, a `when` that is not an expression. These are
`api0NN` codes or the usual built-in exceptions, raised at the script line.
Required inputs may be left unbound, since inference fills them when the
workflow is compiled.

## The test suite

`tests/core/` holds the compiler's tests, `tests/contrib/` the contrib
surfaces'. The markers are declared in `pyproject.toml`; `pytest -m fast` is the quick local check.

Three kinds of test carry the promises the documentation makes:

- **Pairs.** `tests/core/test_cookbook.py` compiles every `docs/cookbook/`
  pair through both doors and requires the same CWL, job file and notes.
- **The corpus.** Every `.wic` reachable from `search_paths_wic`, which in
  CI includes `docs/tutorials/`, `docs/cookbook/` and the external workflow
  repositories, is compiled. Every push also runs them, except those the
  directory's `config_ci.json` lists as `fragments` (they read an input or
  edge a parent supplies) or `intensive` (the weekly lane runs those);
  those named `run_partial_failures` run with `--partial_failure_enable`. `tests/core/test_examples.py` drives it.
- **The catalog.** `docs/error_codes.md` is built from `CATALOG` in `src/sophios/diagnostics.py`, and
  `sophios --explain` prints the same catalog entries directly; every `Code` (`E101`–`E504`) carries a
  summary, stage, and explanation tested by the kernel, surface, door, and driver suites.

## Property-Based Testing

Sophios generates well-typed synthetic Kernel and `0.2.0` surface workflows
(`tests/kernel/strategies.py`, `tests/surface/strategies.py`, with Hypothesis)
and checks algebraic and operational laws across the stack:

- `parse_yaml` and `render_yaml` round-trip, and elaborated `.wic` and Python
  SDK workflows agree up to `alpha_equiv` (`sophios.kernel.equiv`);
- `statics.check_workflow` and `dynamics.evaluate_workflow` satisfy progress,
  preservation, and substitution invariants (`tests/kernel/test_kernel.py`);
- emitted CWL v1.2 and Nextflow DSL2 bundles carry zero proprietary keys, pass
  `cwltool --validate` / Nextflow execution, and conform to `dynamics.evaluate_workflow`
  (`tests/doors/`).

Every property's example budget goes through `tests/core/budgets.py`.
`SOPHIOS_PROPERTY_SCALE` multiplies all of them; the weekly property lane
runs the hermetic suite at twenty times its usual depth with a fresh seed.
