# Cookbook

Every example in these pages is here, as a pair of files in the folder
`docs/cookbook/` of the Sophios repository: `<name>.wic` and `<name>.py`,
the same workflow in both forms. Copy the one you need and change it.

A test in the repository checks that the two files of each pair describe
the same workflow, and that the Python form, written out with `write_wic()`,
reads back as that workflow. So an example says the same thing to a reader
of either form.

## Run an example

Copy the two files into the project folder of
[Your first workflow](first-workflow.md), and run either one:

```bash
sophios --yaml greeting.wic --run_local
```

```bash
python greeting.py
```

Each `.py` file builds its workflow in a function, `workflow()`, and runs it
when you run the file. It loads the example tools from `cwl_adapters/` in
the checkout, two folders above it. The `.wic` file finds them through the
checkout's `sophios.toml`. To write the workflow without running it, add
`--generate_cwl_workflow` instead of `--run_local`, or in Python:

```python
from greeting import workflow

compiled = workflow().compile()
print(compiled.artifact.files[compiled.artifact.root_file])
```

## The pairs

The pairs the guide uses, in the order its pages use them:

| Pair | Shows | Explained in |
|---|---|---|
| `greeting` | three steps, each connection written | [Your first workflow](first-workflow.md) |
| `greeting_input` | the greeting as a workflow input, given from an inputs file | [Inputs and values](inputs-and-values.md) |
| `cat_file` | a `File` input, and where its relative path points | [Inputs and values](inputs-and-values.md) |
| `greeting_output` | the greeting file as a named workflow output | [Connecting steps](connecting-steps.md) |
| `greeting_graph` (with `shout.cwl`, `word_count.cwl`, `combine.cwl`) | a branch and a join | [Connecting steps](connecting-steps.md) |
| `two_lines` | one tool used in two steps | [Steps and tools](steps-and-tools.md) |
| `word_count` (with `word_count.cwl`) | a tool file beside the workflow | [Steps and tools](steps-and-tools.md) |
| `tool_document` (with `tally_words.wic`) | a tool written in `.wic`; `tally_words.py` is the same tool built in Python | [Steps and tools](steps-and-tools.md) |
| `greet_many` | three steps, each looped over three people | [Loops, conditions and matches](scatter-and-conditions.md) |
| `greeting_if` | a step that runs only when a workflow input is true | [Loops, conditions and matches](scatter-and-conditions.md) |
| `greeting_match` (with `word_count.cwl`, `line_count.cwl`) | a match: one of two tools, chosen by an Enum | [Loops, conditions and matches](scatter-and-conditions.md) |
| `record` (with `concat.cwl`) | two outputs given to one list input | [Types and records](types-and-records.md) |
| `nested` (with `make_greeting.wic`) | a workflow used as a step | [Subworkflows](subworkflows.md) |
| `watched` | a real-time analysis, in the old format | [Real-time analysis](realtime-analysis.md) |

More small pairs, one idea each:

| Pair | Shows |
|---|---|
| `value_in_place` | a value written in place |
| `file_in_place` (with `word_count.cwl`, `hello.txt`) | a file given by its path, with no workflow input for it |
| `optional_file` (with `word_count.cwl`) | a match on an optional file: run a tool when one is given, nothing when not |
| `tool_words` | a tool built in Python: words before an optional value and before each item, and every output source |
| `workflow_input` | a value given when the workflow runs |
| `explicit_edge` | one step's output given to the next step |
| `named_output` | a workflow output under a name you choose |
| `renamed_step` | one tool used in two steps |
| `scatter` | a step run once for every combination of two lists, made with `product` |
| `when` | a step that runs only when a workflow input is true |

Some pairs need something from you before they run:

- `cat_file` reads `data.txt` beside it.
- `greeting_input`, `greeting_if`, `workflow_input` and `when` take a value
  for their workflow input from an inputs file. `greeting_input.py` and
  `greeting_if.py` read `job.yml` beside them:

  ```bash
  sophios --yaml greeting_if.wic --inputs_file job.yml --run_local
  ```

- A pair that names a `.cwl` or `.wic` file in its row needs that file
  beside it.

The tool built in [Writing tools in Python](tool-builder.md),
`examples/scripts/count_words.py`, is shown there in full, and a test in the
repository holds it to what that page says.

## Add a pair

A pair is a `.wic` file and a `.py` file of the same name in
`docs/cookbook/`. The `.py` file defines `workflow()`, which returns a
`Workflow`, and loads each example tool as `ADAPTERS / '<tool>.cwl'`, where
`ADAPTERS` is the checkout's `cwl_adapters/`, found from the file's own
place. The `.wic` file names each tool by its file name, `run: touch.cwl`. A
`.wic` file with no `.py` beside it is a subworkflow a pair calls.

The test finds each pair by its `.py` file and checks it as above. The
repository's CI also checks the types in `docs/cookbook/` with mypy and
writes every `.wic` file there as CWL. A pair whose workflow input has no
default is listed under `fragments` in `docs/cookbook/config_ci.json`, so
the CI does not run it without a value.
