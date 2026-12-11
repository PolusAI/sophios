# Page plan

This is the plan the documentation is written to. Each row is one page or folder under `docs/`: who reads it, what
they come to do, and what happens to it. Write to it, and change it here before a page changes shape.

The reader of every user page is a scientist who builds workflows from tools they know, often CWL tools or Nextflow
processes written by others, in Python or in `.wic`, and runs them on a laptop or a cluster. They know their data and
their tools. They do not know compilers and should never need to.

## How every user page is written

- One structure: what you will be able to do; a small example that runs; what it means; what can go wrong and how to
  fix it; where to go next.
- One word for one thing, defined once in [Words used in these pages](../words.md) and linked from there: tool, step,
  workflow, input, output, loop, match, condition, value written in place, target, runner.
- No internal names on a user page (ABT, kernel, elaborate, lift, binder, Opaque, door, codec). Say what the reader
  sees in plain words.
- Show, then explain. Python and `.wic` side by side where both exist, with the same names. A lambda's parameter never
  repeats a name given to `.each`: `.each(n=depths).when(lambda d: d > floor)`.
- Every complete example runs (or compiles, when running needs Docker) on this branch; an excerpt says it is one.
- The old `.wic` format (0.0.1) is described on one page, [Moving from the old format](../old-format.md), and nowhere
  else.
- The four rules are stated in the same words everywhere they appear (README, [Words used in these
  pages](../words.md), the [Python API reference](../python-api-reference.rst), and the spec's sections 6.1 and 6.2).
- Developer pages may be denser, in the same plain English; `design_docs/kernel_spec.md` is the design of record, and
  user pages link to it rather than restate it.

## Pages

| Page | Reader | Task | Decision | Reason |
|---|---|---|---|---|
| `index.md` | anyone arriving | decide whether Sophios fits, and where to start | rewrite | claimed edge inference and a CWL-only backend; now leads with what a reader can do and the path to follow |
| `toctrees.inc` | the site | list every kept page once | rewrite | drops deleted pages, adds the new ones |
| `landing.md`, `pdf_index.rst` | the PDF build | the PDF's first page and contents | keep | build files, not pages a reader opens |
| `install.md` | a new user | get a machine that runs a workflow | rewrite | its check ran an old-format file; now runs the first workflow's `.wic` |
| `first-workflow.md` | a new user | write, run and read a first workflow in both forms | rewrite | to the page structure and the shared words |
| `words.md` (new) | every user | look up what a word means | write | the shared words had no single definition; holds the four rules |
| `workflow-model.md` | a user who wants the picture | understand graph, order and checks | merge into `words.md` | it defined the same nouns a second time |
| `inputs-and-values.md` | a user | give a workflow values, files and folders | rewrite | to the page structure; covers a value written in place and a path beside the `.wic` |
| `connecting-steps.md` | a user | feed one step's output to another; branch and join | rewrite | drop the closing pointer to edge inference |
| `edge-inference.md` | a user of the old format | leave connections out | delete; one paragraph in `old-format.md` | only the old format infers connections; the current language writes each one |
| `steps-and-tools.md` | a user | name what a step runs (`run:` endings), use a tool twice, run a CWL workflow | rewrite | linked tool lookup to edge inference |
| `scatter-and-conditions.md` | a user | loop over lists, run a step only when, choose by case | rewrite as loops, conditions and matches | must teach rule 1 (a function of the item) and rule 2 (match keys) |
| `types-and-records.md` | a user | read type errors; work with records, `group_by` and `join` | rewrite | `group_by` `key=` and `join` `on=` are functions of the rows (rule 1) |
| `subworkflows.md` | a user | use a workflow as a step | rewrite | to the page structure and the shared words |
| `converting.md` | a user | turn Python into `.wic` and back; bring in a CWL or Nextflow file | rewrite | `sophios import` of `.cwl` and `.nf` belongs here; rule 3 in plain words |
| `old-format.md` (new) | a user with 0.0.1 `.wic` files | move a file to the current language | write | the one place the old format is described |
| `tool-builder.md` | a user with a program and no tool file | write a tool in Python and `.wic` | rewrite | to the page structure; the output sources and the command words |
| `cwl-you-still-need.md` | a user whose tool needs CWL `.wic` cannot say | know which CWL rules decide whether the tool works | rewrite | linked to edge inference; to the shared words |
| `running.md` | a user | run on this machine: engine, runner, results, cache | rewrite | to the page structure; rule 4 where a folder is made |
| `sites.md` | a user with a cluster or another machine | run there over ssh | rewrite | to the page structure; long, keep what is true |
| `compute.md` | a user of a cluster's compute service | submit and follow a run | rewrite | to the page structure |
| `checks-and-errors.md` | a user whose run stopped | read a message and fix it | rewrite | its examples used the deleted inference pair |
| `partial-failures.md` | a user whose loop has failing items | keep going and use what finished | rewrite | to the page structure (`on_failure`) |
| `realtime-analysis.md` | a user watching files a run writes | declare it; know it needs CWL and cwltool | rewrite | to the page structure; say plainly where it runs |
| `drawing.md` | a user | draw a workflow | rewrite | its drawing of the inferred pair is deleted |
| `configuration.md` | a user | tell Sophios where their tools are | rewrite; `configuration-reference.md` merged in | one page for one file; the inference keys go to `old-format.md` |
| `configuration-reference.md` | a user | look up a configuration key | merge into `configuration.md` | the same file, described twice |
| `compiling-to-cwl.md` | a user who hands CWL to others | read what the CWL target writes | rewrite | linked to the merged model page |
| `nextflow.md` | a user of Nextflow | compile and run on the Nextflow target, bring in `.nf` | rewrite | to the page structure; long, keep what is true |
| `wic-reference.md` | a user writing `.wic` | look up a key and what it means | rewrite to the current language | it described the old format's keys |
| `python-api-reference.rst` | a user writing Python | look up a signature | rewrite | states the four rules in the shared words |
| `cli-reference.md` | a user at a terminal | look up a flag or an exit code | rewrite | the inference flags belong to the old format |
| `error_codes.md` | a user with a code | know what they did and how to fix it | rewrite | its inference section moves to `old-format.md` |
| `cookbook.md` | a user | copy a working example | rewrite | the inference pairs are deleted |
| `cookbook/` | the pages and the pair test | examples the pages include | keep; inference pairs deleted | `greeting_inferred`, `greeting_graph_inferred`, `greeting_graph_partial`, `naming`, `naming_renamed`, `inference` and their `.cwl` and pictures served only `edge-inference.md` |
| `contrib.md` | a developer connecting a graphical builder | use the REST API and ICT conversion | rewrite | to the page structure |
| `tutorials/` | the old-format test corpus and CI | files the old format still reads | keep, not pages | tests and CI read them; no page teaches from them |
| `LMS/` | course learners | download a released course module | keep, excluded from the site | course links point at these paths; they are for released Sophios 0.7.0 |
| `dev/devguide.md` | a developer | set up, test and check a change; `validation.md` merged in | rewrite | one page for how to work on Sophios |
| `validation.md` | a developer | know the test layers and markers | merge into `dev/devguide.md` | it repeated the guide's tests section |
| `dev/architecture.md` | a developer | find where a stage lives | rewrite | to the plain words; link the spec |
| `dev/codingstandards.md` | a developer | write code the way the repository does | rewrite | link to the merged guide |
| `dev/gitetiquette.md` | a developer | branch, commit and open a PR | rewrite | its example branch named a deleted page |
| `dev/page-plan.md` (new) | a docs writer | know what each page is for | write | this plan |
