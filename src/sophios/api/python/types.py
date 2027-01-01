"""User-facing 0.2.0 pure data types, constructors, and `Opt` sentinels."""
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import enum
import functools
import inspect
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any as TypingAny, NoReturn, Self

from sophios import diagnostics
from sophios.kernel import abt, types as ktypes
from sophios.surface import syntax, values, wic

__all__ = [
    "Any",
    "Bool",
    "Dir",
    "Enum",
    "File",
    "Float",
    "Int",
    "List",
    "Map",
    "Null",
    "Opt",
    "Record",
    "Some",
    "String",
    "Sum",
    "Unit",
    "symbol",
]

_UNSET: TypingAny = object()


def _fail(code: diagnostics.Code, message: str, fix: str) -> NoReturn:
    raise diagnostics.SophiosError(syntax.diag_err(code, message, fix))


class _NullType:
    """Explicit sentinel representing `.wic` `null` for `Opt` ports and predicates."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "Null"


Null = _NullType()


class _SomeType:
    """Key of the case that holds a value when `Step.match` takes an `Opt`; `Null` keys the absent case."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "Some"


Some = _SomeType()


class _EnumMeta(type):
    """Metaclass making `Mode(default=Mode.Fast)` produce a defaulted `_TypeSpec`."""

    _enum_type: ktypes.SumT

    def __call__(cls, *, default: TypingAny = _UNSET) -> "_TypeSpec":
        et = cls._enum_type
        if default is _UNSET:
            return _TypeSpec(et)
        val = check_python_constant(default, et)
        return _TypeSpec(et, val)

    def __or__(cls, other: "_TypeSpec | type[Enum]") -> "_TypeSpec":  # type: ignore[override]
        return _TypeSpec(cls._enum_type) | other


class Enum(metaclass=_EnumMeta):
    """Base class for strongly typed Sophios 0.2.0 `Enum` definitions.

    Subclass `Enum` and declare each member with `symbol()`. Member attributes
    can then be used as defaults, predicate operands, and `Step.match` keys without
    raw strings.

    Example::

        class Mode(Enum):
            Fast = symbol()
            Careful = symbol()

        wf_in = Inputs(mode=Mode(default=Mode.Careful))
    """

    _SYMBOL = object()
    _enum_type: ktypes.SumT

    def __new__(cls, *, default: TypingAny = _UNSET) -> "_TypeSpec":  # type: ignore[misc]
        del default
        raise NotImplementedError

    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        members = [name for name, val in cls.__dict__.items() if val is Enum._SYMBOL]
        if not members:
            _fail(diagnostics.Code.E102, f"Enum {cls.__name__} needs at least one `symbol()`", "Add `Name = symbol()`.")
        et = ktypes.enum_t(*members)
        cls._enum_type = et
        for name in members:
            setattr(cls, name, sum_case(et, name))


def symbol() -> TypingAny:
    """Declare a member symbol inside a `class MyEnum(Enum):` body.

    Returns:
        Internal sentinel converted into a typed enum case on class creation.
    """
    return Enum._SYMBOL


@dataclass(frozen=True)
class _TypeSpec:
    """Internal wrapper holding a Kernel `Type` and optional validated default `abt.Val`."""

    typ: ktypes.Type
    default: abt.Val | None = None

    def __getattr__(self, label: str) -> object:
        """A case of this type, as `Step.match` keys it (`Shape.circle`, `Opt(File).Some`)."""
        typ = vars(self).get("typ")
        if isinstance(typ, ktypes.SumT) and label in typ.arms:
            return case_keys(typ)[label]
        raise AttributeError(f"{label!r} is not a case of this type")

    def __or__(self, other: "_TypeSpec | type[Enum]") -> "_TypeSpec":
        rhs = as_type_spec(other).typ
        if isinstance(self.typ, ktypes.SumT) and syntax.is_union_sum(self.typ):
            lm: tuple[ktypes.Type, ...] = tuple(arm for _, arm in self.typ.items)
        else:
            lm = (self.typ,)
        if isinstance(rhs, ktypes.SumT) and syntax.is_union_sum(rhs):
            rm: tuple[ktypes.Type, ...] = tuple(arm for _, arm in rhs.items)
        else:
            rm = (rhs,)
        arms: dict[str, ktypes.Type] = {}
        for member in lm + rm:
            lbl = syntax.union_label(member)
            if lbl in arms:
                _fail(diagnostics.Code.E102, f"Union arms share label {lbl!r}", f"Use explicit Sum(...) for {lbl}.")
            arms[lbl] = member
        return _TypeSpec(ktypes.SumT(arms))


