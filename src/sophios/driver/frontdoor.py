"""Stage 1 load & cross-dialect `run:` resolution (`CompositeResolver` and Python `load()`)."""
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Self

import yaml

from sophios import diagnostics, std
from sophios.doors import legacy
from sophios.doors.cwl import CwlImporter
from sophios.doors.legacy.infer import ConverterSpec
from sophios.doors.legacy.parse import extract_cwl_doc_port_formats, read_cwl_port_formats
from sophios.doors.legacy.wire import OverrideLayer, RealtimeDecl, ResolvedTarget, kernel_port_metas
from sophios.doors.nextflow import NextflowImporter, split_nf_ref
from sophios.doors.protocols import Importer, LoadedTarget, sanitize_ident
from sophios.kernel import abt
from sophios.surface import infer, wic

__all__ = ["CompositeResolver", "load"]


def _err(code: diagnostics.Code, msg: str, fix: str, span: diagnostics.SourceSpan | None) -> diagnostics.Diagnostic:
    return diagnostics.Diagnostic(diagnostics.Severity.ERROR, code, msg, fix=fix, span=span)


def _has_errors(diags: tuple[diagnostics.Diagnostic, ...]) -> bool:
    return any(d.severity is diagnostics.Severity.ERROR for d in diags)


def _effective_inference_policy(
    inference_policy: infer.InferencePolicy | None,
    legacy_policy: legacy.InferencePolicy | None,
) -> infer.InferencePolicy:
    if inference_policy is not None:
        return inference_policy
    if legacy_policy is not None:
        return infer.InferencePolicy(
            disabled=legacy_policy.disabled,
            strict=legacy_policy.strict,
            use_naming_conventions=legacy_policy.use_naming_conventions,
            renaming_conventions=legacy_policy.renaming_conventions,
            insert_steps_automatically=legacy_policy.insert_steps_automatically,
            format_rules=legacy_policy.format_rules,
        )
    return infer.InferencePolicy()


