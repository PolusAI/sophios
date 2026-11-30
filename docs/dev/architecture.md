# Architecture

How is a workflow turned into CWL inside the compiler, and which decisions are
made where? Compilation is a one-way typed pipeline from a parsed document to
its graph and the tools its steps run. This page names the phases, the names the output carries,
how references are placed, how inference works inside, and what the adapters
around the compiler do.

## The pipeline

`compile_source(bundle, settings)` in `sophios.compiler` is the one entry
point. It takes a `SourceBundle`, the parsed root document and the registry of
every parsed workflow and tool it reaches, plus
its `CompileSettings`, and returns a `CompilationResult`: the final graph, the
tools each step runs, the diagnostics, the root's language version and the
run declarations, which it carries and does not read.

1. **Parse** (`sophios.lang`) turns YAML into the versioned AST. Unknown CWL
   stays opaque, and a workflow's namespaces are read there into neutral fields of the `Document`; its declared
   ports are CWL, which the CWL importer's reader reads (`sophios.cwl.importer.ports`) and hands to the middle end
   as `ForeignReader.boundary`, so the phases below read no CWL. A document with `command:` or `script:` is read as a
   `ToolDocument`, a place for each word and port; `lang/wic_tool.py` reads what its lines mean and refuses
   (`wic058`) the line a tool cannot mean. The front door (`sophios.frontdoor`) parses each `.wic`
   file once, follows the steps to the files they reach, registers inline
   `run:` bodies and `run:` paths, and builds the bundle. A tool root becomes a
   workflow of one step that runs it. The Python API
   builds its bundle from the `Document` it constructs, with no parse.
2. **Resolve** pairs each step with its process (a tool, a workflow, an
   implementation, an inline body) from an immutable registry snapshot, applying `wic: steps:` contributions. It
   discovers nothing and parses nothing. Each document it reaches, its contributions applied, first passes
   **Check** (`sophios.ir.check`): the rules of its own nodes (step ids, names, one producer per edge name, the
   shape of `scatter:` and of workflow outputs), stated once for a parsed document and a Python-built one alike.
   Resolve looks nothing up for a document Check has not made a `CheckedDocument` of, so a bad step id is reported
   as itself, never as a process that is absent, and the phases after it assume those rules. A registry `Tool` reads its one file
   the first time anything asks, a `.cwl` through the CWL loader and a `.wic`
   through `parse()` and its lowering, so every consumer sees one kind of
   tool, and a registry key is fixed once, when discovery finds the file (a
   `.cwl` beside a `.wic` of one stem keeps the stem). Resolve reads each
   document under its own version, which the graph carries, and holds every
   document and tool a step runs, or Infer inserts, to it (`wic060`).
   Resolve and every target but the CWL one hold a tool as a `ToolNode` (`sophios.lang.tools`): its ports, and a
   body, what it runs and needs, read once by the reader of the language it is written in, where it reads the tool (a
   tool the loader refuses holds the refusal, which a target that needs the body raises as `api004`). A command word,
   an output's glob and what is made of its file are neutral kinds (`Word`, `Collect`). A requirement or hint a step
   or a workflow writes is read where it is written and inherited by the tools beneath it. A CWL
   process is read by `cwl/importer/tool.py`, through the standard's loader. A `.wic` tool is read by
   `lang/wic_tool.py` from its lines (what each means is one `Plan`), laid over the CWL the document carries beside
   them, which the CWL reader reads (`cwl/importer/wic.py`); no CWL is made of the lines. A command word, a path, a
   requirement's amount and a position are read into a `Word` or, where no word holds them, a `Computed`. What the
   node holds no value of is sealed: the node carries one `Sealed(dialect, source, items)` (`sophios.lang.sealed`),
   its dialect `cwl`, its source the document as it was read, and one `ForeignItem` for each field a target must
   answer, of the closed `ForeignKind` (inert, expression, tool feature, process), which names no language, with the
   refusal it earns. The table of CWL fields, `cwl/importer/fields.py`, is the reader's, and `targets` hands it to
   the middle end, through the compiler, as its `ForeignReader`. A field the table lowers earns no item, nor does one it marks
   compile-time, which does nothing when it runs (`doc`, `label`, `intent`, `format`, `streamable`, a document's
   `$schemas` and `$namespaces`): that is the inert allowlist. Any other field, one it rejects or one it has no row
   of, is an item of its kind, a tool feature unless its row says otherwise, so a target that cannot run it refuses
   it item by item and looks nothing up. The
   CWL target writes a `.cwl` tool's `sealed.source` back as it was read, and spells a `.wic` tool as a
   `CommandLineTool` from its `Plan` (`cwl/backdoor/lowering.py`). The Nextflow target lowers the node and reads no
   CWL.
   A value is JSON plus a `FileValue` (`sophios.lang.values`): each door that meets a `{class: File, ...}`
   mapping (a literal, a default, a job, the Python API) reads it into the kind, the location, the companions, the
   format and the fields no other part holds. The CWL target writes it back as a CWL File or Directory, and the Nextflow target
   as its path.
