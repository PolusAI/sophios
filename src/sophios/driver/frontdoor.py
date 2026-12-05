"""Stage 1 load & cross-dialect `run:` resolution (`CompositeResolver` and Python `load()`)."""
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Self

from sophios import diagnostics, std
from sophios.doors.cwl import CwlImporter
from sophios.doors.protocols import Importer, LoadedTarget, sanitize_ident
from sophios.kernel import abt
from sophios.surface import python_api, wic

__all__ = ["CompositeResolver", "load"]


def _err(code: diagnostics.Code, msg: str, fix: str, span: diagnostics.SourceSpan | None) -> diagnostics.Diagnostic:
    return diagnostics.Diagnostic(diagnostics.Severity.ERROR, code, msg, fix=fix, span=span)


class CompositeResolver:
    """Resolve `.wic`, `.cwl`, and packaged `std/` targets with cycle detection (`E102`)."""

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        search_dirs: Sequence[Path] = (),
        importers: Mapping[str, Importer] | None = None,
        _in_progress: set[Path] | None = None,
        _cache: dict[Path, abt.Task | abt.Workflow] | None = None,
    ) -> None:
        self._base_dir = (base_dir or Path.cwd()).resolve()
        self._search_dirs = tuple(d.resolve() for d in search_dirs)
        self._importers: dict[str, Importer] = dict(importers) if importers is not None else {".cwl": CwlImporter()}
        self._in_progress: set[Path] = _in_progress if _in_progress is not None else set()
        self._cache: dict[Path, abt.Task | abt.Workflow] = _cache if _cache is not None else {}

    def _child(self, new_base: Path) -> Self:
        return type(self)(
            new_base,
            search_dirs=self._search_dirs,
            importers=self._importers,
            _in_progress=self._in_progress,
            _cache=self._cache,
        )

    def _find_file(self, ref: str) -> Path | None:
        raw = Path(ref)
        if raw.is_absolute():
            return raw if raw.is_file() else None
        candidates = [self._base_dir / raw, *(d / raw for d in self._search_dirs)]
        for cand in candidates:
            if cand.is_file():
                return cand.resolve()
        if not raw.suffix:
            for ext in (".wic", *self._importers):
                for base in (self._base_dir, *self._search_dirs):
                    cand = base / f"{ref}{ext}"
                    if cand.is_file():
                        return cand.resolve()
        return None

    def resolve(
        self, ref: str, span: diagnostics.SourceSpan | None = None
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        """Resolve `ref` into a Kernel `Task` or `Workflow`, detecting cross-workflow call cycles."""
        if not Path(ref).suffix and (std_src := std.read_std_tool(ref)) is not None:
            return wic.from_wic(std_src, path=f"std/{ref}.wic", resolver=self)

        target_path = self._find_file(ref)
        if target_path is None:
            return None, (
                _err(
                    diagnostics.Code.E104,
                    f"Missing target {ref!r}",
                    f"Provide a valid path for {ref!r} or add its directory to search_dirs.",
                    span,
                ),
            )
        if target_path in self._cache:
            return self._cache[target_path], ()
        if target_path in self._in_progress:
            return None, (
                _err(
                    diagnostics.Code.E102,
                    f"Cyclic workflow reference involving {ref!r}",
                    "Break the cross-workflow call cycle.",
                    span,
                ),
            )

        self._in_progress.add(target_path)
        try:
            suffix = target_path.suffix.lower()
            if suffix == ".wic":
                text = target_path.read_text(encoding="utf-8")
                obj, ds = wic.from_wic(text, path=str(target_path), resolver=self._child(target_path.parent))
            elif (imp := self._importers.get(suffix)) is not None:
                obj, ds = imp.load(target_path, ref, span)
            else:
                return None, (
                    _err(
                        diagnostics.Code.E103,
                        f"Unsupported target extension {suffix!r} for {ref!r}",
                        "Reference a `.wic` or `.cwl` file.",
                        span,
                    ),
                )
            if not ds and obj is not None:
                self._cache[target_path] = obj
            return obj, ds
        finally:
            self._in_progress.discard(target_path)


def load(
    ref: str | Path,
    *,
    base_dir: Path | None = None,
    search_dirs: Sequence[Path] = (),
) -> LoadedTarget:
    """Load any `.wic`, `.cwl`, or `std/` target into a Python `CallableTarget` handle."""
    ref_str = str(ref)
    resolver = CompositeResolver(base_dir=base_dir, search_dirs=search_dirs)
    obj, ds = resolver.resolve(ref_str)
    if ds or obj is None:
        raise python_api.SurfaceError(ds[0])
    step_name = sanitize_ident(Path(ref_str).stem)
    return LoadedTarget(name=step_name, ref=ref_str, kernel=obj)
