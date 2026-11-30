# Coding standards

What do the checks require of a change to Sophios? Four gates run in CI
over `src/`, `examples/`, `tests/` and `docs/cookbook/`: mypy, lint-imports,
autopep8 and pytest, configured in `pyproject.toml`. A change is expected to
pass them before it is pushed.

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

`lint-imports` checks the rules of `[tool.importlinter]` in
`pyproject.toml`, which [Architecture](architecture.md#layers) lists layer by
layer:

- every module of `sophios` sits in one layer of a single stack, from the
  entry points (`contrib`, `main`) down to `utils_yaml`; a module imports only
  from the layers below its own, and modules that share a layer never import
  each other;
- the core never imports `sophios.contrib`; contrib may import the core.
- `sophios.cwl.importer` reads into `sophios.lang` and imports nothing else
  of `sophios`;
- only `sophios.cwl` imports `cwl_utils`, `cwltool` and `schema_salad`.

A change that needs to cross one of these lines is a design change, not a
lint exception. Three modules outside `sophios.cwl` are named exceptions:
the `CommandLineTool` builder (`api/python/tool_builder.py` and
`_tool_builder_specs.py`), which writes CWL with the standard's classes, and
`runtime/local.py`, which starts `cwltool` as the runner. One more import is
ignored until `lang.predicates` replaces the subset: `lang/subset.py`'s of
`cwl_utils`' expression scanner.

## Shell and spelling

`shellcheck -e SC1017` runs over the shell scripts, and codespell over the
tree, with `codespellwords.txt` as its allow list.

## Tests

A behaviour change comes with a test through a public entry point: the
command line, `Workflow`, `Step`, `CommandLineTool`, or `compile_source`. A
test that pins existing behaviour should fail under a plausible mutation of
it. Markers are listed in [Validation and testing](../validation.md); a test
that pulls images or runs a container is marked so that the quick lanes skip
it. Every new error code lands with its provocation, a document under
`tests/core/data/parse` or a callable in `tests/core/provocations.py`, and its
explanation in `EXPLANATIONS`, or the suite fails.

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