3. **Lower** builds an immutable `WorkflowGraph`: steps with complete port
   declarations, authored bindings, the workflow boundary, child graphs for
   subworkflows. A step that runs `cwl_subinterpreter` declares something to
   run beside the workflow, not a process in it: `sophios.ir.declared` takes it
   out of the graph before Link and carries what it binds as written, unread,
   in the result's `declarations`. Only the CWL target run by cwltool reads one
   (`sophios.runtime.realtime`).
4. **Link** composes child graphs, places authored references at their
   lowest common ancestor, and discharges deferred obligations.
5. **Infer** adds the missing edges, and converter steps when asked, in one pass.
6. **Declare namespaces** gives every workflow the `$namespaces` the `format`
   CURIEs of its promoted ports need, reading the registry as Resolve does,
   and reports `wic031` where a prefix is bound two ways by the sources that
   count.
7. **Emit** projects the resolved view of the final graph to CWL v1.2 documents and job inputs. The
   CWL target runs it after the compile (`cwl.backdoor.artifact_tree`); a compile
   emits for no target. It does not reopen source, consult registries, or revisit a decision.

A completion step, run once before Link, gives each workflow the boundary its
steps already determine (an input for each written value, an output for each
step output); it looks nothing up and decides nothing, and Infer keeps that
boundary current for what it adds. The phases are tested one by one (`tests/core/test_resolve.py`,
`test_lower.py`, `test_infer_phase.py`), together by the laws of `test_emit.py`, and
on example workflows in files (`tests/core/data/examples`, `tests/core/data/compiler`).

## Names

During compilation a name is a value, never a string: a step occurrence is a
`StepId` (namespace, position, name), a port the compiler exposes is a
`DerivedName`, and a `step/port` reference is a `StepOutputRef`. Only Emit
spells them, through `sophios/ir/names.py`:

```text
{name}                 a step, its id less a `.wic`
{name}@{i}             every step whose id another step, input or output of
                       its document has (case ignored), i its 1-based position
{step}~{port}          a port exposed at a boundary
{outer}~{inner}        nesting (a flattened step, a drawing's node)
{root}~{address}.cwl   the file a step's process is written to, beside the root
```

A written name matches `[A-Za-z0-9_-][A-Za-z0-9_.-]*` (`sophios/lang/names.py`,
checked by `sophios.ir.check` before Resolve, and by `Step` and `Workflow`,
`wic045`), so it contains
neither `~` nor `@`: a made name, a numbered id and an authored name never
share a text, and the compiled CWL never holds one id twice. A root's name
contains no `~`, so two roots in one directory never share a file. The spelling
is one-way: nothing takes a name apart, and a consumer that needs to know what
a name came from is given the identity.

Subworkflows use relative namespacing: the parts a parent adds are dropped
inside the child, so a child's documents are the same wherever it is called
from. Graphviz needs unique node names, so the drawing uses whole namespaces
instead.

## References and obligations