class CompositeResolver:
    """Resolve `0.2.0` `.wic`, quarantined `0.0.1` `.wic`, `.cwl`, `.nf`, and `std/` targets with cycle detection (`E102`)."""

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        search_dirs: Sequence[Path] = (),
        namespace_dirs: Mapping[str, Sequence[Path]] | None = None,
        importers: Mapping[str, Importer] | None = None,
        legacy_policy: legacy.InferencePolicy | None = None,
        inference_policy: infer.InferencePolicy | None = None,
        exclude_dir: Path | None = None,
        _in_progress: set[tuple[Path, str]] | None = None,
        _cache: dict[tuple[Path, str], tuple[abt.Task | abt.Workflow,
                                             tuple[diagnostics.Diagnostic, ...]]] | None = None,
        _legacy_cache: dict[tuple[Path, str | None], tuple[ResolvedTarget, tuple[diagnostics.Diagnostic, ...]]]
        | None = None,
        _dir_index: dict[Path, tuple[dict[str, Path], dict[str, Path]]] | None = None,
        _declarations: list[RealtimeDecl] | None = None,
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
        self._legacy_policy = legacy_policy
        self._inference_policy = inference_policy
        self._exclude_dir = exclude_dir.resolve() if exclude_dir is not None else None
        self._in_progress: set[tuple[Path, str]] = _in_progress if _in_progress is not None else set()
        self._cache: dict[tuple[Path, str], tuple[abt.Task | abt.Workflow, tuple[diagnostics.Diagnostic, ...]]] = (
            _cache if _cache is not None else {}
        )
        self._legacy_cache: dict[
            tuple[Path, str | None], tuple[ResolvedTarget, tuple[diagnostics.Diagnostic, ...]]
        ] = _legacy_cache if _legacy_cache is not None else {}
        self._dir_index: dict[Path, tuple[dict[str, Path], dict[str, Path]]] = (
            _dir_index if _dir_index is not None else {}
        )
        self._declarations: list[RealtimeDecl] = _declarations if _declarations is not None else []

    @property
    def declarations(self) -> tuple[RealtimeDecl, ...]:
        """Real-time `cwl_subinterpreter` declarations collected from any resolved 0.0.1 workflow."""
        return tuple(self._declarations)

    def _child(self, new_base: Path) -> Self:
        return type(self)(
            new_base,
            search_dirs=self._search_dirs,
            namespace_dirs=self._namespace_dirs,
            importers=self._importers,
            legacy_policy=self._legacy_policy,
            inference_policy=self._inference_policy,
            exclude_dir=self._exclude_dir,
            _in_progress=self._in_progress,
            _cache=self._cache,
            _legacy_cache=self._legacy_cache,
            _dir_index=self._dir_index,
            _declarations=self._declarations,
        )

    def _dirs_for_namespace(self, namespace: str) -> tuple[Path, ...]:
        ordered: list[Path] = []
        if namespace != "global":
            ordered.extend(self._namespace_dirs.get(namespace, ()))
        ordered.append(self._base_dir)
        ordered.extend(self._namespace_dirs.get("global", ()))
        ordered.extend(self._search_dirs)
        return tuple(dict.fromkeys(ordered))

    def _index_dir(self, directory: Path) -> tuple[dict[str, Path], dict[str, Path]]:
        """Build lazy `(by_name, by_stem)` indices where `.cwl` wins over `.wic` on bare stems."""
        if directory in self._dir_index:
            return self._dir_index[directory]
        by_name: dict[str, Path] = {}
        by_stem: dict[str, Path] = {}
        if directory.is_dir():
            exts = {".wic", *self._importers}
            excl = (
                self._exclude_dir
                if (self._exclude_dir is not None and self._exclude_dir != directory.resolve())
                else None
            )
            files = sorted(
                (
                    p
                    for p in directory.rglob("*")
                    if p.is_file()
                    and p.suffix.lower() in exts
                    and "biobb_md" not in p.parts
                    and "autogenerated" not in p.parts
                    and (excl is None or (p.resolve() != excl and excl not in p.resolve().parents))
                ),
                key=lambda p: (0 if p.suffix.lower() != ".wic" else 1, len(p.relative_to(directory).parts), str(p)),
            )
            for fpath in files:
                resolved = fpath.resolve()
                by_name.setdefault(fpath.name, resolved)
                by_stem.setdefault(fpath.stem, resolved)
        self._dir_index[directory] = (by_name, by_stem)
        return by_name, by_stem

    def _file_name(self, ref: str) -> str:
        """The file a `0.2.0` reference names: its ending decides, so a native reference gains `.wic`."""
        suffix = Path(ref).suffix.lower()
        if suffix in self._importers or suffix == ".wic":
            return ref
        return f"{ref}.wic"

    def _find_file(self, ref: str) -> Path | None:
        """Direct-directory file lookup for `0.2.0` callers (never recurses into subdirectories)."""
        raw = Path(self._file_name(ref))
        if raw.is_absolute():
            return raw.resolve() if raw.is_file() else None
        for base in self._dirs_for_namespace("global"):
            cand = base / raw
            if cand.is_file():
                return cand.resolve()
        return None

    def _find_legacy_file(self, ref: str, namespace: str = "global") -> Path | None:
        """Quarantined `0.0.1` lookup: `.cwl` before `.wic`, with recursive `_index_dir` fallback."""
        raw = Path(ref)
        if raw.is_absolute():
            return raw.resolve() if raw.is_file() else None
        dirs = self._dirs_for_namespace(namespace)
        if raw.suffix:
            for base in dirs:
                cand = base / raw
                if cand.is_file():
                    return cand.resolve()
            if "/" not in ref and "\\" not in ref:
                for base in dirs:
                    by_name, _ = self._index_dir(base)
                    if ref in by_name:
                        return by_name[ref]
            return None

        # In 0.0.1, a `.cwl` tool of a bare stem always wins over a `.wic` workflow of the same stem.
        for ext in self._importers:
            for base in dirs:
                cand = base / f"{ref}{ext}"
                if cand.is_file():
                    return cand.resolve()
        if "/" not in ref and "\\" not in ref:
            for base in dirs:
                _, by_stem = self._index_dir(base)
                if ref in by_stem and by_stem[ref].suffix.lower() != ".wic":
                    return by_stem[ref]
        for base in dirs:
            cand = base / f"{ref}.wic"
            if cand.is_file():
                return cand.resolve()
        if "/" not in ref and "\\" not in ref:
            for base in dirs:
                _, by_stem = self._index_dir(base)
                if ref in by_stem:
                    return by_stem[ref]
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
        target_path = self._find_file(file_ref)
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
                dialect = legacy.peek_wic_dialect(text, path=str(target_path))
                if dialect == "0.0.1":
                    lres = legacy.load_legacy_wic(
                        text,
                        str(target_path),
                        self._child(target_path.parent),
                        policy=self._legacy_policy,
                        is_root=True,
                    )
                    self._declarations.extend(lres.declarations)
                    obj: abt.Task | abt.Workflow | None = lres.workflow
                    ds = lres.diagnostics
                elif dialect == "0.1.0":
                    return None, (
                        _err(
                            diagnostics.Code.E102,
                            f"Unshipped 0.1.0 `command:` syntax in {target_path.name!r} is removed",
                            "Rewrite this tool using 0.2.0 `tool:` syntax.",
                            span or diagnostics.SourceSpan(str(target_path), 1, 1),
                        ),
                    )
                else:
                    obj, ds = wic.from_wic(
                        text,
                        path=str(target_path),
                        resolver=self._child(target_path.parent),
                        policy=_effective_inference_policy(self._inference_policy, self._legacy_policy),
                    )
            else:
                obj, ds = self._importers[suffix].load(target_path, ref, span)
            if not _has_errors(ds) and obj is not None:
                self._cache[cache_key] = (obj, ds)
            return obj, ds
        finally:
            self._in_progress.discard(cache_key)

    def resolve_legacy_target(
        self,
        ref: str,
        span: diagnostics.SourceSpan,
        *,
        namespace: str = "global",
        implementation: str | None = None,
        step_overrides: tuple[OverrideLayer, ...] = (),
    ) -> tuple[ResolvedTarget | None, tuple[diagnostics.Diagnostic, ...]]:
        """Resolve a target referenced from a quarantined 0.0.1 workflow."""
        target_path = self._find_legacy_file(ref, namespace=namespace)
        if target_path is None:
            return None, (
                _err(
                    diagnostics.Code.E104,
                    f"Missing target {ref!r}",
                    f"Provide a valid path for {ref!r} or add its directory to search_dirs.",
                    span,
                ),
            )

        cache_key = (target_path, implementation)
        prog_key = (target_path, "")
        if not step_overrides and cache_key in self._legacy_cache:
            return self._legacy_cache[cache_key]
        if prog_key in self._in_progress:
            return None, (
                _err(
                    diagnostics.Code.E102,
                    f"Cyclic workflow reference involving {ref!r}",
                    "Break the cross-workflow call cycle.",
                    span,
                ),
            )

        self._in_progress.add(prog_key)
        try:
            suffix = target_path.suffix.lower()
            if suffix == ".wic":
                text = target_path.read_text(encoding="utf-8")
                dialect = legacy.peek_wic_dialect(text, path=str(target_path))
                if dialect == "0.2.0":
                    dummy = abt.Workflow(sanitize_ident(target_path.stem), (), (), ())
                    return ResolvedTarget(sanitize_ident(target_path.stem), ref, dummy, is_v02=True), ()
                if dialect == "0.1.0":
                    return None, (
                        _err(
                            diagnostics.Code.E102,
                            f"Unshipped 0.1.0 `command:` syntax in {target_path.name!r} is removed",
                            "Rewrite this tool using 0.2.0 `tool:` syntax or a `.cwl` file.",
                            span,
                        ),
                    )
                lres = legacy.load_legacy_wic(
                    text,
                    str(target_path),
                    self._child(target_path.parent),
                    policy=self._legacy_policy,
                    implementation=implementation,
                    step_overrides=step_overrides,
                    is_root=False,
                )
                if lres.workflow is None or _has_errors(lres.diagnostics):
                    return None, lres.diagnostics
                resolved = ResolvedTarget(
                    name=sanitize_ident(target_path.stem),
                    ref=ref,
                    kernel=lres.workflow,
                    child_graph=lres.graph,
                    exported_anchors=lres.exported_anchors,
                    needed_anchors=lres.needed_anchors,
                    input_aliases=lres.input_aliases,
                    declarations=lres.declarations,
                    title=lres.title,
                )
                if not step_overrides:
                    self._legacy_cache[cache_key] = (resolved, lres.diagnostics)
                return resolved, lres.diagnostics

            if (imp := self._importers.get(suffix)) is not None:
                obj, ds = imp.load(target_path, ref, span)
                if obj is None or _has_errors(ds):
                    return None, ds
                in_fmts: dict[str, tuple[str, ...]] = {}
                out_fmts: dict[str, tuple[str, ...]] = {}
                if suffix == ".cwl":
                    in_fmts, out_fmts = read_cwl_port_formats(target_path)
                resolved = ResolvedTarget(
                    name=sanitize_ident(target_path.stem),
                    ref=ref,
                    kernel=obj,
                    in_formats=in_fmts,
                    out_formats=out_fmts,
                )
                if not step_overrides:
                    self._legacy_cache[cache_key] = (resolved, ds)
                return resolved, ds

            return None, (
                _err(
                    diagnostics.Code.E103,
                    f"Unsupported target extension {suffix!r} for {ref!r}",
                    "Reference a `.wic` or `.cwl` file.",
                    span,
                ),
            )
        finally:
            self._in_progress.discard(prog_key)

    def resolve_inline_cwl(
        self,
        raw_cwl: Mapping[str, Any],
        name: str,
        span: diagnostics.SourceSpan,
    ) -> tuple[ResolvedTarget | None, tuple[diagnostics.Diagnostic, ...]]:
        """Resolve an inline CWL `run:` mapping against `self._base_dir`."""
        cwl_imp = CwlImporter()
        clean_name = sanitize_ident(name)
        raw_yaml = yaml.safe_dump(dict(raw_cwl), sort_keys=False)
        obj, ds = cwl_imp.load_string(raw_yaml, clean_name, base_dir=self._base_dir, span=span)
        if obj is None or _has_errors(ds):
            return None, ds
        in_fmts, out_fmts = extract_cwl_doc_port_formats(raw_cwl)
        resolved = ResolvedTarget(
            name=clean_name,
            ref=name,
            kernel=obj,
            in_formats=in_fmts,
            out_formats=out_fmts,
        )
        return resolved, ds

    def resolve_wic_text(
        self,
        text: str,
        virtual_name: str = "workflow.wic",
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        """Parse and elaborate `.wic` text in memory against `self._base_dir`."""
        virtual_path = str(self._base_dir / virtual_name)
        dialect = legacy.peek_wic_dialect(text, path=virtual_path)
        if dialect == "0.0.1":
            lres = legacy.load_legacy_wic(
                text,
                virtual_path,
                self,
                policy=self._legacy_policy,
                is_root=True,
            )
            self._declarations.extend(lres.declarations)
            return lres.workflow, lres.diagnostics
        return wic.from_wic(
            text,
            resolver=self,
            path=virtual_path,
            policy=_effective_inference_policy(self._inference_policy, self._legacy_policy),
        )

    def list_converters(self, span: diagnostics.SourceSpan) -> tuple[ConverterSpec, ...]:
        """Discover `insert_steps_automatically_*` tools/workflows across search directories in sorted name order."""
        found: dict[str, Path] = {}
        for base in self._dirs_for_namespace("global"):
            _, by_stem = self._index_dir(base)
            for stem, fpath in by_stem.items():
                if stem.startswith("insert_steps_automatically_"):
                    found.setdefault(stem, fpath)

        specs: list[ConverterSpec] = []
        for stem in sorted(found):
            fpath = found[stem]
            if (fpath, "") in self._in_progress:
                continue
            res, ds = self.resolve_legacy_target(str(fpath), span)
            if res is None or res.is_v02 or _has_errors(ds):
                continue
            in_metas, out_metas = kernel_port_metas(res)
            specs.append(ConverterSpec(stem, str(fpath), res.kernel, in_metas, out_metas))
        return tuple(specs)


def load(
    ref: str | Path,
    *,
    base_dir: Path | None = None,
    search_dirs: Sequence[Path] = (),
    namespace_dirs: Mapping[str, Sequence[Path]] | None = None,
    legacy_policy: legacy.InferencePolicy | None = None,
    inference_policy: infer.InferencePolicy | None = None,
) -> LoadedTarget:
    """Load any `.wic`, `.cwl`, `.nf`, or `std/` tool/workflow into a `LoadedTarget`.

    Args:
        ref: Path, stem, or Nextflow `path/to/file.nf#PROCESS` reference.
        base_dir: Base directory for relative resolution (defaults to CWD).
        search_dirs: Extra search directories checked after `base_dir`.
        namespace_dirs: Optional namespace-keyed search directories.
        legacy_policy: Optional inference policy for legacy 0.0.1 `.wic` files.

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
        legacy_policy=legacy_policy,
        inference_policy=inference_policy,
    )
    obj, ds = resolver.resolve(ref_str)
    errors = [d for d in ds if d.severity is diagnostics.Severity.ERROR]
    if errors or obj is None:
        raise diagnostics.SophiosError(errors if errors else ds)
    file_part, frag = split_nf_ref(ref_str)
    step_name = sanitize_ident(frag or Path(file_part).stem)
    notes = tuple(d for d in ds if d.severity is diagnostics.Severity.NOTE)
    return LoadedTarget(name=step_name, ref=ref_str, kernel=obj, declarations=resolver.declarations, notes=notes)
