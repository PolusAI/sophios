"""Core types and pure File/Dir metadata refinement for the Sophios Kernel.

Pure Python standard library: zero YAML, zero I/O, zero target or runner imports.
Strict type equality (`==`) governs all Core Kernel typing rules; `refines()` is
used solely by `widen` for erasable File/Dir metadata refinement.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, TypeGuard

type Encoding = Literal["gzip", "bgzip", "zstd"]
type Type = BoolT | IntT | FloatT | StringT | FileT | DirT | ListT | MapT | RecordT | SumT | AnyT
VALID_ENCODINGS: frozenset[str] = frozenset(("gzip", "bgzip", "zstd"))


@dataclass(frozen=True, slots=True)
class BoolT:
    """Strict boolean scalar type."""


@dataclass(frozen=True, slots=True)
class IntT:
    """Exact mathematical integer type (Z)."""


@dataclass(frozen=True, slots=True)
class FloatT:
    """Finite IEEE-754 binary64 floating-point type."""


@dataclass(frozen=True, slots=True)
class StringT:
    """Unicode string scalar type."""


@dataclass(frozen=True, slots=True)
class FileT:
    """File type with optional slash-path format set, encoding, and plain-suffix companions."""

    fmts: frozenset[str] = frozenset()
    enc: Encoding | None = None
    companions: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if any(not fmt for fmt in self.fmts):
            raise ValueError("FileT.fmts entries must be non-empty slash paths")
        if self.enc is not None and self.enc not in VALID_ENCODINGS:
            raise ValueError(f"Unsupported FileT.enc: {self.enc!r}")
        if any(not suffix for suffix in self.companions):
            raise ValueError("FileT.companions entries must be non-empty suffixes")
        if len(self.fmts) > 1:
            minimal = frozenset(
                f for f in self.fmts if not any(other != f and subformat(f, other) for other in self.fmts)
            )
            if minimal != self.fmts:
                object.__setattr__(self, "fmts", minimal)

    @property
    def fmt(self) -> str | None:
        """Single format path when `fmts` has cardinality 1, else None."""
        return next(iter(self.fmts)) if len(self.fmts) == 1 else None

    @property
    def default_fmt(self) -> str | None:
        """Canonical representative format for literal coercion (minimum sorted format, or None)."""
        return min(self.fmts) if self.fmts else None


@dataclass(frozen=True, slots=True)
class DirT:
    """Directory type carrying either a format path or a homogeneous element type, never both."""

    fmt: str | None = None
    of: Type | None = None

    def __post_init__(self) -> None:
        if self.fmt is not None and not self.fmt:
            raise ValueError("DirT.fmt must be None or a non-empty slash path")
        if self.fmt is not None and self.of is not None:
            raise ValueError("DirT cannot specify both fmt and of")


@dataclass(frozen=True, slots=True)
class ListT:
    """Ordered homogeneous sequence type."""

    elem: Type


@dataclass(frozen=True, slots=True)
class MapT:
    """String-keyed homogeneous map type."""

    value: Type


def canonical_pairs[V](
    raw: Mapping[str, V] | tuple[tuple[str, V], ...],
    owner: str,
    *,
    non_empty: bool = False,
) -> tuple[tuple[str, V], ...]:
    """Validate distinct names and sort (name, value) pairs canonically."""
    pairs = tuple(raw.items()) if isinstance(raw, Mapping) else tuple(raw)
    if non_empty and not pairs:
        raise ValueError(f"{owner} must declare at least one entry")
    if len(pairs) != len({name for name, _ in pairs}):
        raise ValueError(f"{owner} names must be distinct")
    return tuple(sorted(pairs, key=lambda pair: pair[0]))


@dataclass(frozen=True, slots=True)
class RecordT:
    """Closed labeled product type (canonicalized by sorted field names for exact equality)."""

    items: tuple[tuple[str, Type], ...]

    def __init__(self, fields: Mapping[str, Type] | tuple[tuple[str, Type], ...] = ()) -> None:
        object.__setattr__(self, "items", canonical_pairs(fields, "RecordT"))

    @property
    def fields(self) -> Mapping[str, Type]:
        """Read-only mapping from field name to field type."""
        return MappingProxyType(dict(self.items))


@dataclass(frozen=True, slots=True)
class SumT:
    """Closed non-empty labeled sum type (canonicalized by sorted arm labels)."""

    items: tuple[tuple[str, Type], ...]

    def __init__(self, arms: Mapping[str, Type] | tuple[tuple[str, Type], ...]) -> None:
        object.__setattr__(self, "items", canonical_pairs(arms, "SumT", non_empty=True))

    @property
    def arms(self) -> Mapping[str, Type]:
        """Read-only mapping from arm label to payload type."""
        return MappingProxyType(dict(self.items))


@dataclass(frozen=True, slots=True)
class AnyT:
    """Dynamic type for Opaque foreign boundaries only (strict Any == Any)."""


BOOL = BoolT()
INT = IntT()
FLOAT = FloatT()
STRING = StringT()
ANY = AnyT()
UNIT = RecordT(())


def file_t(
    *fmts: str,
    enc: Encoding | None = None,
    companions: frozenset[str] = frozenset(),
) -> FileT:
    """Construct a `FileT` from zero or more slash-path formats."""
    return FileT(frozenset(fmts), enc, companions)


def opt_t(elem: Type) -> SumT:
    """Construct canonical Opt(elem) := Sum({Null: Unit, Some: elem})."""
    return SumT((("Null", UNIT), ("Some", elem)))


def enum_t(*labels: str) -> SumT:
    """Construct canonical Enum(C1, ..., Cn) := Sum({Ci: Unit})."""
    return SumT(tuple((label, UNIT) for label in labels))


def is_scalar(typ: Type) -> bool:
    """Return True if typ is one of the four strict scalar types."""
    return isinstance(typ, (BoolT, IntT, FloatT, StringT))


def is_enum(typ: Type | None) -> TypeGuard[SumT]:
    """Return True if typ is a Sum whose arms all carry Unit payload."""
    return isinstance(typ, SumT) and all(payload == UNIT for _, payload in typ.items)


def is_opt(typ: Type | None) -> TypeGuard[SumT]:
    """Return True if typ is canonical Opt(tau) := Sum({Null: Unit, Some: tau})."""
    return isinstance(typ, SumT) and set(typ.arms) == {"Null", "Some"} and typ.arms["Null"] == UNIT


def opt_elem(typ: Type | None) -> Type | None:
    """Return `tau` when `typ` is canonical `Opt(tau)`, else `None`."""
    return typ.arms["Some"] if is_opt(typ) else None


def contains_path(typ: Type, *, include_any: bool = False) -> bool:
    """Return True iff `typ` is or recursively contains `File`, `Dir` (or `Any` if `include_any`)."""
    match typ:
        case FileT() | DirT():
            return True
        case AnyT():
            return include_any
        case ListT(elem) | MapT(elem):
            return contains_path(elem, include_any=include_any)
        case RecordT(items) | SumT(items):
            return any(contains_path(t, include_any=include_any) for _, t in items)
        case _:
            return False


def is_file_or_dir(typ: Type | None) -> bool:
    """Return True iff `typ` is `File`, `Dir`, or the union `File | Dir`."""
    if isinstance(typ, (FileT, DirT)):
        return True
    if isinstance(typ, SumT) and len(typ.items) == 2:
        arms = dict(typ.items)
        return set(arms) == {"File", "Dir"} and isinstance(arms["File"], FileT) and isinstance(arms["Dir"], DirT)
    return False


def subformat(specific: str | None, general: str | None) -> bool:
    """Slash-segment prefix check on hierarchical format paths."""
    if general is None:
        return True
    if specific is None:
        return False
    spec_parts = specific.split("/")
    gen_parts = general.split("/")
    return len(spec_parts) >= len(gen_parts) and spec_parts[:len(gen_parts)] == gen_parts


def subformats(specific: frozenset[str], general: frozenset[str]) -> bool:
    """Return True iff every format in `specific` refines at least one format in `general`."""
    if not general:
        return True
    if not specific:
        return False
    return all(any(subformat(sf, gf) for gf in general) for sf in specific)


def refines(specific: Type, general: Type) -> bool:
    """Return True iff specific refines general solely via erasable File/Dir metadata."""
    if specific == general:
        return True
    match (specific, general):
        case (FileT(f1, e1, c1), FileT(f2, e2, c2)):
            return subformats(f1, f2) and (e2 is None or e1 == e2) and c2 <= c1
        case (DirT(f1, of1), DirT(f2, of2)):
            of_ok = of2 is None or (of1 is not None and refines(of1, of2))
            return subformat(f1, f2) and of_ok
        case (ListT(a), ListT(b)) | (MapT(a), MapT(b)):
            return refines(a, b)
        case (RecordT(a), RecordT(b)) | (SumT(a), SumT(b)):
            return len(a) == len(b) and all(k1 == k2 and refines(t1, t2) for (k1, t1), (k2, t2) in zip(a, b))
        case _:
            return False
