# Error Codes (`E101`–`E504`)

Every problem Sophios reports carries one of **23 stage-indexed diagnostic codes**. The first digit identifies the exact stage where the problem occurred:

- **`E1xx` (`syntax`)** — YAML parsing, `.wic` schema, foreign `.cwl`/`.nf` parsing, missing files.
- **`E2xx` (`static`)** — Lexical scope, duplicates, type mismatches, missing inputs, non-exhaustive `match`, predicates, version direction.
- **`E3xx` (`target`)** — Target-specific refusals (`OpaqueTask` on foreign target, reserved constructs, target limits).
- **`E4xx` (`preflight`)** — Local or remote machine readiness (paths, runners, Docker/Singularity, Slurm placement, policies).
- **`E5xx` (`run`)** — Execution-time failures (step exit code, runner failure, SSH/site error, dynamic `unbox` violation).

Inspect any code from the terminal with `sophios --explain <CODE>`, or emit structured JSON with `--diagnostics json`.

---

## Complete catalog (auto-generated from `sophios.diagnostics`)

<!-- error-code-table -->
