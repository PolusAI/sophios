"""Stage 1 load & cross-dialect `run:` resolution (`CompositeResolver` and Python `load()`)."""
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Self

from sophios import diagnostics, std
from sophios.doors.cwl import CwlImporter
from sophios.doors.nextflow import NextflowImporter, split_nf_ref
from sophios.doors.protocols import Importer, LoadedTarget, sanitize_ident
from sophios.kernel import abt
from sophios.surface import infer, wic

__all__ = ["CompositeResolver", "load"]


def _err(code: diagnostics.Code, msg: str, fix: str, span: diagnostics.SourceSpan | None) -> diagnostics.Diagnostic:
    return diagnostics.Diagnostic(diagnostics.Severity.ERROR, code, msg, fix=fix, span=span)


def _has_errors(diags: tuple[diagnostics.Diagnostic, ...]) -> bool:
    return any(d.severity is diagnostics.Severity.ERROR for d in diags)


class CompositeResolver:
    """Resolve `0.2.0` `.wic`, `.cwl`, `.nf`, and `std/` targets with cycle detection (`E102`)."""

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        search_dirs: Sequence[Path] = (),
        namespace_dirs: Mapping[str, Sequence[Path]] | None = None,
        importers: Mapping[str, Importer] | None = None,
        inference_policy: infer.InferencePolicy | None = None,
        _in_progress: set[tuple[Path, str]] | None = None,
        _cache: dict[tuple[Path, str], tuple[abt.Task | abt.Workflow,
                                             tuple[diagnostics.Diagnostic, ...]]] | None = None,
    ) -> None:
        self._base_dir = (base_dir or Path.cwd()).resolve()
        self._search_dirs = tuple(d.resolve() for d in search_dirs)
        self._namespace_dirs: dict[str, tuple[Path, ...]] = {
            ns: tuple(d.resolve() for d in dirs)
            for ns, dirs in (namespace_dirs or {}).items()
        }
        self._importers: dict[str, Importer] = (
            dict(importers)
            if importers is not None
            else {".cwl": CwlImporter(), ".nf": NextflowImporter()}
        )
        self._inference_policy = inference_policy
        self._in_progress: set[tuple[Path, str]] = _in_progress if _in_progress is not None else set()
        self._cache: dict[tuple[Path, str], tuple[abt.Task | abt.Workflow, tuple[diagnostics.Diagnostic, ...]]] = (
            _cache if _cache is not None else {}
        )

    def _child(self, new_base: Path) -> Self:
        return type(self)(
            new_base,
            search_dirs=self._search_dirs,
            namespace_dirs=self._namespace_dirs,
            importers=self._importers,
            inference_policy=self._inference_policy,
            _in_progress=self._in_progress,
            _cache=self._cache,
        )

    def _dirs_for_namespace(self, namespace: str) -> tuple[Path, ...]:
        ordered: list[Path] = []
        if namespace != "global":
            ordered.extend(self._namespace_dirs.get(namespace, ()))
        ordered.append(self._base_dir)
        ordered.extend(self._namespace_dirs.get("global", ()))
        ordered.extend(self._search_dirs)
        return tuple(dict.fromkeys(ordered))

    def _file_name(self, ref: str) -> str:
        """The file a `0.2.0` reference names: its ending decides, so a native reference gains `.wic`."""
        suffix = Path(ref).suffix.lower()
        if suffix in self._importers or suffix == ".wic":
            return ref
        return f"{ref}.wic"

    def find_file(self, ref: str) -> Path | None:
        """Direct-directory file lookup for `0.2.0` callers (never recurses into subdirectories)."""
        raw = Path(self._file_name(ref))
        if raw.is_absolute():
            return raw.resolve() if raw.is_file() else None
        if len(raw.parts) >= 2 and raw.parts[0] in self._namespace_dirs:
            sub_rel = Path(*raw.parts[1:])
            for base in self._namespace_dirs[raw.parts[0]]:
                cand = base / sub_rel
                if cand.is_file():
                    return cand.resolve()
        for base in self._dirs_for_namespace("global"):
            cand = base / raw
            if cand.is_file():
                return cand.resolve()
        for ns, dirs in self._namespace_dirs.items():
            if ns == "global":
                continue
            for base in dirs:
                cand = base / raw
                if cand.is_file():
                    return cand.resolve()
        return None

    def resolve(
        self, ref: str, span: diagnostics.SourceSpan | None = None
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        """Resolve `ref` into a Kernel `Task` or `Workflow` with cycle detection (`E102`).

        Args:
            ref: File path, stem, built-in `std/` name, or Nextflow `file.nf#PROCESS` ref.
            span: Optional caller source span attached to `E102`/`E104` diagnostics.

        Returns:
            A `(target_or_none, diagnostics)` tuple.
        """
        file_ref, frag = split_nf_ref(ref)
        target_path = self.find_file(file_ref)
        if target_path is None:
            std_key = self._file_name(file_ref).removeprefix("std/").removesuffix(".wic")
            if not frag and (std_src := std.read_std_tool(std_key)) is not None:
                return wic.from_wic(std_src, path=f"std/{std_key}.wic", resolver=self)
            return None, (
                _err(
                    diagnostics.Code.E104,
                    f"Missing target {ref!r}",
                    f"Provide a valid path for {ref!r} or add its directory to search_dirs.",
                    span,
                ),
            )
        cache_key = (target_path, frag)
        if cache_key in self._cache:
            return self._cache[cache_key]
        if cache_key in self._in_progress:
            return None, (
                _err(
                    diagnostics.Code.E102,
                    f"Cyclic workflow reference involving {ref!r}",
                    "Break the cross-workflow call cycle.",
                    span,
                ),
            )

        self._in_progress.add(cache_key)
        try:
            suffix = target_path.suffix.lower()
            if suffix == ".wic":
                text = target_path.read_text(encoding="utf-8")
                obj, ds = wic.from_wic(
                    text,
                    path=str(target_path),
                    resolver=self._child(target_path.parent),
                    policy=self._inference_policy,
                )
            else:
                obj, ds = self._importers[suffix].load(target_path, ref, span)
            if not _has_errors(ds) and obj is not None:
                self._cache[cache_key] = (obj, ds)
            return obj, ds
        finally:
            self._in_progress.discard(cache_key)

    def resolve_wic_text(
        self,
        text: str,
        virtual_name: str = "workflow.wic",
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        """Parse and elaborate `.wic` text in memory against `self._base_dir`."""
        virtual_path = str(self._base_dir / virtual_name)
        return wic.from_wic(
            text,
            resolver=self,
            path=virtual_path,
            policy=self._inference_policy,
        )


def load(
    ref: str | Path,
    *,
    base_dir: Path | None = None,
    search_dirs: Sequence[Path] = (),
    namespace_dirs: Mapping[str, Sequence[Path]] | None = None,
    inference_policy: infer.InferencePolicy | None = None,
) -> LoadedTarget:
    """Load any `.wic`, `.cwl`, `.nf`, or `std/` tool/workflow into a `LoadedTarget`.

    Args:
        ref: Path, stem, or Nextflow `path/to/file.nf#PROCESS` reference.
        base_dir: Base directory for relative resolution (defaults to CWD).
        search_dirs: Extra search directories checked after `base_dir`.
        namespace_dirs: Optional namespace-keyed search directories.
        inference_policy: Optional 0.2.0 edge-inference policy.

    Returns:
        A `LoadedTarget` wrapping the elaborated Kernel `Task` or `Workflow`.

    Raises:
        SophiosError: If resolution, parsing, or static checking emits any error diagnostic.
    """
    ref_str = str(ref)
    resolver = CompositeResolver(
        base_dir=base_dir,
        search_dirs=search_dirs,
        namespace_dirs=namespace_dirs,
        inference_policy=inference_policy,
    )
    obj, ds = resolver.resolve(ref_str)
    errors = [d for d in ds if d.severity is diagnostics.Severity.ERROR]
    if errors or obj is None:
        raise diagnostics.SophiosError(errors if errors else ds)
    file_part, frag = split_nf_ref(ref_str)
    step_name = sanitize_ident(frag or Path(file_part).stem)
    notes = tuple(d for d in ds if d.severity is diagnostics.Severity.NOTE)
    return LoadedTarget(name=step_name, ref=ref_str, kernel=obj, notes=notes)