type TypeLike = _TypeSpec | type[Enum]


def as_type_spec(raw: TypingAny) -> _TypeSpec:
    """Convert a public `types` constructor, `_TypeSpec`, or `Enum` subclass into `_TypeSpec`."""
    if isinstance(raw, _TypeSpec):
        return raw
    if isinstance(raw, type) and issubclass(raw, Enum) and raw is not Enum:
        return _TypeSpec(raw._enum_type)
    raise TypeError(
        f"Expected a `sophios.api.python.types` specification (e.g. Int, String, File), got {raw!r}"
    )


def _reject_cwl_dict(raw: Mapping[TypingAny, TypingAny]) -> None:
    cls_val = raw.get("class")
    if cls_val in ("File", "Directory"):
        _fail(
            diagnostics.Code.E203,
            f"CWL `{cls_val}` dictionaries are not valid 0.2.0 DAG literals",
            "Pass a symbolic `File`/`Dir` port handle in the DAG and supply paths in `wf.run(inputs=...)`.",
        )
    cwl_step_keys = {"linkMerge", "pickValue", "valueFrom", "loadContents", "loadListing"}
    if any(k in raw for k in cwl_step_keys):
        _fail(
            diagnostics.Code.E203,
            "Legacy CWL StepInput dictionaries are not supported in 0.2.0",
            "Use `.each(...)`, `flatten`, `product`, or typed port bindings instead.",
        )


def _reject_sym_expr(raw: TypingAny) -> None:
    if isinstance(raw, _PredExpr):
        _fail(
            diagnostics.Code.E203,
            "Symbolic handle cannot be used as a static default or nested inside an untyped container",
            "Pass a constant value for `default=`, or bind the port directly to the symbolic handle.",
        )


def _check_python_enum(raw: TypingAny, et: ktypes.SumT) -> abt.InjVal | None:
    if isinstance(raw, _CaseToken) and raw._typ == et:
        return abt.InjVal(raw._enum_label, abt.UNIT_VAL)
    if isinstance(raw, enum.Enum) and frozenset(m.name for m in type(raw)) == frozenset(et.arms):
        return abt.InjVal(raw.name, abt.UNIT_VAL)
    return None


_PYTHON_VALUE_POLICY = values.ValuePolicy(
    check_file=lambda raw, ft: (
        abt.FileVal(raw.as_posix(), raw.name, "", ft.default_fmt, ft.enc) if isinstance(raw, Path) else None
    ),
    check_dir=lambda raw, dt: abt.DirVal(raw.as_posix(), (), dt.fmt) if isinstance(raw, Path) else None,
    check_enum=_check_python_enum,
    null_sentinel=Null,
    reject_none="`None` is not a valid 0.2.0 port binding or default",
    any_accepts_null=True,
    on_mapping=_reject_cwl_dict,
    on_value=_reject_sym_expr,
)


def check_python_constant(raw: TypingAny, expected: ktypes.Type) -> abt.Val:
    """Validate a Python constant value against `expected` under strict 0.2.0 call-site rules."""
    diags: list[diagnostics.Diagnostic] = []
    checked = values.coerce_value(raw, expected, _PYTHON_VALUE_POLICY, diags)
    if diags or checked is None:
        raise diagnostics.SophiosError(diags[0])
    return checked


class _ScalarType(_TypeSpec):
    def __call__(self, *, default: TypingAny = _UNSET) -> _TypeSpec:
        if default is _UNSET:
            return _TypeSpec(self.typ)
        return _TypeSpec(self.typ, check_python_constant(default, self.typ))


class _UnitType(_TypeSpec):
    def __call__(self) -> _TypeSpec:
        return _TypeSpec(ktypes.UNIT)


class _FileType(_TypeSpec):
    def __call__(
        self,
        *fmts: str,
        enc: ktypes.Encoding | None = None,
        companions: Sequence[str] = (),
    ) -> _TypeSpec:
        parsed: list[str] = []
        for item in fmts:
            if not isinstance(item, str):
                _fail(diagnostics.Code.E102, f"Expected format string, got {item!r}", "Pass format path strings.")
            parts = [part.strip() for part in item.split("|")]
            if any(not part for part in parts):
                _fail(diagnostics.Code.E102, f"Empty format path in {item!r}", "Use non-empty slash format paths.")
            parsed.extend(parts)
        try:
            ft = ktypes.FileT(fmts=frozenset(parsed), enc=enc, companions=frozenset(companions))
        except ValueError as exc:
            _fail(diagnostics.Code.E102, str(exc), "Check File format/encoding/companions.")
        return _TypeSpec(ft)