An explicit edge has a definition site (`!&`, an output port identity) and a
use site (`!*`, an obligation on an input port identity). When a child
refers to a producer outside its scope, Lower records a `DeferredObligation`
rather than inventing a source string. Link owns the composed graph, so it
finds the definition at the lowest common ancestor, judges the endpoint types
with the reference relation, and places the edge in exactly one
graph. An obligation still open at the root is `wic025`.

Workflow boundaries are graph facts: Link exposes whatever intermediate input
or output a child needs after composition, and Emit only spells it. An
omitted call argument stays omitted and remains available to Infer. A wrapper
output maps to its concrete producing port rather than becoming a second
producer.

A port's type is a neutral `Type` (`sophios.lang.types`: one `int`, one `float`, `bool`, `string` and `null`; a
`File` with a format, an encoding and companions; a `Directory` of a format or holding files of one type; a
`List`, a `Bag` or a `Map`; a union, a record, an enum; or `Unknown`), read from its spelling once, by the door.
The CWL importer reads CWL's names into it through `sophios.cwl.types`, which both CWL packages share, `int` and
`long` one `int`, and keeps the spelling it read in the port's `spelling`, a `Sealed` of its own, so the CWL target
writes the type back as it was read, inside the list layers a scatter adds; a type no port spelled it writes in CWL's
widest names, and one CWL has no type of (a File's format, encoding or companions, a Directory's, an open record) it
does not write. Where a step input's one source reaches it only as a number of another width, which cwltool does not
connect, the CWL target reads it through a `valueFrom` that checks a value for a 32-bit `int` fits, and refuses
(`cwl-s004`) any other edge or workflow output that crosses widths. A step's scatter method, merge
and pick are enums, and a name they lack is an `UnnamedWay` of it, which a target that cannot run it refuses by
name; a `when` is the safe subset's
tree and the inputs it reads, with the text the author wrote, which only a diagnostic quotes. What the enums or the
subset do not hold rides in the step's `Sealed`, which the CWL target writes back. The step's own keys are
read into these where the document is read (`Step`); the middle end only copies them. A parsed `.wic` node keeps the
keys it holds no value of as its `passthrough`, what the author wrote, which only the readers read: the
`ForeignReader` seals a `Document`'s, a `Step`'s and a step input's `InputRecord`'s into the middle end's node as one
`Sealed`, its source those keys verbatim and in written order, and the CWL target writes back a `Sealed` source of
its own dialect and nothing else. A port's `PortDeclaration` seals its fields the same way, a tool's port only
those a workflow boundary promoted from it may state, and Complete adds a promoted port's `doc` and `label` to them;
a `.wic` tool's `ToolDocument` is the tool's own document, which the CWL target spells from. One judge,
`sophios.lang.types.assignable`, checks every edge: Link rejects a reference only when it answers `NO`; `UNKNOWN`,
which covers `Unknown` and a record or an enum against anything else, is deferred to the runner's validation of what
the target writes. Scatter contributes its array rank
on both endpoints.

## Inference

Infer reads a complete graph and an explicit `InferencePolicy` (disabled,
naming conventions and their renames, format rules, insertion, strictness). For each required unbound input it
scans the earlier steps backwards and takes, in the most recent step with a match, the first declared match by
type (the same one, or a union sharing a member) and the format rule, recording the alternatives so
that a `wic043` note can count what else fitted. The match is a candidate heuristic and has no authority to reject
an authored reference; that is `assignable` above.

Insertion adds an ordinary step: when no output matches an input, the tools
named `insert_steps_automatically_*` are read, and one that has an output
fitting the input and a required input of its own fitting an output already
upstream (the relation the backward scan uses) is inserted before the step,
wired by that same scan; the job gives what the scan does not find. Inference looks only backwards, so the step
after the insertion is read again and nothing decided before it changes: one
pass, no loop. A converter reads the authored steps only, never another converter. Two such converters are a
guess, reported as `wic043`.

A linear step order is a total order, and the compiler's job is to promote it
to the topological order the DAG needs by adding edges. More than one order
can be plausible, which is why every choice between equals is reported.

## Post-compile rewrites

