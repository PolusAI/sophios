"""Core types and pure File/Dir metadata refinement for the Sophios Kernel.

Pure Python standard library: zero YAML, zero I/O, zero target or runner imports.
Strict type equality (`==`) governs all Core Kernel typing rules; `refines()` is
used solely by `widen` for erasable File/Dir metadata refinement.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, TypeAlias, TypeVar

_V = TypeVar("_V")

Encoding: TypeAlias = Literal["gzip", "bgzip", "zstd"]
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
    """File type with optional slash-path format, encoding, and plain-suffix companions."""

    fmt: str | None = None
    enc: Encoding | None = None
    companions: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if self.fmt is not None and not self.fmt:
            raise ValueError("FileT.fmt must be None or a non-empty slash path")
        if self.enc is not None and self.enc not in VALID_ENCODINGS:
            raise ValueError(f"Unsupported FileT.enc: {self.enc!r}")
        if any(not suffix for suffix in self.companions):
            raise ValueError("FileT.companions entries must be non-empty suffixes")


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


def canonical_pairs(
    raw: Mapping[str, _V] | tuple[tuple[str, _V], ...],
    owner: str,
    *,
    non_empty: bool = False,
) -> tuple[tuple[str, _V], ...]:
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


Type: TypeAlias = BoolT | IntT | FloatT | StringT | FileT | DirT | ListT | MapT | RecordT | SumT | AnyT

BOOL = BoolT()
INT = IntT()
FLOAT = FloatT()
STRING = StringT()
ANY = AnyT()
UNIT = RecordT(())


def opt_t(elem: Type) -> SumT:
    """Construct canonical Opt(elem) := Sum({Null: Unit, Some: elem})."""
    return SumT((("Null", UNIT), ("Some", elem)))


def enum_t(*labels: str) -> SumT:
    """Construct canonical Enum(C1, ..., Cn) := Sum({Ci: Unit})."""
    return SumT(tuple((label, UNIT) for label in labels))


def is_scalar(typ: Type) -> bool:
    """Return True if typ is one of the four strict scalar types."""
    return isinstance(typ, (BoolT, IntT, FloatT, StringT))


def is_enum(typ: Type) -> bool:
    """Return True if typ is a Sum whose arms all carry Unit payload."""
    return isinstance(typ, SumT) and all(payload == UNIT for _, payload in typ.items)


def is_opt(typ: Type) -> bool:
    """Return True if typ is canonical Opt(tau) := Sum({Null: Unit, Some: tau})."""
    return isinstance(typ, SumT) and set(typ.arms) == {"Null", "Some"} and typ.arms["Null"] == UNIT


def subformat(specific: str | None, general: str | None) -> bool:
    """Slash-segment prefix check on hierarchical format paths."""
    if general is None:
        return True
    if specific is None:
        return False
    spec_parts = specific.split("/")
    gen_parts = general.split("/")
    return len(spec_parts) >= len(gen_parts) and spec_parts[:len(gen_parts)] == gen_parts


def refines(specific: Type, general: Type) -> bool:
    """Return True iff specific refines general solely via erasable File/Dir metadata."""
    if specific == general:
        return True
    match (specific, general):
        case (FileT(f1, e1, c1), FileT(f2, e2, c2)):
            return subformat(f1, f2) and (e2 is None or e1 == e2) and c2 <= c1
        case (DirT(f1, of1), DirT(f2, of2)):
            of_ok = of2 is None or (of1 is not None and refines(of1, of2))
            return subformat(f1, f2) and of_ok
        case (ListT(a), ListT(b)) | (MapT(a), MapT(b)):
            return refines(a, b)
        case (RecordT(a), RecordT(b)) | (SumT(a), SumT(b)):
            return len(a) == len(b) and all(k1 == k2 and refines(t1, t2) for (k1, t1), (k2, t2) in zip(a, b))
        case _:
            return False
