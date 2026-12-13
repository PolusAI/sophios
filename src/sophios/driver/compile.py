"""Straight-line compiler pipeline: Stage 1 load -> Stage 2 static check -> Stage 3 lower."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from sophios import diagnostics
from sophios.doors import legacy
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
        root_path: Written root artifact path when `out_dir` was supplied, else `None`.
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

    def write(self, out_dir: Path | str, *, pack: bool = False) -> Path:
        """Write the compiled target artifact to `out_dir`, returning the root path.

        Args:
            out_dir: Destination directory (created if missing).
            pack: When `True` and `artifact.target == 'cwl'`, invoke `cwltool --pack`
                and return the packed `.cwl` file path.

        Returns:
            Path to the written root artifact file.

        Raises:
            SophiosError: If compilation did not produce a valid artifact.
        """
        if self.artifact is None:
            errors = [d for d in self.diagnostics if d.severity is diagnostics.Severity.ERROR]
            raise diagnostics.SophiosError(errors or self.diagnostics)
        return write_artifact(self.artifact, Path(out_dir), pack=pack)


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
            if rel != res.artifact.root_file and rel.startswith("_tools/") and rel.endswith(".cwl")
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
    legacy_policy: legacy.InferencePolicy | None = None,
    inference_policy: infer.InferencePolicy | None = None,
    exclude_dir: Path | None = None,
    out_dir: Path | None = None,
    pack: bool = False,
    sidecar: list[object] | None = None,
) -> CompileResult:
    """Compile a workflow file or Kernel `abt.Workflow` to `target` across Stages 1–3.

    Args:
        source: Path to a `.wic`, `.cwl`, or `.nf` workflow file, or an already
            elaborated Kernel `abt.Workflow`.
        target: Registered back-door target name (`'cwl'` or `'nextflow'`).
        search_dirs: Additional directories searched when resolving relative `run:` refs.
        namespace_dirs: Optional namespace-keyed search directories (from `sophios.toml`).
        legacy_policy: Optional inference policy for quarantined 0.0.1 `.wic` files.
        exclude_dir: Optional directory excluded from recursive legacy file discovery.
        out_dir: Directory where generated target files are written. When `None`, files
            stay in memory on `CompileResult.artifact`.
        pack: When `True` and `target == 'cwl'`, also emit a single packed CWL file via
            `cwltool --pack`.
        sidecar: Optional output list populated with legacy real-time analysis declarations.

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
            legacy_policy=legacy_policy,
            inference_policy=inference_policy,
            exclude_dir=exclude_dir,
        )
        obj, stage12_diags = resolver.resolve(source.name)
        if sidecar is not None:
            sidecar.extend(resolver.declarations)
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
                        fix="Pass a `workflow:` or legacy `steps:` file to compile_workflow.",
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
            written = write_artifact(artifact, out_dir, pack=pack) if out_dir is not None else None
            return CompileResult(wf, artifact, (*notes, *door_notes), written)