`sophios.cwl.backdoor.post_compile` rewrites the emitted artifact tree after compilation,
never the source:

- `flatten_subworkflows` (`--cwl_inline_subworkflows`) changes the shape: it
  replaces a call by the child's steps when the call carries only `in` and
  `out` and the child allows it, and leaves the root's inputs, outputs and job
  inputs alone;
- `inline_artifact_runs` (`--cwl_inline_runtag`, `Workflow.compile()` and
  `Workflow.run()`, the REST route) changes the packaging: every `run:`
  carries its process, and a v1.0 process keeps the defaults it had as a file
  through two hints, as cwltool's updater adds them.

Neither packaging option is a second implementation of workflow-call
semantics.

Partial failure is no rewrite. `--partial_failure_enable` and its success
codes are compile input, a `RunPolicy` (`sophios.ir.policy`), and
`cwl.backdoor.assemble`, run by the CWL target, writes for it: each step's `when` through
`effective_when` and each tool through `tolerant_tool`. A real-time
analysis, compiled under the same options, is written for it too.

Each process an artifact carries is a description, never data. When
the compile reads a step's tool, a tool whose text refers to a file
relative to itself (`$include`, `$import`, a relative `location`) is packed by
cwltool where it was read (`cwl.tools.packed`), once per tool per compile; a
tool cwltool cannot read is `wic057` at the step, before it is packed. Inference and Link have already read
the tool as written. Lower writes a relative `location` in a `.wic` `default:`
absolute against the `.wic`'s directory, and the Python adapter does the same
for a `StepInput` default against the working directory.

## Back doors

The Nextflow target lowers the resolved view through its back door's table,
in three steps that each take the previous step's type:

```text
ResolvedWorkflow ──apply(view, NEXTFLOW)──► AppliedView[Piece] | NotLowered
AppliedView[Piece] ──assemble(applied, engine)──► NextflowPipeline   (main.nf, nextflow.config, params.json)
                   ──service(applied)──────────► ServiceParts        (one file, for a compute service)
```

- `BackDoor` (`sophios.ir.backdoor`) is a frozen dataclass with the
  `dialect` whose sealed source it writes back (`cwl` for the CWL door; none
  for the Nextflow door, which writes none back yet) and one required
  field per construct of the view: the root's inputs and outputs, a call, a
  tool step, an edge (a step input), a scatter, a `when`, `tolerate` under a
  partial-failure policy, a tool's command, each need a tool runs with
  (container, environment, staging, resources, accelerator, network, shell),
  and each `ForeignKind` of a `ForeignItem` a node's `Sealed` holds (inert,
  expression, tool feature, process). A field holds `Lower`, a function from the node to its
  pieces or its `Refusals`, which never raises, or `Refuse(code, fix)`.
  `scatter` alone may also hold `Expand`, a rewrite of a scattered step into
  steps that are not scattered.
- `apply(view, backdoor)` runs the scatter's `Expand`, if the table holds one,
  then walks the whole view once and asks each node's field, collecting every
  refusal. A `Sealed` of the door's own dialect is skipped: its source is the
  door's to write back, and a tool of that dialect whose body the loader refused
  is its runner's to judge. A door with no dialect skips none, and refuses a
  tool the loader refused. Every other `Sealed` has each item asked of the
  field of its kind, `inert`, `expression`, `tool_feature` or `process`. Any refusal
  makes it return one `NotLowered` that holds them all, each a `Diagnostic`
  with its code, its step and its `fix`; otherwise an `AppliedView`, the view
  as expanded with the pieces of each node by its `Key` (construct, step,
  name). Nothing in `ir` knows a target.
- A back door's assembly reads only the `AppliedView`, so it cannot fail:
  everything that could be refused was refused by `apply`. What the run
  layer, sites, the command line and the compute client read of a pipeline
  is on `NextflowPipeline` (`files`, `process_to_step`, `output_names`,
  `containers`, `output_folders`, `params`) and `ServiceParts`; none of them
  reads the pipeline's text.

