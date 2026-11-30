# Developer guide

How do I work on Sophios itself: set up a checkout, run the tests and checks,
build these docs, and find my way around the source? This page is the
entry point for the Developers section. [Architecture](architecture.md)
describes the compiler, the [language specification](language_spec.md) the
contract between its two surfaces, and [Validation and testing](../validation.md)
what the suite promises.

## A source checkout

First install a container engine and start it: the tests that run workflows
need one, as does any local run of a tool that names a container image.
Docker is the default; [Install](../install.md) has the steps for each
platform and a check that it works.

Then clone the repository and create the development environment:

```bash
git clone https://github.com/PolusAI/sophios.git
cd sophios
conda env create -n sophios_dev -f install/system_deps.yml
conda activate sophios_dev
python -m pip install -e ".[all_except_runner_src]"
pre-commit install
```

`install/system_deps.yml` (`install/system_deps_windows.yml` on Windows)
installs the non-Python programs the tests and local runs need, Node.js and
Graphviz among them, and the binary Python packages that are easier to get
from conda than from pip. It does not install Sophios. The editable install
puts the checkout's `src/` on the path and adds the test, documentation,
plotting and type-stub extras, as the CI installs them;
`".[test,doc,mypy-types]"` is enough for API tests and docs work. To update
an existing environment, `conda env update -n sophios_dev -f install/system_deps.yml --prune`.

Check that Python imports the checkout:

```bash
python -c "import sophios; print(sophios.__version__, sophios.__file__)"
sophios --help
```

The version is written by setuptools-scm when the package is built, so an
import of a checkout that was never installed says `unknown` and asks for
`pip install -e .`.

## Configuration for development

The checkout's own `sophios.toml` is the development configuration: it
names the example tools in `cwl_adapters/` and the workflows in
`docs/tutorials/` and `docs/cookbook/`, relative to
the checkout. A workflow anywhere below the checkout finds it, as the
command line finds the nearest `sophios.toml` walking up from the workflow
([Configuration](../configuration.md)). Nothing is written under your home
directory, and no `.cwl` file is packaged: the wheel holds the code and its
`.txt` and `.json` data only, and is built from `pyproject.toml` alone.

The test suite reads the same file. Its corpus (`tests/core/test_setup.py`)
adds the tools and workflows of `image-workflows`, `mm-workflows` and
`biobb_adapters` when they are checked out beside `sophios`, as the CI checks
them out.

## Tests

```bash
pytest -m fast                      # the quick check: unit and API tests
pytest tests/core/test_cookbook.py  # the cookbook pairs
pytest -m "not serial" -n 8         # the parallel part of the suite
pytest -m serial                    # the rest
```

[Validation and testing](../validation.md) lists the markers. Tests that run
workflows need a container engine and pull images; compiling and the API
tests do not. `tests/core/test_examples.py` compiles every workflow the
configuration reaches and runs those not blacklisted, so a broad
configuration makes it long.

## Checks

The CI gates every change on four checks, over `src/`, `examples/`,
`tests/` and `docs/cookbook/`:

```bash
mypy
lint-imports
autopep8 --exit-code --recursive --diff --max-line-length 120 examples/ src/ tests/
pytest
```

`lint-imports` checks the [layers](architecture.md#layers): every module of
`sophios` sits in one layer of a single stack and imports only from the
layers below it, and the core never imports `sophios.contrib`.
`shellcheck -e SC1017` checks the shell scripts besides.
[Coding standards](codingstandards.md) has the settings.

## Documentation

```bash
sphinx-build -W --keep-going -b html docs docs/_build/html
cd docs && make html
cd docs && make pdf
```

The site is built with warnings as errors, here and on Read the Docs. `make
pdf` builds one single-page HTML document from `docs/pdf_index.rst` and
prints it to `docs/_build/pdf/sophios-docs.pdf` with a local Chrome or
Chromium (`CHROME_BIN` names one). Pages are Markdown (MyST); the API pages
use autodoc, so the build imports `sophios` from `src/`. Every workflow a page
shows in both forms is a cookbook pair, which
`tests/core/test_cookbook.py` keeps honest; `docs/error_codes.md` is
built from `EXPLANATIONS` in `src/sophios/lang/error_codes.py`.

## The layout of `src/sophios`

| Where | What |
|---|---|
| `lang/` | the language: parser, AST, renderer, JSON Schema, diagnostics, error codes, versions |
| `ir/` | the compiler's phases: front door, resolve, lower, link, infer, namespaces, the resolved view, the run policy, and the graph types |
| `cwl/` | the CWL reader (`importer/`: the loader, the tool reader and the table of CWL fields) and the CWL target: lowering (`emit.py`), post-compile rewrites (`post_compile.py`), job inputs (`inputs.py`), YAML I/O (`io.py`), and cwltool helpers (`tools.py`) |
| `nextflow/` | the Nextflow DSL2 target: `backdoor/`, its table of constructs and the lowering to `main.nf`, `nextflow.config` and `params.json` |
| `runners/` | the runners and their settings: `Cwltool`, `Toil`, `Nextflow`, `RunSettings`, `RunConfig` |
| `runtime/` | local execution: pre-flight checks, staging (`setup.py`), backends, images without entrypoints, process supervision (`local.py`), the cwltool run's real-time analysis (`realtime.py`), and status types |
| `compiler.py`, `targets.py` | `compile_source`, and the target registry with the compile helpers the entry points share |
| `api/python/` | the public Python API: `workflow.py`, `tool_builder.py`, `nextflow.py`, and the private modules behind them |
| `main.py`, `cli.py` | the command line: argument parsing and the adapter from arguments to settings |
| `plugins.py`, `config.py` | tool and workflow discovery, and the configuration |
| `drawing.py` | `--graphviz` and `Workflow.draw()` |
| `contrib/` | see [Contrib](../contrib.md) |

## Runtime notes

**Glob order.** A CWL runner returns globbed files in filename order, not in
the order the inputs that produced them were given. A tool whose output
order matters writes a manifest and reads it downstream.

**Partial failures and expressions.** Under `--partial_failure_enable` a
command may be forgiven while an `outputEval` that assumes `self[0]` exists
still fails. Guard such expressions:

```javascript
${
  if (!self[0]) {
    return null;
  }
  const lines = self[0].contents.split("\n");
  return lines[0].trim() === "True";
}
```

**Singularity.** When cwltool or `cwl-docker-extract` reports a stale or
cached image, `singularity cache clean`.

**Toil.** A stale job store keeps older state; when changing inputs or flags
behaves strangely, `toil clean` the job store and remove `~/.toil`.

**Docker Desktop.** Many `com.docker` processes left behind can make a run
hang; the pre-flight counts them and says so. Quitting and restarting Docker
Desktop clears it.