class _DirType(_TypeSpec):
    def __call__(
        self,
        fmt: str | None = None,
        *,
        of: TypeLike | None = None,
    ) -> _TypeSpec:
        of_t = as_type_spec(of).typ if of is not None else None
        try:
            dt = ktypes.DirT(fmt=fmt, of=of_t)
        except ValueError as exc:
            _fail(diagnostics.Code.E102, str(exc), "Specify either a format string or `of=`, not both.")
        return _TypeSpec(dt)


Bool = _ScalarType(ktypes.BOOL)
Int = _ScalarType(ktypes.INT)
Float = _ScalarType(ktypes.FLOAT)
String = _ScalarType(ktypes.STRING)
Any = _ScalarType(ktypes.ANY)
Unit = _UnitType(ktypes.UNIT)
File = _FileType(ktypes.FileT())
Dir = _DirType(ktypes.DirT())


def List(elem: TypeLike, *, default: Sequence[TypingAny] = _UNSET) -> _TypeSpec:
    """Construct an ordered homogeneous `List(elem)` type specification.

    Args:
        elem: Element type specification (for example `String`, `File`, or `Record(...)`).
        default: Optional static default sequence validated against `List(elem)`.

    Returns:
        A `_TypeSpec` representing `List(elem)`.

    Raises:
        SophiosError: With `E203` if `default` does not match `List(elem)`.
    """
    lt = ktypes.ListT(as_type_spec(elem).typ)
    if default is _UNSET:
        return _TypeSpec(lt)
    return _TypeSpec(lt, check_python_constant(default, lt))


def Map(value: TypeLike, *, default: Mapping[str, TypingAny] = _UNSET) -> _TypeSpec:
    """Construct a string-keyed homogeneous `Map(value)` type specification.

    Args:
        value: Value type specification for map entries.
        default: Optional static default mapping validated against `Map(value)`.

    Returns:
        A `_TypeSpec` representing `Map(value)`.

    Raises:
        SophiosError: With `E203` if `default` does not match `Map(value)`.
    """
    mt = ktypes.MapT(as_type_spec(value).typ)
    if default is _UNSET:
        return _TypeSpec(mt)
    return _TypeSpec(mt, check_python_constant(default, mt))


def Opt(inner: TypeLike, *, default: TypingAny = _UNSET) -> _TypeSpec:
    """Construct an optional `Opt(inner)` (`Sum(Null=Unit, Some=inner)`) type specification.

    Args:
        inner: Wrapped payload type specification.
        default: Optional static default (`types.Null` or a value matching `inner`).

    Returns:
        A `_TypeSpec` representing `Opt(inner)`.

    Raises:
        SophiosError: With `E203` if `default` is Python `None` (use `types.Null`) or
            does not match `inner`.
    """
    ot = ktypes.opt_t(as_type_spec(inner).typ)
    if default is _UNSET:
        return _TypeSpec(ot)
    return _TypeSpec(ot, check_python_constant(default, ot))


def Record(
    fields_map: Mapping[str, TypeLike] | None = None,
    /,
    *,
    default: Mapping[str, TypingAny] = _UNSET,
    **kw_fields: TypeLike,
) -> _TypeSpec:
    """Construct a closed labeled product `Record` type specification.

    Pass fields either as keyword arguments (`Record(id=String, reads=File)`) or as a
    single positional mapping (`Record({'id': String}, default={'id': 's1'})`).

    Args:
        fields_map: Optional positional mapping of field names to type specs.
        default: Optional static default dict matching every declared field.
        **kw_fields: Keyword mapping of field names to type specs.

    Returns:
        A `_TypeSpec` representing the closed `Record` type.

    Raises:
        SophiosError: With `E102` if both forms are passed or field names are invalid,
            or `E203` if `default` does not match the declared fields.
    """
    if fields_map is not None and kw_fields:
        _fail(diagnostics.Code.E102, "Pass Record fields either as a mapping or keywords", "Use one Record form.")
    raw_fields = dict(fields_map) if fields_map is not None else kw_fields
    try:
        rt = ktypes.RecordT({k: as_type_spec(v).typ for k, v in raw_fields.items()})
    except ValueError as exc:
        _fail(diagnostics.Code.E102, str(exc), "Check Record field names.")
    if default is _UNSET:
        return _TypeSpec(rt)
    return _TypeSpec(rt, check_python_constant(default, rt))