`nextflow/backdoor/` imports only `sophios.ir` and `sophios.lang`, and writes
only Nextflow: `table.py` is the table, `NEXTFLOW`; `process.py` lowers a
command into a process; `workflow.py` wires the entry workflow; `outputs.py`
copies and records the outputs; `settings.py` writes the configuration and
the parameters; `groovy.py` holds the helpers every pipeline defines.

`cwl/backdoor/` is the CWL target's door: `table.py` is the table, `CWL`,
which writes nothing for what a process already says and refuses what
another language sealed; `assemble.py` writes the documents from the pieces
it lowered, in one fixed key order. `artifact_tree` is `apply(view, CWL)`
then `assemble`. `CWL` ignores an inert item and refuses an expression, a
tool feature or a process sealed in another dialect with a `cwl-sNNN` code;
no CWL or `.wic` tool earns one, since what they seal is the door's own
dialect.

### A foreign field, worked through

A `.cwl` tool reads one input's contents and marks another streamable:

```yaml
cwlVersion: v1.2
class: CommandLineTool
baseCommand: wc
inputs:
  text:
    type: File
    loadContents: true
    inputBinding: {position: 1}
  more:
    type: File
    streamable: true
    inputBinding: {position: 2}
outputs:
  counts:
    type: stdout
```

The CWL reader's node holds `Sealed('cwl', <the document>, items)`, and
`items` is one `ForeignItem(TOOL_FEATURE, 'loadContents',
'CommandInputParameter', ...)`: no node holds an input's contents, and the
table rejects the field. `streamable` is on the inert allowlist, so it earns
no item. The Nextflow door asks the one item of its `tool_feature` field and
refuses it, `nf-s057` at the step (and again at the root input it is
promoted to); `streamable` stops nothing, since no item names it. The CWL
door skips the `Sealed`, its own dialect, and writes the tool back as it was
read, its keys in their order.

### Adding a construct

1. Add one required field to `BackDoor`, typed with the node it answers, and
   have `apply` ask it where the node is in the view. Every `BackDoor(...)`
   now fails to build until it answers the field, so no back door can miss it.
2. Answer it in each back door's table: `Lower` it into pieces its assembly
   writes, or `Refuse` it with a code from `sophios.lang.error_codes` and a
   fix the author can act on. A `Lower` that cannot run one shape of the node returns
   `Refusals` for that shape, each with its code and fix.
3. Add a folder to `tests/core/data/examples`, the workflow and an
   `expected.yaml` that states its outputs, or the codes a target refuses it
   by; `tests/core/test_fixtures.py` runs every folder on every target. The
   properties of `apply` itself are in `tests/core/test_backdoor.py`.

