# Contrib Integrations (REST Compiler Service & Quarantine)

`sophios.contrib` sits outside the core compiler (`lint-imports` enforces that core never imports `sophios.contrib`, and `sophios.contrib.rest` never imports `sophios.contrib.quarantine`).

---

## Stateless REST compiler service (`sophios.contrib.rest`)

A container-ready FastAPI application that compiles **self-contained ("stuffed") 0.2.0 `.wic` workflows** in memory with **zero filesystem reads** and **no execution routes** (execution stays on local `sophios run`, SSH/Slurm sites, or the compute service).

Install only the lean REST extra:

```bash
python -m pip install 'sophios[rest]'
uvicorn sophios.contrib.rest:app --host 0.0.0.0 --port 8000
```

Or build and run the container directly from the repo root:

```bash
docker build -f src/sophios/contrib/rest/Dockerfile -t sophios-rest .
docker run --rm -p 8000:8000 sophios-rest
```

### Routes

FastAPI serves the live OpenAPI 3.1 schema at `GET /openapi.json` and interactive docs at `GET /docs`.

| Route | Purpose |
|---|---|
| `GET /health` | Liveness probe returning `{"status": "ok", "version": "..."}` (always open for container probes) |
| `POST /check` | Stage 1–3 static check (`{wic, target, engine}`) → `{ok, diagnostics}` |
| `POST /compile` | Compile to CWL v1.2 (stuffed single-file by default via `inline_cwl: true`) or Nextflow DSL2 → `{ok, target, entry, files, diagnostics}` |
| `POST /service-bundle` | Build a validated `POST /runs` compute-service request JSON (`{wic, target, inputs, outdir}`) → `{ok, request, diagnostics}` |
| `POST /draw` | Render Graphviz `dot` or `svg` (`{wic, format, dark, label_edges, label_steps, depth, background}`) → `{ok, format, content, diagnostics}` |

Input requirements:

- Only **0.2.0 `workflow:` `.wic`** documents are accepted (`0.0.1` legacy `.wic` and standalone `tool:` documents return `E102`).
- Only **inline** tools/subworkflows and packaged `std/*` tools are permitted; any external file reference returns `E104` without touching disk. Use `workflow.write(convert=True)` to produce a stuffed 0.2.0 `.wic` string.

### Deployment & Auth

Deploy behind a reverse proxy or gateway (`oauth2-proxy`, Nginx, Caddy, k8s Ingress) for SSO/OIDC authentication. For standalone deployments, configure via environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `SOPHIOS_REST_TOKEN` | *(unset)* | When set, requires `Authorization: Bearer <token>` on all routes except `GET /health` |
| `SOPHIOS_REST_MAX_BYTES` | `1048576` (1 MiB) | Maximum request body size before HTTP `413` |
| `SOPHIOS_REST_CORS_ORIGINS` | *(off)* | Comma-separated allowed browser origins |

---

## Quarantined legacy adapters (`sophios.contrib.quarantine`)

Legacy PolusAI Workflow Builder (WFB) and ICT adapters (`converter`, `wfb_util`, `wfb_api`, `ict`) are isolated under `sophios.contrib.quarantine` and require the full `sophios[contrib]` extra. They are kept only for backwards compatibility with legacy WFB clients and are strictly unreachable from both core Sophios and `sophios.contrib.rest`.

Run contrib tests locally with:

```bash
pytest tests/contrib -m "not skip_pypi_ci"
```
