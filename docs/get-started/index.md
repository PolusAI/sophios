# Get Started

These three tutorials take you from an empty machine to running typed, multi-sample containerized workflows across both CWL and Nextflow. Work through them in order if you are new to Sophios.

1. **[Install](install.md)** — Set up Docker (or Singularity/Podman), Conda (Python 3.12, Node.js, Graphviz), Sophios, and optionally Nextflow, verifying every layer as you go.
2. **[Quickstart](quickstart.md)** — Build and run a three-step workflow in both Python and `.wic`, inspect what Sophios compiles, and see how pre-flight checks protect your run.
3. **[Guided Pipeline](guided-pipeline.md)** — Graduate to a realistic multi-sample workflow featuring `Record` inputs, `each` scatter, `when` guards, exhaustive `match` dispatch, `on_failure: tolerate`, Graphviz `draw()`, and a deliberate type error to see static diagnostics in action.

```{toctree}
:maxdepth: 1

install
quickstart
guided-pipeline
```
