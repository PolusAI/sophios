# Reference

Authoritative, scannable lookup pages backed directly by live code. CLI flags, `E101`–`E504` diagnostic tables, `.wic` JSON Schema keys, `sophios.toml` keys, and Python API signatures are generated directly from `src/sophios/` during every documentation build.

- **[`.wic` Language Reference](wic-language.md)** — Complete 0.2.0 YAML grammar, value/type syntax, step forms, tool syntax, and live schema tables.
- **[Python & Developer API Reference](python-api/index.rst)** — Split module-by-module documentation generated from Google-style `Args`/`Returns`/`Raises` docstrings across `api.python`, `types`, `runners`, `diagnostics`, `sites`, `compute`, `legacy`, `driver`, and `doors.protocols`.
- **[Command-Line Reference](cli.md)** — Every `sophios` and `sophios import` flag (auto-generated from `cli.py`), exit codes, and Python equivalents.
- **[Error Codes (`E101`–`E504`)](error-codes.md)** — Complete stage-indexed diagnostic catalog (auto-generated from `diagnostics.py`).
- **[Configuration Reference (`sophios.toml`)](configuration.md)** — Every `sophios.toml` key and default (auto-generated from `config.py`).
- **[CWL Escape Hatch (`legacy.CommandLineTool`)](cwl-escape-hatch.md)** — CWL v1.2 rules and the Python `CommandLineTool` builder for CWL-only features.

```{toctree}
:maxdepth: 2

wic-language
python-api/index
cli
error-codes
configuration
cwl-escape-hatch
```
