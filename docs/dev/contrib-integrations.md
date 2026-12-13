# Contrib Integrations (REST API & ICT)

`sophios.contrib` houses optional adapters connecting Sophios to external graphical workflow builders (such as the PolusAI Workflow Builder). The core compiler never imports `sophios.contrib` (enforced by `lint-imports`), and users authoring `.wic` or Python workflows do not need it.

Install optional dependencies:

```bash
python -m pip install 'sophios[contrib]'
```

---

## REST compilation service (`sophios.contrib.rest.api`)

A FastAPI application exposing a single endpoint, `POST /compile`:

```bash
uvicorn sophios.contrib.rest.api:app --host 0.0.0.0 --port 3000
# or:
python -m sophios.contrib.rest.api
```

### Request & response flow

1. Accepts a graphical workflow-builder JSON payload describing `plugins` (inputs, outputs, UI metadata), canvas nodes with user settings, and edges (`tests/contrib/rest_wfb_objects/` contains sample payloads).
2. Translates the payload in memory into a legacy `0.0.1` `.wic` document and compiles it against tools discovered from the nearest `sophios.toml` above the server's working directory.
3. Returns the compiled CWL as JSON with every `run:` embedded (as `--cwl_inline_runtag` emits) and `steps` keyed by step ID:

```json
{
  "name": "workflow_",
  "cwlJobInputs": {"...": "..."},
  "steps": {"echo": {"...": "..."}},
  "inputs": {"...": "..."},
  "outputs": {"...": "..."},
  "retval": "0"
}
```

- Payloads containing a legacy real-time analysis declaration compile without the watcher and log a warning line.
- Compilation failures return HTTP `500 Internal Server Error` with diagnostic details written to the server log.

---

## ICT to CWL conversion (`sophios.contrib.converter`)

An **ICT** (Interoperable Computational Tool) YAML/JSON specification describes a containerized plugin's typed inputs, outputs, hardware requirements, and UI widgets (`sophios.contrib.ict.ict_spec`).

- `sophios.contrib.converter.ict_to_clt(ict_spec)` converts an ICT object into a CWL `CommandLineTool` dictionary compatible with Sophios's CWL door.
- `sophios.contrib.wfb_util` provides payload normalization helpers used by the REST service before compilation.

Run contrib tests locally with:

```bash
pytest tests/contrib -m "not skip_pypi_ci"
```
