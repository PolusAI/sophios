# Agent Guide for Sophios

Short repository guardrails for automated coding agents. Start from the authoritative docs rather than duplicating them:

- Normative semantics & 4-gate Steele rubric: `design_docs/kernel_spec.md`
- 10-layer architecture & compiler stages: `docs/dev/architecture.md`
- Environment setup, lint gates, and PR conventions: `docs/dev/contributing.md`

---

## Architectural Invariants

1. **Kernel purity:** Anything added to `src/sophios/kernel/` must pass all 4 Steele gates in `design_docs/kernel_spec.md` §1 (graph necessity, cross-family orthogonality, irreducibility, target-independent meaning). Zero runner, door, OS, or Python-specific leaks.
2. **Shared conventions:** Cross-door or surface/door conventions belong in `src/sophios/conventions.py` (never `kernel/`). Peer doors (`doors/cwl/`, `doors/nextflow/`) must never import each other.
3. **Runner isolation:** Runner-specific flags, state preparation, and lifecycle hooks belong on `Backend` subclasses in `src/sophios/runtime/backends.py`, not as `if runner.name == ...` branches in runner-neutral `src/sophios/runtime/local.py`.
4. **No gate weakening:** Never add `lint-imports` exceptions, unreasoned `# type: ignore` comments, or weakened/skipped tests to make CI pass.
5. **Compatibility & honesty:** Keep public readers compatible with what the previous release wrote. When a target cannot natively enforce a construct, emit an explicit diagnostic (`E301`–`E303` or `E401`–`E404`) rather than silently dropping it or crashing later at runtime.

---

## Execution Matrix

Whenever a change touches compilation, flags, environment/credentials, staging, or lifecycle, verify every affected cell—and re-verify after any refactor:

- **Runners:** `cwltool` · `toil-cwl-runner` · `nextflow`
- **Modes:** live (`run` / `start`) · `script_only` (`run.sh`) · `check` · CLI (`sophios run`) · remote sites (`Machine` / `Slurm` `job.sh`) · `compute` · `watch`
- **Task kinds:** portable (`ExecTask`, `ScriptTask`, `CodeTask` / `@task`) · foreign `OpaqueTask` · nested sub-workflows & `each` scatters

---

## Built-In Test Harnesses

Use the repository's existing execution harnesses instead of mocking around high-level entrypoints:

- **Door conformance oracle:** `tests/properties/doors/conformance.py` (`door <= kernel.dynamics`)
- **Sites & fake Slurm:** `tests/core/fake_slurm.py`, `tests/core/runtime/test_sites_unit.py`, `tests/core/runtime/test_sites.py`
- **Compute service (slurm-driver under fake Slurm):** `tests/core/runtime/test_compute_service.py`
- **Backend CLI & lifecycle:** `tests/core/runtime/test_backends.py`

---

## Pre-PR Falsification Pass

Before opening or updating a PR (and again after any structural refactor), run one focused adversarial pass trying to break your own diff:

1. **Hostile target grammar:** Execute every newly emitted target construct (directives, labels, expressions, CLI flags) on the real runner with hostile inputs—hyphens, leading/trailing underscores, spaces, quotes, empty values, and name collisions.
2. **State, reruns, and concurrency:** For any path that writes, overwrites, or deletes state (`jobStore_*`, `work/`, temp/cache dirs, `run.sh`), test both crash-then-rerun and two concurrent runs sharing one `basepath`.
3. **Base-behavior regression:** For every newly validated, emitted, or mutated path, verify that workflows that compiled, ran, or failed safely on `master` do not regress.
4. **Doc-to-code audit:** Treat every claim added to docs or the PR description as a falsifiable hypothesis and test it literally against the code and real runners.
5. **CI gates:** Run `mypy`, `lint-imports`, `autopep8 --exit-code --recursive --diff --max-line-length 120 examples/ src/ tests/`, `make -C docs html` (when docs changed), and the relevant `pytest` suites (including `-m nextflow` and real `cwltool`/`toil-cwl-runner` runs where touched).