def Sum(
    arms_map: Mapping[str, TypeLike] | None = None,
    /,
    *,
    default: Mapping[str, TypingAny] = _UNSET,
    **kw_arms: TypeLike,
) -> _TypeSpec:
    """Construct a closed labeled tagged-union `Sum` type specification.

    Access individual case keys as attributes on the returned spec (for example
    `shape = Sum(circle=Float, square=Float); Step.match(..., {shape.circle: ..., shape.square: ...})`).

    Args:
        arms_map: Optional positional mapping of arm labels to payload type specs.
        default: Optional single-entry mapping `{label: payload}` used as default.
        **kw_arms: Keyword mapping of arm labels to payload type specs.

    Returns:
        A `_TypeSpec` representing the closed `Sum` type.

    Raises:
        SophiosError: With `E102` if empty or both forms are passed, or `E203` if
            `default` does not match any arm.
    """
    if arms_map is not None and kw_arms:
        _fail(diagnostics.Code.E102, "Pass Sum arms either as a mapping or keywords", "Use one Sum form.")
    raw_arms = dict(arms_map) if arms_map is not None else kw_arms
    try:
        st = ktypes.SumT({k: as_type_spec(v).typ for k, v in raw_arms.items()})
    except ValueError as exc:
        _fail(diagnostics.Code.E102, str(exc), "Provide at least one Sum arm.")
    if default is _UNSET:
        return _TypeSpec(st)
    return _TypeSpec(st, check_python_constant(default, st))


_TYPE_WORDS: dict[str, object] = {
    "Bool": Bool,
    "Int": Int,
    "Float": Float,
    "String": String,
    "Any": Any,
    "Unit": Unit,
    "File": File,
    "Dir": Dir,
    "List": List,
    "Map": Map,
    "Opt": Opt,
    "Record": Record,
    "Sum": Sum,
    "Enum": Enum,
}
"""The type word that names each arm of a union, as `syntax.union_label` spells it."""


@dataclass(frozen=True, slots=True)
class _CaseToken:
    """Static Enum or Sum case token (`Mode.Fast`, `Shape.circle`) with normal value equality."""

    _typ: ktypes.SumT
    _enum_label: str

    def __eq__(self, other: object) -> TypingAny:
        match other:
            case _PredExpr():
                return NotImplemented
            case _CaseToken(typ, label):
                return self._typ == typ and self._enum_label == label
            case _:
                return False


@functools.cache
def sum_case(sum_t: ktypes.SumT, label: str) -> _CaseToken:
    """The one object that names case `label` of an Enum or a declared `Sum`."""
    return _CaseToken(sum_t, label)


def case_keys(sum_t: ktypes.SumT) -> dict[str, object]:
    """Each case label of `sum_t` with the object Python names it by, from where the type was declared."""
    if ktypes.is_opt(sum_t):
        return {"Some": Some, "Null": Null}
    if syntax.is_union_sum(sum_t):
        return {label: _TYPE_WORDS[label] for label in sum_t.arms}
    return {label: sum_case(sum_t, label) for label in sum_t.arms}


def _fmt_pred_lit(val: object, expected: ktypes.Type) -> str:
    if val is Null:
        if ktypes.is_opt(expected):
            return "null"
        _fail(diagnostics.Code.E206, "`Null` comparison requires an Opt value", "Compare Opt values against `Null`.")
    if ktypes.is_enum(expected):
        _fail(
            diagnostics.Code.E206,
            f"Enum predicate comparison requires a typed Enum symbol, got {val!r}",
            "Compare against `Mode.Fast` rather than a string.",
        )
    match (expected, val):
        case (ktypes.BoolT(), bool()):
            return "true" if val else "false"
        case (ktypes.IntT(), int()) if not isinstance(val, bool):
            return str(val)
        case (ktypes.FloatT(), float()):
            if not math.isfinite(val):
                _fail(diagnostics.Code.E206, f"Non-finite float {val!r}", "Use a finite float.")
            return repr(val)
        case (ktypes.StringT(), str()):
            return syntax.format_quoted(val)
    _fail(
        diagnostics.Code.E206,
        f"Invalid predicate operand {val!r} for {wic.format_type(expected)}",
        "Compare matching scalar or Enum values.",
    )


