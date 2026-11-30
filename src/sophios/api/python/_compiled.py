"""Compiled workflow boundary objects for the public workflow API."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from sophios.cwl.backdoor.io import dump_wic_yaml
from sophios.lang.diagnostics import Diagnostic
from sophios.lang.aliases import Json
from sophios.targets import NextflowPipeline, write_pipeline


def _artifact_path(
    path: str | Path | None,
    *,
    default_name: str,
    suffixes: tuple[str, ...],
) -> Path:
    if path is None:
        return Path(default_name)

    output_path = Path(path)
    if output_path.suffix in suffixes:
        return output_path
    if output_path.suffix:
        joined = " or ".join(suffixes)
        raise ValueError(f"path must be a {joined} file or a directory")
    return output_path / default_name


def _write_yaml(path: Path, document: Json) -> Path:
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(dump_wic_yaml(document), encoding="utf-8")
    return path


@dataclass(frozen=True, slots=True)
class CompiledWorkflow:
    """Compiled CWL workflow plus its generated job inputs."""

    name: str
    cwl_workflow: Json
    cwl_job_inputs: Json
    #: The Sophios language version this workflow was compiled under.
    lang_version: str = ''
    #: The notes the compile made (e.g. an inference choice between equals), as the objects that were printed.
    diagnostics: tuple[Diagnostic, ...] = ()

    def write(self, path: str | Path | None = None) -> Path:
        """Write everything a CWL runner needs, `<name>.cwl` and `<name>_inputs.yml`, into the directory `path`.

        `path` defaults to the current directory. Returns the directory.
        """
        directory = Path(path if path is not None else ".")
        self.write_cwl(directory / f"{self.name}.cwl")
        self.write_job_inputs(directory / f"{self.name}_inputs.yml")
        return directory

    def to_cwl_yaml(self) -> str:
        """Return the compiled CWL workflow as YAML."""
        return dump_wic_yaml(self.cwl_workflow)

    def write_cwl(self, path: str | Path | None = None) -> Path:
        """Write the compiled CWL workflow to a `.cwl` file."""
        return _write_yaml(
            _artifact_path(path, default_name=f"{self.name}.cwl", suffixes=(".cwl",)),
            self.cwl_workflow,
        )

    def to_job_inputs_yaml(self) -> str:
        """Return the generated CWL job inputs as YAML."""
        return dump_wic_yaml(self.cwl_job_inputs)

    def write_job_inputs(self, path: str | Path | None = None) -> Path:
        """Write the generated CWL job inputs to a YAML file."""
        return _write_yaml(
            _artifact_path(
                path,
                default_name=f"{self.name}_inputs.yml",
                suffixes=(".yml", ".yaml"),
            ),
            self.cwl_job_inputs,
        )


@dataclass(frozen=True, slots=True)
class CompiledNextflowWorkflow:
    """Compiled Nextflow workflow: its pipeline for each container engine, plus the notes its compile made."""

    #: The pipeline under Docker, and under Singularity, by engine.
    pipelines: Mapping[str, NextflowPipeline]
    #: The Sophios language version this workflow was compiled under.
    lang_version: str
    #: The notes the compile made, then the lowering's (e.g. a CUDA field the pipeline does not check), as the
    #: objects that were printed.
    diagnostics: tuple[Diagnostic, ...]

    @property
    def pipeline(self) -> NextflowPipeline:
        """The pipeline under Docker: its files by name, and what a run reads of them."""
        return self.pipelines["docker"]

    def write(self, path: str | Path | None = None, *, container_engine: str = "docker") -> Path:
        """Write everything Nextflow needs, `main.nf`, `nextflow.config` and `params.json`, into the directory `path`,
        the pipeline written for `container_engine`, `docker` or `singularity`, as the command line's
        `--container_engine` writes it.

        `path` defaults to the current directory. Returns the directory.

        Raises:
            ValueError: Another engine, before anything is written.
        """
        pipeline = self.pipelines.get(container_engine)
        if pipeline is None:
            raise ValueError(f"the Nextflow pipeline runs its containers with {' or '.join(self.pipelines)}, "
                             f"not {container_engine!r}")
        directory = Path(path if path is not None else ".")
        write_pipeline(pipeline, directory)
        return directory
