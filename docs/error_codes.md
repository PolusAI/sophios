# Error codes

What does a code in a Sophios message mean, and what do I change? This page is
the catalog, one row per code; `sophios --explain <code>` prints the same row.

Every problem Sophios reports carries one of 23 stage-indexed codes (`E101` to
`E504`), paired with a stable slug (`bad_yaml`, `type_mismatch`, `target_limit`,
`missing_path`, `step_failed`, ...). A diagnostic reads
`file:line:col: error [E203] message Fix: ...` (or single-line JSON under
`--diagnostics json`). A `note` reports an inference or lowering choice Sophios
made and stops nothing.

The first digit names the stage:

- `E1xx` (`syntax`): YAML parsing, `.wic` schema, foreign `.cwl`/`.nf` parsing, or missing source files;
- `E2xx` (`static`): unbound or duplicate names, type mismatches, missing inputs, non-exhaustive `match`, predicates, version import direction, or edge inference (`E208`);
- `E3xx` (`target`): opaque foreign tasks across targets (`E301`), reserved constructs (`E302`), or target capability limits (`E303`);
- `E4xx` (`preflight`): missing/unwritable paths, missing runners or container engines, unmet execution policy, or unsupported `(target, runner)` pairs;
- `E5xx` (`run`): failing workflow steps, runner failures, remote site/SSH errors, or dynamic `unbox` evaluation checks.

[Checks and errors](checks-and-errors.md) explains when each stage runs and how
diagnostics are formatted. In a checkout the rows live in
`src/sophios/diagnostics.py`; the site builds the table from it.

<!-- error-code-table -->

## Pinning an inference choice

An `E208` note reports an inferred edge when more than one upstream output is
compatible, and an `E208` error stops compilation when two inputs of one step
would read the same upstream output or when `--inference_strict` is enabled. To
settle an edge explicitly, bind the output with `!&` and reference it with `!*`
in `.wic` (or pass `step.outputs.<port>` in Python). A written edge is not
inferred, so its `E208` diagnostic disappears. [Edge inference](edge-inference.md)
walks through each case.
