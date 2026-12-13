# Install

This guide gets Sophios running on your machine in a few minutes. Every step ends with a quick check so that if anything is misconfigured, you catch it immediately.

**Containers are optional.** You can install Sophios, write reproducible tools and workflows, draw diagrams, check for errors, and run local scripts/programs directly on your machine without installing Docker. Add Docker, Podman, Singularity, or Nextflow only if your tools or workflows need them (Steps 4 and 5 below).

If you plan to contribute to Sophios itself, follow the [Contributing Guide](../dev/contributing.md) instead.

## Before you begin

- **Operating system:** macOS, Linux, or **Windows with WSL 2**. On native Windows outside WSL, Sophios can write, check, draw, and compile workflows, while running workflows locally or remotely requires WSL 2 ([Platform notes](#platform-notes)).
- **Conda (recommended via Miniforge):** If you do not already have `conda`, install [Miniforge](https://github.com/conda-forge/miniforge#install), run `conda init` once, and open a new terminal so `conda activate` works.

---

## 1. Create a Conda environment

Sophios is a Python 3.12+ package, and two helper programs that `pip` cannot install make the experience complete:

- **Node.js** — used by `cwltool` when a CWL tool contains JavaScript expressions.
- **Graphviz (`dot`)** — optional, used by `Workflow.draw()` and `--graphviz` to render workflow pictures.

Create and activate an isolated environment:

```bash
conda create --name sophios --channel conda-forge python=3.12 nodejs=26 graphviz
conda activate sophios
```

Check all three programs:

```bash
python --version
node --version
dot -V
```

Expect `Python 3.12.x` (or newer), a Node.js 26 release, and `dot - graphviz version ...`. Remember to run `conda activate sophios` in every new terminal session.

---

## 2. Install Sophios

```bash
python -m pip install sophios
```

This installs the `sophios` command, the Python SDK (`sophios.api.python`), and both CWL runners (`cwltool` and `toil-cwl-runner`). Nothing is written into your home directory — each project configures its own tool folders cleanly via `sophios.toml` ([Configuration](../execution/configuration.md)).

Verify the CLI:

```bash
sophios --version
```

---

## 3. Verify with a zero-Docker host run

You can verify Sophios immediately without installing Docker or downloading any container image. Save this tiny 10-line host-native workflow as `hello_host.wic`:

```yaml
workflow: hello_host
steps:
  greet:
    run:
      tool: say_hello
      inputs:
        who: String = Sophios
      command: echo Hello, {who}
      stdout: message.txt
      outputs:
        msg: String = text(stdout)
    out:
      msg: !& msg
outputs:
  msg: !* msg
```

Check it and run it directly on your machine:

```bash
sophios --yaml hello_host.wic --check
sophios --yaml hello_host.wic --run_local --quiet
```

Because `say_hello` names no `container:`, it runs your machine's `echo` directly and finishes in under a second with `Success! Runner outputs are under ...`.

---

## 4. Optional: install a container engine (Docker, Podman, or Singularity)

When you want a tool to run inside a pinned software environment — or when you run third-party bioinformatics/imaging tools from `bio-cwl-tools` or `nf-core` — install a container engine. Docker is the default on laptops; Singularity/Apptainer is standard on HPC clusters.

### Docker (macOS / Linux / Windows WSL 2)

1. Install [Docker Desktop](https://docs.docker.com/get-docker/) on macOS/Windows (enable **WSL 2 integration** on Windows), or [Docker Engine](https://docs.docker.com/engine/install/) on Linux.
2. On Linux, allow your account to run Docker without `sudo`, then log out and back in:

   ```bash
   sudo usermod -aG docker $USER
   ```

3. Verify Docker works:

   ```bash
   docker run --rm hello-world
   ```

### Podman or Singularity / Apptainer

If your machine or cluster already has Podman or Singularity, skip Docker and pass `--container_engine podman` or `--container_engine singularity` (in Python: `Cwltool(container_engine="singularity")` or `Nextflow(container_engine="singularity")`).

### Verify with a containerized cookbook workflow

Clone the Sophios repository for its example workflows and sample tools:

```bash
git clone https://github.com/PolusAI/sophios.git
mkdir sophios-check && cd sophios-check
sophios --yaml ../sophios/docs/cookbook/greeting.wic --run_local --quiet
```

The first run pulls `debian:bookworm-slim`, runs three steps, and ends with `Success! Runner outputs are under ...` pointing to a folder containing `greeting.txt` (`Hello, Sophios`). Return to the parent folder (`cd ..`) and keep the `sophios/` clone for the [Quickstart](quickstart.md).

---

(install-nextflow)=
## 5. Optional: install Nextflow

Install Nextflow and OpenJDK into the same Conda environment if you want to compile and run workflows with `--target nextflow` or import `.nf` / `nf-core` modules:

```bash
conda install --channel conda-forge --channel bioconda nextflow=26.10.5 openjdk=17
conda activate sophios
```

Reactivating ensures `JAVA_HOME` points at the Conda JDK. Verify with a portable cookbook workflow:

```bash
mkdir sophios-nextflow-check && cd sophios-nextflow-check
sophios --yaml ../sophios/docs/cookbook/named_output.wic --target nextflow --run_local
```

Expect `Success! Runner outputs are under ...`. (Note: `greeting.wic` calls `append.cwl`, which uses CWL's `ShellCommandRequirement` for an unquoted `>>` redirect, so compiling it with `--target nextflow` refuses cleanly with `E301` — see [Portable vs. Opaque Tools](../concepts/portable-vs-opaque.md).)

---

## Platform notes

- **macOS:** Make sure Docker Desktop is running if your workflow uses containerized tools; Apple Silicon (`arm64`) handles x86_64 bioinformatics images transparently via Docker Desktop.
- **Linux:** Add your user to the `docker` group for local Docker runs, or use Singularity/Apptainer on shared HPC nodes.
- **Windows:** Install [WSL 2](https://learn.microsoft.com/windows/wsl/install) with Ubuntu, enable Docker Desktop's WSL 2 integration (if using containers), and run Sophios inside WSL. On native Windows outside WSL, authoring, checking, drawing, and compiling work, while local runs (`E402`), SSH sites (`E503`), and `sophios.compute` (`cmp002`) require WSL.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `conda activate` asks for `conda init` | Conda shell hook not configured | Run `conda init`, open a new terminal, then `conda activate sophios` |
| `sophios: command not found` | Environment not active or wrong Python | Run `conda activate sophios` and install via `python -m pip install sophios` |
| `error [E402] docker info exited with status 1` | Docker daemon stopped (when running a containerized tool) | Start Docker Desktop or `sudo systemctl start docker` |
| `error [E402] ... may not use its socket` | Linux user not in `docker` group | `sudo usermod -aG docker $USER`, then log out and back in |
| `error [E402] docker could not pull ...` | Offline, typo in image tag, or private registry | Check image name, network, and `docker login` |
| `error [E402] cwltool cannot run here` | Running on native Windows outside WSL | Run inside WSL 2 |
| `I'm sorry, I couldn't load this CWL file` | Pre-release Node.js 26 build (e.g. `v26.8.0-alpha`) | Pin below it: `conda install -c conda-forge "nodejs=26,<26.8.0"` |
