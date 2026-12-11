# Coding standards

This page is for developers. After it you will know what the checks ask of
a change to Sophios, and how to run them before you push. Four checks run
in CI over `src/`, `examples/`, `tests/` and `docs/cookbook/`: mypy,
lint-imports, autopep8 and pytest, set up in `pyproject.toml`.
[The developer guide](devguide.md) shows how to set up a machine to run
them.

## Types

Every function is annotated, and mypy runs with `disallow_untyped_defs`,
`disallow_incomplete_defs`, `check_untyped_defs`, `warn_return_any`,
`warn_redundant_casts` and `warn_unused_ignores`; the pydantic plugin is
loaded. Third-party packages without stubs are listed under
`[[tool.mypy.overrides]]` with `ignore_missing_imports`. The paths are
`files` in `[tool.mypy]`, so a bare `mypy` checks what CI checks:

```bash
mypy
```

Prefer explicit types at a public boundary. A `# type: ignore` needs a reason
the reader can check, and an unused one fails the build.

## Style

autopep8 checks formatting at a line length of 120:

```bash
autopep8 --exit-code --recursive --diff --max-line-length 120 examples/ src/ tests/
```

Docstrings say what a function is responsible for, what its arguments mean
and what the caller gets back, in Google style; types are in the signature
and not repeated in the docstring. A comment explains a decision, not the
line below it.

## Import boundaries

`lint-imports` checks the four rules of `[tool.importlinter]` in
`pyproject.toml`, which [Architecture](architecture.md#layers) lists:

- every module of `sophios` sits in one layer of a single stack, from the
  entry points (`contrib`, `main`) down to `kernel`; a module imports only
  from the layers below its own, and modules that share a layer never import
  each other;
- `kernel` and `diagnostics` import only a few standard-library modules;
- the three doors (`cwl`, `nextflow`, `legacy`) never import one another;
- the core never imports `sophios.contrib`; contrib may import the core.

A change that needs to cross one of these lines is a design change, not a
lint exception.

## Shell and spelling

`shellcheck -e SC1017` runs over the shell scripts in CI, and the
pre-commit hooks run codespell, with `codespellwords.txt` as its list of
words to allow.

## Tests

A behaviour change comes with a test through a public entry point: the
command line, `Workflow`, `Step`, `Tool`, or `driver.compile_workflow`. A
test that pins existing behaviour should fail under a plausible mutation of
it. Markers are declared in `pyproject.toml`; a test
that pulls images or runs a container is marked so that the quick lanes skip
it. A new error code goes in `Code` and `_CODE_EXPLANATIONS`
(`src/sophios/diagnostics.py`), with a test that makes Sophios report it.

## Before pushing

```bash
mypy
lint-imports
autopep8 --exit-code --recursive --diff --max-line-length 120 examples/ src/ tests/
pytest -m fast
sphinx-build -W --keep-going -b html docs docs/_build/html   # when docs/ changed
```

The pre-commit hooks installed by `pre-commit install` run the formatting
and type checks on each commit. The mypy hook runs the `mypy` of the active
environment over the `files` in `[tool.mypy]`, as CI does, so commit with the
development environment activated.
