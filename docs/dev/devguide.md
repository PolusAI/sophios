# Developer guide

After this page you will be able to set up a checkout of Sophios, run its
tests and checks, build these pages, and find your way around the source.
[Architecture](architecture.md) describes how the compiler is put together;
the [kernel specification](https://github.com/PolusAI/sophios/blob/master/design_docs/kernel_spec.md)
is the design of record.

## Set up a checkout

First install a container engine and start it: the tests that run
workflows need one. Docker is the default; [Install](../install.md) has the
steps for each platform.

Then clone the repository and make the development environment:

```bash
git clone https://github.com/PolusAI/sophios.git
cd sophios
conda env create -n sophios_dev -f install/system_deps.yml
conda activate sophios_dev
python -m pip install -e ".[all_except_runner_src]"
pre-commit install
```

`install/system_deps.yml` (`install/system_deps_windows.yml` on Windows)
installs the programs the tests and local runs need that are not Python
packages, Node.js and Graphviz among them. It does not install Sophios. The
editable install puts the checkout's `src/` on the path and adds the extras
for tests, documentation, plotting and type stubs, as CI installs them;
`".[test,doc,mypy-types]"` is enough for API tests and work on these pages.
To update an existing environment, run
`conda env update -n sophios_dev -f install/system_deps.yml --prune`.

Check that Python imports the checkout:

```bash
python -c "import sophios; print(sophios.__version__, sophios.__file__)"
sophios --help
```

The version is written when the package is built, so a checkout that was
never installed reports `unknown` and asks for `pip install -e .`.

## Configuration for development

The checkout's own `sophios.toml` is the development configuration. It
names the example tools in `cwl_adapters/` and the workflows in
`docs/tutorials/`, `docs/cookbook/` and `examples/workflows/`, relative to
the checkout, so a workflow anywhere below the checkout finds them
([Configuration](../configuration.md)). Nothing is written under your home
folder. The wheel holds the code and its data files, and no `.cwl` tool.

The test suite reads the same file. When `image-workflows`, `mm-workflows`
and `biobb_adapters` are checked out beside `sophios`, as CI checks them
out, the tests add their tools and workflows too
(`tests/core/test_setup.py`).

## Run the tests

```bash
pytest -m fast                      # the quick check: unit and API tests
pytest tests/core/wic/test_cookbook.py  # the cookbook pairs
pytest -m "not serial" -n 8         # the part of the suite that runs in parallel
pytest -m serial                    # the rest
```

The markers are declared in `pyproject.toml`. Tests that run workflows need
a container engine and pull images; compiling and the API tests do not.
`tests/core/doors/legacy/test_examples.py` compiles every workflow the configuration
reaches and runs those not left out, so a wide configuration makes it long.

## Run the checks

CI checks every change with these, over `src/`, `examples/`, `tests/` and
`docs/cookbook/`:

```bash
mypy
lint-imports
autopep8 --exit-code --recursive --diff --max-line-length 120 examples/ src/ tests/
pytest
```

`lint-imports` checks the [layers](architecture.md#layers): every module of
`sophios` sits in one layer and imports only from the layers below it, and
the core never imports `sophios.contrib`. `shellcheck -e SC1017` checks the
shell scripts. [Coding standards](codingstandards.md) has the settings.

## Build these pages

```bash
cd docs && make html
cd docs && make pdf
```

The site is built with warnings as errors, here and on Read the Docs.
`make pdf` builds one long HTML page from `docs/pdf_index.rst` and prints it
to `docs/_build/pdf/sophios-docs.pdf` with a local Chrome or Chromium
(`CHROME_BIN` names one). Pages are Markdown (MyST). The API pages are made
from the docstrings, so the build imports `sophios` from `src/`. The table
in `docs/error_codes.md` is made from the codes in
`src/sophios/diagnostics.py`, which `sophios --explain` prints too.
[The page plan](page-plan.md) says what each page is for.

## Find your way around `src/sophios`

| Where | What |
|---|---|
| `diagnostics.py` | every error code (`E101` to `E504`), where a problem is in a file, and `SophiosError` |
| `kernel/` | the one form every workflow is read into: types, the workflow tree, the type checks, equivalence and an evaluator |
| `surface/` | the current `.wic` language: its reader and writer, its JSON Schema, and the turning of a read file into the kernel's form and back |
| `doors/` | everything that reads or writes another language: `cwl/` and `nextflow/` (each both ways) and `legacy/` (the old `.wic` format, read only) |
| `api/python/` | the Python API (`Workflow`, `Step`, `Tool`, `types`), and the CWL tool builder in `legacy` |
| `runners/` | the runners and their settings: `Cwltool`, `Toil`, `Nextflow`, `RunSettings`, `RunConfig` |
| `runtime/` | everything about a local run: the checks of the machine, staging, starting and following the runner, and real-time analysis |
| `driver/` | finding the files a workflow names, the compile from start to end, and drawing a workflow (`draw.py`) |
| `sites/`, `compute.py` | runs on another machine over ssh, and on a cluster's compute service |
| `main.py`, `cli.py`, `config.py` | the command line, `sophios import`, and `sophios.toml` |
| `std/` | the small tools Sophios ships as `.wic` files |
| `contrib/` | see [Contrib](../contrib.md) |

## What is checked, and where

| Check | On what | Asks | Where |
|---|---|---|---|
| Reading a file | a `.wic` file | is it well-formed YAML in the shape of the language? | `sophios.surface.wic` (current format) and `sophios.doors.legacy` (old format); codes `E101` to `E104` |
| Checking a workflow | the workflow and the tools it names | is every name defined, every type right, every required input given? | `sophios.surface.elaborate` and `sophios.kernel.statics`; codes `E201` to `E208` |
| Writing for a target | a checked workflow | can CWL or Nextflow say every step and type? | `sophios.doors.cwl` and `sophios.doors.nextflow`; codes `E301` to `E303` |
| The CWL tool builder | a `CommandLineTool` | is it a valid CWL v1.2 tool? | `CommandLineTool.validate()` and `write_cwl(validate=True)` |
| Editor schema | a `.wic` file in an editor | is its shape right? | `sophios --generate_schemas` |
| Checking the machine | this machine | can it run the compiled workflow? | `sophios.runtime.preflight`, before every local run; codes `E401` to `E404` |
| The runner | the compiled workflow | does the runner accept it? | cwltool, Toil or Nextflow, when it loads the workflow |

The Python API checks each call on the line that makes it, and raises the
same codes as a `SophiosError`.

Three kinds of test keep the pages honest:

- **Pairs.** `tests/core/wic/test_cookbook.py` reads every pair in
  `docs/cookbook/` in both forms and requires the same workflow, and checks
  that the blocks in `README.md` match their files.
- **The corpus.** `tests/core/doors/legacy/test_examples.py` compiles every `.wic` that
  the configuration reaches, which in CI includes `docs/tutorials/`,
  `docs/cookbook/` and the workflow repositories checked out beside
  Sophios. A push runs them all, except those a folder's `config_ci.json`
  lists as `fragments` (they read an input a parent gives) or `intensive`
  (the weekly run takes those).
- **The codes.** `docs/error_codes.md` and `sophios --explain` print the
  same table, from `src/sophios/diagnostics.py`.

Property tests, written with Hypothesis, generate well-typed workflows
(`tests/properties/kernel/gen.py`) and check laws across the code: a workflow written
as `.wic` and read back means the same; the type checks agree with the
evaluator; and what each target writes agrees with the evaluator. Every
example count goes through `tests/core/budgets.py`;
`SOPHIOS_PROPERTY_SCALE` multiplies them, and the weekly property run uses
twenty times the usual count with a fresh seed.

## When something goes wrong

**The order of globbed files.** A CWL runner returns the files a pattern
matches in the order of their names, not in the order of the inputs that
made them. A tool whose output order matters writes a list of its files and
reads it in the next step.

**Singularity.** When cwltool reports an old or cached image, run
`singularity cache clean`.

**Toil.** An old job store keeps older state: when Toil behaves strangely
after you change inputs or flags, run `toil clean` on the job store and
remove `~/.toil`.

**Docker Desktop.** Many `com.docker` processes left behind can make a run
hang; the check of the machine counts them and says so. Quit and restart
Docker Desktop.

## Next

[Architecture](architecture.md) shows where each stage of the compiler
lives. [Coding standards](codingstandards.md) and
[Git etiquette](gitetiquette.md) cover how to write and propose a change.