def in_scope(raw: TypingAny, items: Sequence["_SymExpr"]) -> TypingAny:
    """What a value slot holds: `raw` itself, or what `raw` returns when it is a function of the items in scope.

    The function gets the items by position, so its parameter names are never read.
    """
    if not inspect.isfunction(raw):
        return raw
    count = len(inspect.signature(raw).parameters)
    if count != len(items):
        _fail(
            diagnostics.Code.E102,
            f"The function takes {count} parameter(s), but there are {len(items)} item(s) to give it",
            f"Take {len(items)} parameter(s), one per item, in the order they were named.",
        )
    return raw(*items)


class _Joinable:
    __slots__ = ()

    def __add__(self, other: "str | _SymExpr | _RuntimeHole | _JoinArg") -> "_JoinArg":
        return _join_word(self, other)

    def __radd__(self, other: "str | _SymExpr | _RuntimeHole | _JoinArg") -> "_JoinArg":
        return _join_word(other, self)


@dataclass(frozen=True, slots=True)
class _RuntimeHole(_Joinable):
    field: str


@dataclass(frozen=True, slots=True)
class _JoinArg(_Joinable):
    """Joined argv/env token combining adjacent literals and input/runtime holes (`--out={f}`)."""

    source: str
    env_source: str


def _render_join_part(part: object, *, quote: bool) -> str:
    match part:
        case str():
            if quote and (any(c.isspace() for c in part) or '"' in part):
                return syntax.format_quoted(part)
            return part.replace("{", "{{").replace("}", "}}")
        case _JoinArg(source, env_source):
            return source if quote else env_source
        case _RuntimeHole(field):
            return f"{{runtime.{field}}}"
        case _SymExpr(_pred_source=ref_name):
            return f"{{{ref_name}}}"
        case _:
            _fail(diagnostics.Code.E102, f"Cannot join {part!r} in command word",
                  "Join strings with input/runtime handles.")


def _join_word(left: object, right: object) -> _JoinArg:
    return _JoinArg(
        _render_join_part(left, quote=True) + _render_join_part(right, quote=True),
        _render_join_part(left, quote=False) + _render_join_part(right, quote=False),
    )


@dataclass(frozen=True, slots=True)
class _CmdClause:
    """Rendered `{port: ...}` argv combinator produced from an input handle."""

    source: str


type CommandArg = str | _SymExpr | _RuntimeHole | _JoinArg | _CmdClause


def render_cmd_arg(arg: CommandArg) -> str:
    """Render one Python `Tool` `command=`/`entrypoint=`/`args=` element into `0.2.0` `cmd_tpl` syntax."""
    match arg:
        case str():
            return syntax.format_quoted(arg) if ("{" in arg or "}" in arg) else syntax.format_cmd_lit(arg)
        case _RuntimeHole(field):
            return f"{{runtime.{field}}}"
        case _JoinArg(source=source) | _CmdClause(source=source):
            return source
        case _InputExpr(_pred_source=ref_name):
            return f"{{{ref_name}}}"
        case _:
            _fail(
                diagnostics.Code.E102,
                f"Invalid command argument {arg!r}",
                "Use strings, `Runtime.cores`/`Runtime.memory`, input handles, or `port.flag`/`port.opt`/`port.repeat`.",
            )


def _normalize_cmd_seq(raw: Sequence[CommandArg] | CommandArg) -> list[CommandArg]:
    if isinstance(raw, (str, _SymExpr, _RuntimeHole, _JoinArg, _CmdClause)):
        return [raw]
    return list(raw)


