# Contributing Guide

Everything you need to set up a development checkout, run the test and lint gates, build documentation, and open a clean pull request.

---

## 1. Set up a development environment

Clone the repository and create the `sophios_dev` Conda environment (Docker is optional — only needed if you run container integration tests marked `-m docker`):

```bash
git clone https://github.com/PolusAI/sophios.git
cd sophios
conda env create -n sophios_dev -f install/system_deps.yml
conda activate sophios_dev
python -m pip install -e ".[all_except_runner_src]"
pre-commit install
```

- `install/system_deps.yml` (`install/system_deps_windows.yml` on Windows) installs system dependencies `pip` cannot manage (Node.js, Graphviz, Java/Nextflow where needed).
- `".[all_except_runner_src]"` installs all test, lint, docs, plotting, and type-stub extras matching CI.
- Update an existing environment with `conda env update -n sophios_dev -f install/system_deps.yml --prune`.

Verify the editable install resolves to your checkout:

```bash
python -c "import sophios; print(sophios.__version__, sophios.__file__)"
sophios --help
```

The repository's own `sophios.toml` configures `docs/cookbook/`, `docs/tutorials/`, and `examples/workflows/` automatically (built-in `std/` tools need no search path) — nothing is written under your home directory.

---

## 2. Running tests

```bash
# Fast core unit, kernel, surface, and API tests (no container pulls)
pytest tests/core -m fast -q -x -n auto

# Property-based soundness, round-trip, and door laws
pytest tests/properties -m "not docker" -q

# Cookbook (Python <-> .wic) equivalence + README snippet sync + CWL validation
pytest tests/core/wic/test_cookbook.py tests/core/wic/test_cookbook_compile.py

# Parallel non-serial suite / serial-only tests
pytest -m "not serial" -n auto
pytest -m serial
```

### Pytest markers (`pyproject.toml`)

| Marker | Meaning |
|---|---|
| `fast` | Quick unit/property/compile tests with no container pulls |
| `slow` | Longer end-to-end tests |
| `serial` | Cannot run under `pytest-xdist` (`-n auto`) |
| `docker` | Requires a running Docker daemon |
| `nextflow` | Invokes the installed `nextflow` binary |
| `cwl_corpus`, `nextflow_corpus` | Runs full external corpus workflows (`mm-workflows`, `image-workflows`) |
| `needs_cwltool` | Invokes `cwltool` (POSIX only) |
| `contrib` | Exercises optional `sophios[contrib]` surfaces (REST, ICT) |

Property example counts are centralized in `tests/core/budgets.py`; set `SOPHIOS_PROPERTY_SCALE=20` to run deep fuzzing locally.

---

## 3. Code quality & style checks

CI enforces these gates across `src/`, `examples/`, `tests/`, and `docs/cookbook/`:

```bash
mypy
lint-imports
autopep8 --exit-code --recursive --diff \
  --max-line-length 120 examples/ src/ tests/
shellcheck -e SC1017 $(find . -name "*.sh")
```

### Coding & docstring conventions

- **Strict typing:** Every function is fully annotated (`disallow_untyped_defs`, `warn_return_any`, `warn_unused_ignores` in `pyproject.toml`). Never add `# type: ignore` without an explanation.
- **Formatting:** Line length 120, checked by `autopep8`.
- **Docstrings:**
  - **Public API & developer extension boundaries** (`api/python/`, `runners/`, `diagnostics.py`, `sites/`, `compute.py`, `driver/`, `doors/protocols.py`) carry **Google-style docstrings** with `Args:`, `Returns:`, `Raises:`, and `Attributes:` (do not repeat type annotations already in the signature — `sphinx-autodoc-typehints` inserts them automatically).
  - **Internal helpers** keep crisp 1–3 line docstrings.
- **Import boundaries:** Never add a `lint-imports` exception to bypass a layer rule — crossing a layer boundary is an architectural decision ([Architecture](architecture.md#enforced-10-layer-dependency-stack)).
- **New diagnostic codes:** Add any new code to `Code` and `_CODE_EXPLANATIONS` in `src/sophios/diagnostics.py`, with a test that triggers it; [Error Codes](../reference/error-codes.md) updates automatically.

---

## 4. Building documentation

```bash
cd docs && make html       # Strict build: sphinx-build -W (warnings are errors)
cd docs && make pdf        # Optional single-HTML -> headless Chrome PDF
```

Docs are MyST Markdown (`.md`) plus split API reference pages (`.rst`). Four reference tables are generated automatically from source code by `docs/conf.py` (`cli.py`, `diagnostics.py`, `surface/schema.py`, `config.py`), and every cookbook pair is checked by `test_cookbook.py`.

---

## 5. Git & pull request conventions

- **Branch naming:** `feat/<topic>`, `fix/<topic>`, `refactor/<topic>`, `docs/<topic>`.
- **Commits:** [Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`, `refactor:`, `docs:`, `test:`, `build:`, `ci:`), concise ~50-char subjects, 1–3 line bodies explaining *why*. Keep PRs focused (one logical change per PR, <= 7 logical commits).
- **Pull requests:** Target `master`. State **What** (1–3 bullets) and **Why** (1 line); justify any deletions. Ensure `mypy`, `lint-imports`, `autopep8`, scoped `pytest`, and `make -C docs html` (when docs changed) pass before requesting review.
