# Developers

Documentation for contributors extending the compiler, adding language doors or execution targets, or integrating Sophios with external graphical workflow builders.

- **[Compiler Architecture & Extension Guide](architecture.md)** — The 10-layer dependency stack enforced by `import-linter`, the Kernel conformance oracle (`door <= dynamics`), and how to add a new front door or target back door.
- **[Contributing Guide](contributing.md)** — Checkout setup, test layers & markers, `mypy`/`autopep8`/`lint-imports`, docstring policy, building docs, and PR standards.
- **[Contrib Integrations (REST & ICT)](contrib-integrations.md)** — Optional `sophios[contrib]` FastAPI compile endpoint, ICT-to-CLT conversion, and workflow-builder payload utilities.

```{toctree}
:maxdepth: 1

architecture
contributing
contrib-integrations
```
