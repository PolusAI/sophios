"""Straight-line compiler pipeline: Stage 1 load -> Stage 2 static check -> Stage 3 lower."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from sophios import diagnostics
from sophios.doors import legacy
from sophios.doors.protocols import Artifact, Lowered, Refused
from sophios.kernel import abt, statics
from sophios.surface import wic
from .frontdoor import CompositeResolver
from .targets import get_backdoor, write_artifact

__all__ = ["CompileResult", "compile_workflow"]


@dataclass(frozen=True, slots=True)
class CompileResult:
    """Structured result of compiling a workflow through Stages 1-3."""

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


def _workflow_of_foreign(task: abt.OpaqueTask) -> abt.Workflow:
    """A root CWL workflow is one step that calls the document the door loaded, named so no input or output shares its
    CWL id."""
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


def compile_workflow(
    source: Path | abt.Workflow,
    *,
    target: str = "cwl",
    search_dirs: Sequence[Path] = (),
    namespace_dirs: Mapping[str, Sequence[Path]] | None = None,
    legacy_policy: legacy.InferencePolicy | None = None,
    exclude_dir: Path | None = None,
    out_dir: Path | None = None,
    pack: bool = False,
    sidecar: list[object] | None = None,
) -> CompileResult:
    """Compile a `.wic` workflow path or elaborated `abt.Workflow` to `target` with strict stage barriers."""
    notes: list[diagnostics.Diagnostic] = []
    if isinstance(source, Path):
        resolver = CompositeResolver(
            base_dir=source.parent,
            search_dirs=search_dirs,
            namespace_dirs=namespace_dirs,
            legacy_policy=legacy_policy,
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
            obj = _workflow_of_foreign(obj)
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