@dataclass(frozen=True, slots=True, eq=False)
class _PredExpr:
    """Symbolic typed predicate or indexed expression (`.when(...)`, `Step.choose`, comparisons)."""

    _typ: ktypes.Type
    _pred_source: str
    _declared: tuple[tuple[str, _TypeSpec], ...] = ()

    __hash__ = None  # type: ignore[assignment]

    if TYPE_CHECKING:
        def is_null(self) -> "_PredExpr": ...
        def len(self) -> "_PredExpr": ...
        def has(self, key: str | "_PredExpr") -> "_PredExpr": ...

    def __bool__(self) -> bool:
        raise diagnostics.SophiosError(
            syntax.diag_err(
                diagnostics.Code.E206,
                "Cannot use Python `if`/`bool()` on a symbolic value",
                "Use `.when(...)`, `Step.match(...)`, or `Step.choose(...)`.",
            )
        )

    def __getattr__(self, field: str) -> TypingAny:
        if isinstance(self._typ, ktypes.RecordT) and field in self._typ.fields:
            return _PredExpr(self._typ.fields[field], f"{self._pred_source}.{field}", self._declared)
        if field == "is_null":
            return self._is_null
        if field == "len":
            return self._len
        if field == "has":
            return self._has
        raise AttributeError(f"Unknown field {field!r} on {wic.format_type(self._typ)}")

    def __getitem__(self, index: object) -> "_PredExpr":
        if isinstance(index, str) and isinstance(self._typ, ktypes.RecordT) and index in self._typ.fields:
            return _PredExpr(self._typ.fields[index], f"{self._pred_source}.{index}", self._declared)
        src = self._pred_source
        if isinstance(self._typ, ktypes.ListT):
            if isinstance(index, _PredExpr):
                if index._typ != ktypes.INT:
                    _fail(diagnostics.Code.E206,
                          f"List index must be Int, got {wic.format_type(index._typ)}", "Index Lists by Int.")
                idx_s = index._pred_source
            elif isinstance(index, int) and not isinstance(index, bool):
                idx_s = str(index)
            else:
                _fail(diagnostics.Code.E206, f"List index must be Int, got {index!r}", "Index Lists by Int.")
            return self._predicate(self._typ.elem, f"{src}[{idx_s}]", index)
        if isinstance(self._typ, ktypes.MapT):
            if isinstance(index, _PredExpr):
                if index._typ != ktypes.STRING:
                    _fail(diagnostics.Code.E206,
                          f"Map key must be String, got {wic.format_type(index._typ)}", "Index Maps by String.")
                key_s = index._pred_source
            elif isinstance(index, str):
                key_s = syntax.format_quoted(index)
            else:
                _fail(diagnostics.Code.E206, f"Map key must be String, got {index!r}", "Index Maps by String.")
            return self._predicate(self._typ.value, f"{src}[{key_s}]", index)
        _fail(
            diagnostics.Code.E206,
            f"Indexing `[...]` requires List or Map, got {wic.format_type(self._typ)}",
            "Index only `List` or `Map` values in predicates.",
        )

    def _predicate(self, typ: ktypes.Type, source: str, other: object) -> "_PredExpr":
        """A predicate over this expression and `other`, keeping the workflow inputs both read."""
        declared = self._declared + other._declared if isinstance(other, _PredExpr) else self._declared
        return _PredExpr(typ, source, declared)

    def _bool_src(self) -> str:
        if self._typ != ktypes.BOOL:
            _fail(
                diagnostics.Code.E206,
                f"Predicate requires Bool, got {wic.format_type(self._typ)}",
                "Provide a Bool comparison or Bool port.",
            )
        return self._pred_source

    def _eq_cmp(self, op: str, other: object) -> "_PredExpr":
        if other is None:
            _fail(
                diagnostics.Code.E206,
                "Cannot compare symbolic value with Python `None`",
                "Compare `Opt` values against `types.Null` or call `.is_null()`.",
            )
        if other is Null:
            if not ktypes.is_opt(self._typ):
                _fail(diagnostics.Code.E206, "`Null` comparison requires an Opt value", "Use `Null` only on `Opt(...)`.")
            return self._predicate(ktypes.BOOL, f"({self._pred_source} {op} null)", other)
        if isinstance(other, _CaseToken):
            if other._typ != self._typ or not isinstance(self._typ, ktypes.SumT):
                _fail(
                    diagnostics.Code.E206,
                    f"`{op}` requires matching Enum or Sum types, got {wic.format_type(self._typ)} and {wic.format_type(other._typ)}",
                    "Compare a handle against cases of its own type.",
                )
            return self._predicate(ktypes.BOOL, f"({self._pred_source} {op} .{other._enum_label})", None)
        if isinstance(other, _PredExpr):
            if other._typ != self._typ or not (ktypes.is_scalar(self._typ) or ktypes.is_enum(self._typ)):
                _fail(
                    diagnostics.Code.E206,
                    f"`{op}` requires matching scalar or Enum types, got {wic.format_type(self._typ)} and {wic.format_type(other._typ)}",
                    "Compare matching Bool, Int, Float, String, or Enum values.",
                )
            return self._predicate(ktypes.BOOL, f"({self._pred_source} {op} {other._pred_source})", other)
        if not (ktypes.is_scalar(self._typ) or ktypes.is_enum(self._typ)):
            _fail(
                diagnostics.Code.E206,
                f"`{op}` requires scalar or Enum operands, got {wic.format_type(self._typ)}",
                "Compare scalar fields or `Opt` against `Null`.",
            )
        rsrc = _fmt_pred_lit(other, self._typ)
        return self._predicate(ktypes.BOOL, f"({self._pred_source} {op} {rsrc})", other)

    def _ord_cmp(self, op: str, other: object) -> "_PredExpr":
        if self._typ not in (ktypes.INT, ktypes.FLOAT):
            _fail(
                diagnostics.Code.E206,
                f"`{op}` requires Int or Float operands, got {wic.format_type(self._typ)}",
                "Ordering comparisons (`<`, `<=`, `>`, `>=`) are defined on Int and Float only.",
            )
        if isinstance(other, _PredExpr):
            if other._typ != self._typ:
                _fail(
                    diagnostics.Code.E206,
                    f"`{op}` requires matching types, got {wic.format_type(self._typ)} and {wic.format_type(other._typ)}",
                    "Compare Int with Int or Float with Float.",
                )
            rsrc = other._pred_source
        else:
            rsrc = _fmt_pred_lit(other, self._typ)
        return self._predicate(ktypes.BOOL, f"({self._pred_source} {op} {rsrc})", other)

    def _is_null(self) -> "_PredExpr":
        """Return predicate testing whether an `Opt(T)` handle is `Null`."""
        return self._eq_cmp("==", Null)

    def _len(self) -> "_PredExpr":
        """Return symbolic `Int` length of a `List` or `Map` handle inside a predicate."""
        if not isinstance(self._typ, (ktypes.ListT, ktypes.MapT)):
            _fail(
                diagnostics.Code.E206,
                f"`.len()` requires List or Map, got {wic.format_type(self._typ)}",
                "Call `.len()` only on `List` or `Map` handles in predicates.",
            )
        return self._predicate(ktypes.INT, f"len({self._pred_source})", None)

    def _has(self, key: object) -> "_PredExpr":
        """Return symbolic `Bool` membership test for a `String` key in a `Map` handle."""
        if not isinstance(self._typ, ktypes.MapT):
            _fail(
                diagnostics.Code.E206,
                f"`.has(...)` requires Map, got {wic.format_type(self._typ)}",
                "Call `.has(...)` only on `Map` handles in predicates.",
            )
        if isinstance(key, _PredExpr):
            if key._typ != ktypes.STRING:
                _fail(
                    diagnostics.Code.E206,
                    f"`.has(...)` key must be String, got {wic.format_type(key._typ)}",
                    "Pass a String key to `.has(...)`.",
                )
            key_s = key._pred_source
        elif isinstance(key, str):
            key_s = syntax.format_quoted(key)
        else:
            _fail(
                diagnostics.Code.E206,
                f"`.has(...)` key must be String, got {key!r}",
                "Pass a String key to `.has(...)`.",
            )
        return self._predicate(ktypes.BOOL, f"has({self._pred_source}, {key_s})", key)

    def __and__(self, other: "_PredExpr") -> "_PredExpr":
        if not isinstance(other, _PredExpr):
            _fail(diagnostics.Code.E206, "`&` requires two symbolic Bool predicates", "Combine two Bool predicates.")
        return self._predicate(ktypes.BOOL, f"({self._bool_src()} and {other._bool_src()})", other)

    def __or__(self, other: "_PredExpr") -> "_PredExpr":
        if not isinstance(other, _PredExpr):
            _fail(diagnostics.Code.E206, "`|` requires two symbolic Bool predicates", "Combine two Bool predicates.")
        return self._predicate(ktypes.BOOL, f"({self._bool_src()} or {other._bool_src()})", other)

    def __invert__(self) -> "_PredExpr":
        return self._predicate(ktypes.BOOL, f"(not {self._bool_src()})", None)

    def __eq__(self, other: object) -> TypingAny:
        return self._eq_cmp("==", other)

    def __ne__(self, other: object) -> TypingAny:
        return self._eq_cmp("!=", other)

    def __lt__(self, other: object) -> "_PredExpr":
        return self._ord_cmp("<", other)

    def __le__(self, other: object) -> "_PredExpr":
        return self._ord_cmp("<=", other)

    def __gt__(self, other: object) -> "_PredExpr":
        return self._ord_cmp(">", other)

    def __ge__(self, other: object) -> "_PredExpr":
        return self._ord_cmp(">=", other)


