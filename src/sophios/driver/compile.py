"""Straight-line compiler pipeline: Stage 1 load -> Stage 2 static check -> Stage 3 lower."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from sophios import diagnostics
from sophios.doors.cwl import inline_cwl_artifact
from sophios.doors.protocols import Artifact, Lowered, Refused
from sophios.kernel import abt, statics
from sophios.surface import infer, wic
from .frontdoor import CompositeResolver
from .targets import get_backdoor, write_artifact

__all__ = ["CompileResult", "compile_task", "compile_workflow"]


@dataclass(frozen=True, slots=True)
class CompileResult:
    """Structured result of compiling a workflow through Stages 1–3.

    Attributes:
        workflow: Elaborated and statically checked Kernel `abt.Workflow`, or `None` if
            Stage 1 failed.
        artifact: Lowered target `Artifact` bundle, or `None` if compilation failed.
        diagnostics: All diagnostics (errors and notes) accumulated across Stages 1–3.
        root_path: Written root artifact path when `out` was supplied, else `None`.
    """

    workflow: abt.Workflow | None
    artifact: Artifact | None
    diagnostics: tuple[diagnostics.Diagnostic, ...]
    root_path: Path | None = None

    @property
    def ok(self) -> bool:
        """True iff compilation produced a target artifact with zero error diagnostics."""
        return self.artifact is not None and not any(
            d.severity is diagnostics.Severity.ERROR for d in self.diagnostics
        )

    def write(self, out: Path | str, *, inline: bool = False) -> Path:
        """Write the compiled target artifact to `out`, returning the root path.

        Args:
            out: Destination directory (created if missing).
            inline: When `True` and `artifact.target == 'cwl'`, inline all step tools
                and subworkflows into one self-contained `<workflow>.cwl` file.

        Returns:
            Path to the written root artifact file.

        Raises:
            SophiosError: If compilation did not produce a valid artifact.
        """
        if self.artifact is None:
            errors = [d for d in self.diagnostics if d.severity is diagnostics.Severity.ERROR]
            raise diagnostics.SophiosError(errors or self.diagnostics)
        dest = Path(out)
        if self.artifact.target == "nextflow" and self.workflow is not None:
            dest = dest / f"nextflow_{self.workflow.name}"
        return write_artifact(self.artifact, dest, inline=inline)


def _workflow_of_task(task: abt.Task) -> abt.Workflow:
    """Wrap a standalone Kernel task in a 1-step workflow whose step id avoids port collisions."""
    taken = {port.name for port in task.inputs} | {out.name for out in task.outputs}
    binder = "main"
    suffix = 0
    while binder in taken:
        suffix += 1
        binder = f"main_{suffix}"
    call = abt.CallExpr(task, tuple((port.name, abt.Var(port.name)) for port in task.inputs))
    return abt.Workflow(
        task.name,
        task.inputs,
        (abt.Binding(binder, call, abt.StepMeta(binder)),),
        tuple((port.name, abt.FieldExpr(abt.Var(binder), port.name)) for port in task.outputs),
    )


def compile_task(task: abt.Task, *, target: str = "cwl") -> CompileResult:
    """Emit a standalone target artifact for a single Kernel `Task`.

    On `'cwl'`, extracts the standalone CWL v1.2 `CommandLineTool` document as
    `<task.name>.cwl`. On `'nextflow'`, emits the self-contained Nextflow DSL2
    bundle produced by the Nextflow back door.

    Args:
        task: Statically checked Kernel `Task`.
        target: Registered back-door target name (`'cwl'` or `'nextflow'`).

    Returns:
        A `CompileResult` whose `.artifact` holds the standalone target file(s).
    """
    res = compile_workflow(_workflow_of_task(task), target=target)
    if not res.ok or res.artifact is None:
        return res
    if target == "cwl":
        tool_files = [
            rel for rel in res.artifact.files
            if rel != res.artifact.root_file and rel.endswith(".cwl")
        ]
        if len(tool_files) == 1:
            root_name = f"{task.name}.cwl"
            standalone = Artifact("cwl", root_name, {root_name: res.artifact.files[tool_files[0]]})
            return CompileResult(res.workflow, standalone, res.diagnostics)
    return res


def compile_workflow(
    source: Path | abt.Workflow,
    *,
    target: str = "cwl",
    search_dirs: Sequence[Path] = (),
    namespace_dirs: Mapping[str, Sequence[Path]] | None = None,
    inference_policy: infer.InferencePolicy | None = None,
    out: Path | None = None,
    inline: bool = False,
) -> CompileResult:
    """Compile a workflow file or Kernel `abt.Workflow` to `target` across Stages 1–3.

    Args:
        source: Path to a `.wic`, `.cwl`, or `.nf` workflow file, or an already
            elaborated Kernel `abt.Workflow`.
        target: Registered back-door target name (`'cwl'` or `'nextflow'`).
        search_dirs: Additional directories searched when resolving relative `run:` refs.
        namespace_dirs: Optional namespace-keyed search directories (from `sophios.toml`).
        inference_policy: Optional 0.2.0 edge-inference policy.
        out: Directory where generated target files are written. When `None`, files
            stay in memory on `CompileResult.artifact`.
        inline: When `True` and `target == 'cwl'`, inline all step tools and
            subworkflows into a single self-contained `<workflow>.cwl` file.

    Returns:
        A `CompileResult` whose `.ok` is `True` iff an artifact was produced with zero
        error diagnostics.
    """
    notes: list[diagnostics.Diagnostic] = []
    if isinstance(source, Path):
        resolver = CompositeResolver(
            base_dir=source.parent,
            search_dirs=search_dirs,
            namespace_dirs=namespace_dirs,
            inference_policy=inference_policy,
        )
        obj, stage12_diags = resolver.resolve(source.name)
        if obj is None or any(d.severity is diagnostics.Severity.ERROR for d in stage12_diags):
            return CompileResult(None, None, stage12_diags)
        notes.extend(stage12_diags)
        if (
            isinstance(obj, abt.OpaqueTask)
            and obj.dialect == "cwl"
            and isinstance(obj.payload, dict)
            and obj.payload.get("is_workflow") is True
        ):
            obj = _workflow_of_task(obj)
        if not isinstance(obj, abt.Workflow):
            return CompileResult(
                None,
                None,
                (
                    *notes,
                    diagnostics.Diagnostic(
                        diagnostics.Severity.ERROR,
                        diagnostics.Code.E102,
                        f"Expected workflow document, got tool {obj.name!r}",
                        fix="Pass a `workflow:` file to compile_workflow.",
                    ),
                ),
            )
        wf = obj
    else:
        wf = source

    checked = statics.check_workflow(wf)
    if not checked.ok:
        return CompileResult(
            wf,
            None,
            (*notes, *(wic.static_error_to_diagnostic(err) for err in checked.errors)),
        )

    backdoor = get_backdoor(target)
    if backdoor is None:
        return CompileResult(
            wf,
            None,
            (
                *notes,
                diagnostics.Diagnostic(
                    diagnostics.Severity.ERROR,
                    diagnostics.Code.E303,
                    f"Unknown compilation target {target!r}",
                    fix="Use a registered target such as 'cwl' or 'nextflow'.",
                    target=target,
                ),
            ),
        )

    report = backdoor.compile(wf)
    match report:
        case Refused(diags):
            return CompileResult(wf, None, (*notes, *diags))
        case Lowered(artifact, door_notes):
            eff_artifact = inline_cwl_artifact(artifact)[1] if (inline and target == "cwl") else artifact
            written: Path | None = None
            if out is not None:
                dest = out / f"nextflow_{wf.name}" if target == "nextflow" else out
                written = write_artifact(eff_artifact, dest)
            return CompileResult(wf, eff_artifact, (*notes, *door_notes), written)