The table on [the Nextflow page](../nextflow.md#what-the-target-refuses) is
rendered from `NEXTFLOW` when the docs are built.

## Around the compiler

- `sophios.main` is the command-line adapter: it parses arguments once,
  converts them to settings at the boundary (`cli.settings_from_args`),
  loads the registry through `plugins`, runs the compile, the rewrites, the
  drawing, the pre-flight and the run, and converts a `SophiosError` to
  diagnostics and exit code 1. Nothing below it sees an argparse namespace.
- `sophios.api.python._workflow_runtime` is the Python API's adapter: it
  builds the `Document` and the registry from `Step` and `Workflow` objects,
  calls `compile_source`, and runs the one document `compile()` returns
  through the same `runtime.setup` and `runtime.local` as the command line.
- `sophios.runtime.setup.prepare` is the one path from an artifact to a run, for
  both adapters and the CI harness, through the backend's `prepare`: it binds
  and writes the job, writes the workflow, and calls the pre-flight. The command line gives it the tree, or
  one document under `--cwl_inline_runtag`; Python gives it one document.
- `sophios.runtime.preflight` answers what a local run needs from this machine, with
  one diagnostic per problem, and pulls images; it is called by both
  adapters and never by a compute submission.
- `sophios.runners` is the one value of a local run: `Cwltool`, `Toil` and
  `Nextflow` hold the flags their program is given and the settings Sophios
  reads for it (`quiet` and `cachedir` are cwltool's alone; Nextflow's one
  setting is its `container_engine`, which the pipeline is written for), and a
  `RunSettings` is a runner with what is given to the job (`outdir`,
  `inputs_file`, `generate_run_script`). The command line (`cli.run_settings_from_args`) and
  the Python API (`Workflow.run(runner=..., config=...)`) build the same value,
  and the deprecated dictionary form of `run()` is translated onto it in one
  function. The parser reads its defaults and choices from it. It also holds
  `RunConfig` and `SlurmSettings`, the one configuration a local run, a site
  and the compute service take, and `read_config`, which every door reads a config
  with and where the rules of its outputs folder and `relative_to` live; the
  Python API resolves a config's folder into `RunSettings.outdir` once.
- `sophios.runtime.backends` describes a run once, as a `RunRequest` that carries the
  `RunSettings`, which the command line, the Python API and the CI harness
  each build. The backend of its runner (`runtime.backends.backend`) describes the
  run and starts nothing; only `prepare` acts, on this machine: `write` (the
  runner's files under a folder, and the folders its machine must make),
  `needs` (the paths the jobs name and the images, which the pre-flight
  judges), `prepare` (`write`, then the pre-flight, the pulls and the
  folders), `launch` (the runner's argv, the variables it adds and its
  working directory, from the request alone; `--provenance` unless the
  runner's `provenance` is off) and `outcome` (after exit: the output object
  and the failed steps, read from what the runner printed and left, writing
  nothing), so a site can run the same launch on another machine, as the
  runner's `name` in a folder of its own ([Sites](../sites.md)).
- `sophios.runtime.local` is the one path that runs a launch: `launch` places it
  on this machine (absolute paths, the default output directory, this
  process's environment under the run's), and it runs always as a child
  process in its own session, whose two streams it echoes line by line and
  tees into `<basepath>/run_<workflow>.log`, and writes
  `output_<workflow>.json` for a runner that prints its output object rather
  than writing the file (Toil, Nextflow; cwltool writes its own,
  `Backend.writes_summary`). `start` returns the
  `RunHandle` (`wait`, `collect`, `status`, `logs`, `outputs`, `cancel`) that
  `Workflow.start()` hands out, which lives as long as the Python process;
  `run` is start and wait, or writes `run.sh`. `wait` returns the run's
  status however it ended; `collect` waits, and returns its result or raises
  `WorkflowRunError`, and `Workflow.run()` is `start().collect()`. Ctrl-C
  during `wait` is `cancel`: SIGTERM to the runner, then a kill after a grace
  period. `sophios.runtime.status` holds the states, status and result it
  reports, those of the compute service's contract, and the error `collect`
  raises.
  `Workflow.run_async()` prepares in a worker thread, then awaits `wait` from
  another, and cancels the handle when its task is cancelled.
- `sophios.runtime.realtime` is the cwltool pair's real-time analysis, and
  the only module that knows what one is: for a cwltool run it reads each
  declaration (`wic044` at one it cannot), compiles its analysis once, writes
  it under `realtime/`, and hands `runtime.local` what runs beside the runner,
  a `Watcher` per analysis; for any other runner it reads nothing and says so
  in one line. `runtime.local`, the `RunRequest` and the `Backend` protocol
  hold no real-time name: they run whatever context the request carries
  beside the runner. A door that never runs one (`run_async()`, a site, the
  compute service) refuses a declaration with `api008`
  (`runtime.realtime.refused`).
- `sophios.compute` sends a workflow to the compute service, the cluster's
  slurm driver. It compiles through `targets`' `service_document`,
  which is `compile()` without the local run's Directory literals for output
  folders, or, for a Nextflow submission, its `service_pipeline`, the
  back door's single-file pipeline, written for Singularity, each output
  published by its `output {}` block (`nextflow.backdoor.service`), reads the
  `RunConfig` with `read_config` and maps it onto the request (`SLURM_FIELDS`
  for its `SlurmSettings`), checks the request against its copy of the
  service's `run-request.schema.json`, its `SlurmSettings` through
  `slurm_problems`, which a Slurm site shares, and follows the run over HTTP
  on the service's Unix socket, reached through the user's own `ssh`. The
  Python API does not import it, and it never goes through the pre-flight.
- `sophios.sites` runs a workflow on another computer, a machine or a Slurm
  cluster, over the user's own `ssh` ([Sites](../sites.md)). It
  reads the `RunConfig` with `read_config` as the compute service does, and
  refuses itself what it leaves to the service (`_site.site_config`);
  compiles and lowers through `targets`, the workflow's output folders made
  in the run; builds the `RunSettings` of the runner on that computer, its
  engine the site's, and calls the backend's `write` into a local folder and
  its `needs`; judges them there in one call; copies the files into a folder
  of the run there; and starts the backend's `launch` from `bin` in a job
  script that records how it ended and empties the outputs folder of a run
  that did not succeed. `status` reads the folder, on Slurm then Slurm's
  `squeue` and `sacct`, and the backend's `outcome` reads what the run left.
  A package: `_ssh` (the transport and the shell functions), `_states` (a
  run's state from its folder, and on Slurm its jobs), `_runners` (what a
  site reads from a runner value and what each kind of site adds to its
  command line, or to a Nextflow run's configuration: on Slurm each task a
  job of its own), `_site` (the base class, whose scheduler hooks a
  `Machine` fills, and `Machine`), `_slurm` (`Slurm`, which fills them for
  a cluster: where a run's jobs go, Toil's steps and Nextflow's tasks by one
  placement, and its leader's header) and `_run`
  (`Run`). The Python API does not import it, and it never goes through
  the pre-flight.

## Layers

Every module of `sophios` sits in one layer of a single stack, and imports
point downward only. Modules that share a layer are siblings, written
`a | b`, and never import each other:

| Layer | What |
|---|---|
| `contrib \| main` | the REST server and the converters; the command line |
| `api \| cli` | the Python API; the parser and the adapter from arguments to settings |
| `compute \| sites` | the compute service's client; runs on another computer over `ssh` |
| `drawing \| plugins \| runtime` | drawings; tool and workflow discovery; local runs |
| `targets` | the target registry and the compile helpers the entry points share |
| `compiler \| settings` | `compile_source`; the settings a compile and a run share |
| `config \| frontdoor \| runners` | `sophios.toml`; reading `.wic` files into a bundle; the runners and their settings |
| `wic_types` | the registry's `Tool`, which reads its file once, and the types the layers above share |
| `cwl \| nextflow` | one package per external language |
| `edam \| ir \| utils` | EDAM formats; the middle end's phases over neutral nodes; small helpers |
| `lang` | the neutral language: nodes, types, values, the `.wic` parser and renderer, diagnostics |
| `utils_yaml` | the YAML tags Sophios owns |

The core never imports `sophios.contrib`, which may import the core.
`sophios.cwl.importer` imports only `sophios.lang` of Sophios, and only
`sophios.cwl` imports `cwl_utils`, `cwltool` and `schema_salad`, but for three
named modules: the `CommandLineTool` builder of `sophios.api`, which writes
CWL, and `runtime/local.py`, which launches `cwltool` as the runner. One
import is ignored until `lang.predicates` replaces it: `lang/subset.py`'s use
of `cwl_utils`' expression scanner.
`lint-imports` checks these rules, listed in
[Coding standards](codingstandards.md#import-boundaries), from
`[tool.importlinter]` in `pyproject.toml`, in CI. A change that needs an import upward or between
siblings moves the code to the layer it belongs in.

## Compatibility contract

The compiler promises behaviourally identical workflows, not byte-identical
documents. The end-to-end contract is `UP_TO_EMBEDDING`
(`tests/core/equivalence.py`): generated `run:` paths may move when artifacts
are embedded differently, while structure, bindings, ports, types,
requirements and opaque payloads are equivalent. Partition independence is
checked at `UP_TO_RENAMING`: splitting a workflow into subworkflows renames
derived ports and moves no edge. Narrower phase properties assert `IDENTICAL`
where exact projection or determinism is the behaviour being specified.