@dataclass(frozen=True, slots=True, eq=False)
class _SymExpr(_PredExpr, _Joinable):
    """Named data handle referencing a workflow/tool input port, step output, or loop item."""

    @property
    def _ref_name(self) -> str:
        return self._pred_source

    def __getattr__(self, field: str) -> TypingAny:
        projected = wic.project_output_type(self._typ, field)
        if projected is not None:
            return type(self)(projected, f"{self._ref_name}.{field}", self._declared)
        is_file_name = isinstance(self._typ, ktypes.FileT) and field in ("basename", "nameroot", "nameext")
        is_path_bn = field == "basename" and ktypes.is_file_or_dir(self._typ)
        if is_file_name or is_path_bn:
            return type(self)(ktypes.STRING, f"{self._ref_name}.{field}", self._declared)
        return _PredExpr.__getattr__(self, field)

    def __getitem__(self, index: object) -> _PredExpr:
        if isinstance(index, str):
            projected = wic.project_output_type(self._typ, index)
            if projected is not None:
                return type(self)(projected, f"{self._ref_name}.{index}", self._declared)
        return _PredExpr.__getitem__(self, index)


@dataclass(frozen=True, slots=True, eq=False)
class _InputExpr(_SymExpr):
    """Input port handle exposing `Tool(command=...)` argv combinators."""

    def flag(self, *words: CommandArg) -> _CmdClause:
        """Emit `words` in `Tool(command=...)` when this `Bool` or `Opt(Bool)` input is true."""
        is_opt_bool = ktypes.is_opt(self._typ) and self._typ.arms["Some"] == ktypes.BOOL
        if self._typ != ktypes.BOOL and not is_opt_bool:
            _fail(
                diagnostics.Code.E203,
                f"`.flag()` requires Bool or Opt(Bool), got {wic.format_type(self._typ)}",
                "Use `.opt(...)` for non-Bool optional ports.",
            )
        if not words:
            _fail(diagnostics.Code.E102, "`.flag()` requires at least one argument word",
                  "Pass e.g. `inp.quiet.flag('--quiet')`.")
        rendered = " ".join(render_cmd_arg(w) for w in words)
        return _CmdClause(f"{{{self._ref_name}: {rendered}}}")

    def opt(self, *words: CommandArg | Callable[[Self], Sequence[CommandArg] | CommandArg]) -> _CmdClause:
        """Emit `words`, then the value, when this `Opt(T)` input has one.

        A single function of the value instead looks inside it and returns the words.
        """
        if not ktypes.is_opt(self._typ):
            _fail(
                diagnostics.Code.E203,
                f"`.opt()` requires Opt(T), got {wic.format_type(self._typ)}",
                "Wrap the input type in `Opt(...)`.",
            )
        return self._clause(self._ref_name, self._typ.arms["Some"], words)

    def repeat(self, *words: CommandArg | Callable[[Self], Sequence[CommandArg] | CommandArg]) -> _CmdClause:
        """Emit `words`, then the item, once per item of this `List(T)` input.

        A single function of the item instead looks inside it and returns the words.
        """
        if not isinstance(self._typ, ktypes.ListT):
            _fail(
                diagnostics.Code.E203,
                f"`.repeat()` requires List(T), got {wic.format_type(self._typ)}",
                "Declare the input as `List(...)`.",
            )
        return self._clause(self._ref_name, self._typ.elem, words)

    def _clause(
        self,
        ref: str,
        item_t: ktypes.Type,
        words: Sequence[CommandArg | Callable[[Self], Sequence[CommandArg] | CommandArg]],
    ) -> _CmdClause:
        """The `{port: ...}` clause for `.opt` or `.repeat`; inside it the port's own name is the item.

        The item goes after the words unless a word is a function of it, which places it itself.
        """
        item = type(self)(item_t, ref)
        body: list[CommandArg] = []
        for word in words:
            body.extend(_normalize_cmd_seq(in_scope(word, [item])))
        if all(not inspect.isfunction(word) for word in words):
            body.append(item)
        if not body:
            _fail(diagnostics.Code.E102, "The clause has no words", "Return one or more argv words from the function.")
        rendered = " ".join(render_cmd_arg(w) for w in body)
        return _CmdClause(f"{{{ref}: {rendered}}}")
