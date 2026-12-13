"""User-facing 0.2.0 types, port schemas, tool specs, labels, and relational combinators."""
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import functools
import inspect
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any as TypingAny, NoReturn, Self

from sophios import diagnostics
from sophios.kernel import abt, types as ktypes
from sophios.surface import lift, schema, syntax, values, wic

if TYPE_CHECKING:
    from ._model import Step

__all__ = [
    "Any",
    "Bool",
    "Dir",
    "Enum",
    "File",
    "Float",
    "Inputs",
    "Int",
    "Label",
    "Labels",
    "List",
    "Map",
    "Needs",
    "Null",
    "Opt",
    "Output",
    "Outputs",
    "Record",
    "Runtime",
    "Some",
    "Stage",
    "StageText",
    "String",
    "Sum",
    "Unit",
    "box",
    "flatten",
    "glob",
    "group_by",
    "join",
    "path",
    "product",
    "stderr",
    "stdout",
    "symbol",
    "text",
    "unbox",
    "zip",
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


@dataclass(frozen=True, slots=True)
class Label:
    """User-defined or standard step/tool scheduling and policy label."""

    name: str

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            _fail(diagnostics.Code.E102, "Label name cannot be empty", "Provide a non-empty label string.")


class Labels:
    """Built-in Sophios step and tool labels."""

    cpu = Label("cpu")
    high_cpu = Label("high_cpu")
    gpu = Label("gpu")
    high_mem = Label("high_mem")
    io = Label("io")
    converter = Label("converter")
    inference_break = Label("inference_break")


class _EnumMeta(type):
    """Metaclass making `Mode(default=Mode.Fast)` produce a defaulted `_TypeSpec`."""

    _enum_type: ktypes.SumT

    def __call__(cls, *, default: TypingAny = _UNSET) -> "_TypeSpec":
        et = cls._enum_type
        if default is _UNSET:
            return _TypeSpec(et)
        val = check_python_constant(default, et)
        return _TypeSpec(et, val)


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
            "Use `.each(...)`, `flatten`, `zip`, or typed port bindings instead.",
        )


def _reject_sym_expr(raw: TypingAny) -> None:
    if isinstance(raw, _SymExpr):
        _fail(
            diagnostics.Code.E203,
            "Symbolic handle cannot be used as a static default or nested inside an untyped container",
            "Pass a constant value for `default=`, or bind the port directly to the symbolic handle.",
        )


_PYTHON_VALUE_POLICY = values.ValuePolicy(
    check_file=lambda raw, ft: (
        abt.FileVal(raw.as_posix(), raw.name, "", ft.fmt, ft.enc) if isinstance(raw, Path) else None
    ),
    check_dir=lambda raw, dt: abt.DirVal(raw.as_posix(), (), dt.fmt) if isinstance(raw, Path) else None,
    check_enum=lambda raw, et: (
        abt.InjVal(raw.enum_label, abt.UNIT_VAL)
        if isinstance(raw, _SymExpr) and raw.enum_label is not None and raw.typ == et
        else None
    ),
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
        fmt: str | None = None,
        *,
        format: str | None = None,  # noqa: A002 — ergonomic keyword matching `.wic`
        enc: ktypes.Encoding | None = None,
        companions: Sequence[str] = (),
    ) -> _TypeSpec:
        if fmt is not None and format is not None:
            _fail(diagnostics.Code.E102, "Pass format either positionally or via `format=`", "Specify one format.")
        chosen_fmt = format if format is not None else fmt
        try:
            ft = ktypes.FileT(fmt=chosen_fmt, enc=enc, companions=frozenset(companions))
        except ValueError as exc:
            _fail(diagnostics.Code.E102, str(exc), "Check File format/encoding/companions.")
        return _TypeSpec(ft)


class _DirType(_TypeSpec):
    def __call__(
        self,
        fmt: str | None = None,
        *,
        format: str | None = None,  # noqa: A002
        of: TypeLike | None = None,
    ) -> _TypeSpec:
        if fmt is not None and format is not None:
            _fail(diagnostics.Code.E102, "Pass format either positionally or via `format=`", "Specify one format.")
        chosen_fmt = format if format is not None else fmt
        of_t = as_type_spec(of).typ if of is not None else None
        try:
            dt = ktypes.DirT(fmt=chosen_fmt, of=of_t)
        except ValueError as exc:
            _fail(diagnostics.Code.E102, str(exc), "Specify either `format` or `of=`, not both.")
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


@functools.cache
def sum_case(sum_t: ktypes.SumT, label: str) -> "_SymExpr":
    """The one object that names case `label` of an Enum or a declared `Sum`."""
    return _SymExpr(sum_t, enum_label=label)


def case_keys(sum_t: ktypes.SumT) -> dict[str, object]:
    """Each case label of `sum_t` with the object Python names it by, from where the type was declared."""
    if ktypes.is_opt(sum_t):
        return {"Some": Some, "Null": Null}
    if syntax.is_union_sum(sum_t):
        return {label: _TYPE_WORDS[label] for label in sum_t.arms}
    return {label: sum_case(sum_t, label) for label in sum_t.arms}


def _fmt_pred_lit(val: object, expected: ktypes.Type) -> str:
    if val is Null:
        if isinstance(expected, ktypes.SumT) and ktypes.is_opt(expected):
            return "null"
        _fail(diagnostics.Code.E206, "`Null` comparison requires an Opt value", "Compare Opt values against `Null`.")
    if isinstance(expected, ktypes.SumT) and ktypes.is_enum(expected):
        _fail(
            diagnostics.Code.E206,
            f"Enum predicate comparison requires a typed Enum symbol, got {val!r}",
            "Compare against `Mode.Fast` rather than a string.",
        )
    if isinstance(expected, ktypes.BoolT) and isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(expected, ktypes.IntT) and isinstance(val, int) and not isinstance(val, bool):
        return str(val)
    if isinstance(expected, ktypes.FloatT) and isinstance(val, float):
        if not math.isfinite(val):
            _fail(diagnostics.Code.E206, f"Non-finite float {val!r}", "Use a finite float.")
        return repr(val)
    if isinstance(expected, ktypes.StringT) and isinstance(val, str):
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


@dataclass(frozen=True, slots=True)
class _RuntimeHole:
    field: str


class Runtime:
    """Task-only `{runtime.cores}` and `{runtime.memory}` command placeholders."""

    cores = _RuntimeHole("cores")
    memory = _RuntimeHole("memory")


@dataclass(frozen=True, slots=True)
class _CmdClause:
    """Rendered `{port: ...}` argv combinator produced from an input handle."""

    source: str


type CommandArg = str | "_SymExpr" | _RuntimeHole | _CmdClause


def render_cmd_arg(arg: CommandArg) -> str:
    """Render one Python `Tool` `command=`/`entrypoint=` element into `0.2.0` `cmd_tpl` syntax."""
    if isinstance(arg, str):
        if "{" in arg or "}" in arg:
            return syntax.format_quoted(arg)
        return syntax.format_cmd_lit(arg)
    if isinstance(arg, _RuntimeHole):
        return f"{{runtime.{arg.field}}}"
    if isinstance(arg, _CmdClause):
        return arg.source
    if isinstance(arg, _SymExpr) and arg.is_input_port and arg.ref_name is not None:
        return f"{{{arg.ref_name}}}"
    _fail(
        diagnostics.Code.E102,
        f"Invalid command argument {arg!r}",
        "Use strings, `Runtime.cores`/`Runtime.memory`, input handles, or `port.flag`/`port.opt`/`port.repeat`.",
    )


def _normalize_cmd_seq(raw: Sequence[CommandArg] | CommandArg) -> list[CommandArg]:
    if isinstance(raw, (str, _SymExpr, _RuntimeHole, _CmdClause)):
        return [raw]
    return list(raw)


@dataclass(frozen=True, slots=True)
class _SymExpr:
    """Symbolic typed handle referencing a port, binder, Enum symbol, or Bool predicate."""

    typ: ktypes.Type
    ref_name: str | None = None
    enum_label: str | None = None
    pred_source: str | None = None
    is_input_port: bool = False
    declared: tuple[tuple[str, _TypeSpec], ...] = ()

    def __bool__(self) -> bool:
        raise diagnostics.SophiosError(
            syntax.diag_err(
                diagnostics.Code.E206,
                "Cannot use Python `if`/`bool()` on a symbolic value",
                "Use `.when(...)`, `Step.match(...)`, or `Step.choose(...)`.",
            )
        )

    def __getattr__(self, field: str) -> Self:
        if self.ref_name is not None:
            if isinstance(self.typ, ktypes.RecordT) and field in self.typ.fields:
                return type(self)(
                    self.typ.fields[field],
                    ref_name=f"{self.ref_name}.{field}",
                    is_input_port=self.is_input_port,
                    declared=self.declared,
                )
            is_file_name = isinstance(self.typ, ktypes.FileT) and field in ("basename", "nameroot", "nameext")
            is_dir_name = isinstance(self.typ, ktypes.DirT) and field == "basename"
            if is_file_name or is_dir_name:
                return type(self)(
                    ktypes.STRING,
                    ref_name=f"{self.ref_name}.{field}",
                    is_input_port=self.is_input_port,
                    declared=self.declared,
                )
        raise AttributeError(f"Unknown field {field!r} on {wic.format_type(self.typ)}")

    def __getitem__(self, index: object) -> Self:
        src = self._pred_src()
        if isinstance(self.typ, ktypes.ListT):
            if isinstance(index, _SymExpr):
                if index.typ != ktypes.INT:
                    _fail(diagnostics.Code.E206,
                          f"List index must be Int, got {wic.format_type(index.typ)}", "Index Lists by Int.")
                idx_s = index._pred_src()
            elif isinstance(index, int) and not isinstance(index, bool):
                idx_s = str(index)
            else:
                _fail(diagnostics.Code.E206, f"List index must be Int, got {index!r}", "Index Lists by Int.")
            return self._predicate(self.typ.elem, f"{src}[{idx_s}]", index)
        if isinstance(self.typ, ktypes.MapT):
            if isinstance(index, _SymExpr):
                if index.typ != ktypes.STRING:
                    _fail(diagnostics.Code.E206,
                          f"Map key must be String, got {wic.format_type(index.typ)}", "Index Maps by String.")
                key_s = index._pred_src()
            elif isinstance(index, str):
                key_s = syntax.format_quoted(index)
            else:
                _fail(diagnostics.Code.E206, f"Map key must be String, got {index!r}", "Index Maps by String.")
            return self._predicate(self.typ.value, f"{src}[{key_s}]", index)
        _fail(
            diagnostics.Code.E206,
            f"Indexing `[...]` requires List or Map, got {wic.format_type(self.typ)}",
            "Index only `List` or `Map` values in predicates.",
        )

    def _require_input_handle(self, method: str) -> str:
        if not self.is_input_port or self.ref_name is None:
            _fail(
                diagnostics.Code.E102,
                f"`.{method}()` is only valid on a `Tool` input port handle",
                "Call combinators on `inp.<port>` from the tool's `Inputs(...)`.",
            )
        return self.ref_name

    def flag(self, *words: CommandArg) -> _CmdClause:
        """Emit `words` in `Tool(command=...)` when this `Bool` or `Opt(Bool)` input is true."""
        ref = self._require_input_handle("flag")
        is_opt_bool = (
            isinstance(self.typ, ktypes.SumT)
            and ktypes.is_opt(self.typ)
            and self.typ.arms["Some"] == ktypes.BOOL
        )
        if self.typ != ktypes.BOOL and not is_opt_bool:
            _fail(
                diagnostics.Code.E203,
                f"`.flag()` requires Bool or Opt(Bool), got {wic.format_type(self.typ)}",
                "Use `.opt(...)` for non-Bool optional ports.",
            )
        if not words:
            _fail(diagnostics.Code.E102, "`.flag()` requires at least one argument word",
                  "Pass e.g. `inp.quiet.flag('--quiet')`.")
        rendered = " ".join(render_cmd_arg(w) for w in words)
        return _CmdClause(f"{{{ref}: {rendered}}}")

    def opt(self, *words: CommandArg | Callable[[Self], Sequence[CommandArg] | CommandArg]) -> _CmdClause:
        """Emit `words`, then the value, when this `Opt(T)` input has one.

        A single function of the value instead looks inside it and returns the words.
        """
        ref = self._require_input_handle("opt")
        if not (isinstance(self.typ, ktypes.SumT) and ktypes.is_opt(self.typ)):
            _fail(
                diagnostics.Code.E203,
                f"`.opt()` requires Opt(T), got {wic.format_type(self.typ)}",
                "Wrap the input type in `Opt(...)`.",
            )
        return self._clause(ref, self.typ.arms["Some"], words)

    def repeat(self, *words: CommandArg | Callable[[Self], Sequence[CommandArg] | CommandArg]) -> _CmdClause:
        """Emit `words`, then the item, once per item of this `List(T)` input.

        A single function of the item instead looks inside it and returns the words.
        """
        ref = self._require_input_handle("repeat")
        if not isinstance(self.typ, ktypes.ListT):
            _fail(
                diagnostics.Code.E203,
                f"`.repeat()` requires List(T), got {wic.format_type(self.typ)}",
                "Declare the input as `List(...)`.",
            )
        return self._clause(ref, self.typ.elem, words)

    def _clause(
        self,
        ref: str,
        item_t: ktypes.Type,
        words: Sequence[CommandArg | Callable[[Self], Sequence[CommandArg] | CommandArg]],
    ) -> _CmdClause:
        """The `{port: ...}` clause for `.opt` or `.repeat`; inside it the port's own name is the item.

        The item goes after the words unless a word is a function of it, which places it itself.
        """
        item = type(self)(item_t, ref_name=ref, is_input_port=True)
        body: list[CommandArg] = []
        for word in words:
            body.extend(_normalize_cmd_seq(in_scope(word, [item])))
        if all(not inspect.isfunction(word) for word in words):
            body.append(item)
        if not body:
            _fail(diagnostics.Code.E102, "The clause has no words", "Return one or more argv words from the function.")
        rendered = " ".join(render_cmd_arg(w) for w in body)
        return _CmdClause(f"{{{ref}: {rendered}}}")

    def _predicate(self, typ: ktypes.Type, source: str, other: object) -> Self:
        """A predicate over this handle and `other`, keeping the workflow inputs both read."""
        declared = self.declared
        if isinstance(other, _SymExpr):
            declared = declared + other.declared
        return type(self)(typ, pred_source=source, declared=declared)

    def _pred_src(self) -> str:
        if self.pred_source is not None:
            return self.pred_source
        if self.ref_name is not None:
            return self.ref_name
        if self.enum_label is not None:
            return f".{self.enum_label}"
        _fail(diagnostics.Code.E206, "Expression cannot appear directly in a predicate", "Bind it to a port first.")

    def _bool_src(self) -> str:
        if self.typ != ktypes.BOOL:
            _fail(
                diagnostics.Code.E206,
                f"Predicate requires Bool, got {wic.format_type(self.typ)}",
                "Provide a Bool comparison or Bool port.",
            )
        return self._pred_src()

    def _eq_cmp(self, op: str, other: object) -> Self:
        if other is None:
            _fail(
                diagnostics.Code.E206,
                "Cannot compare symbolic value with Python `None`",
                "Compare `Opt` values against `types.Null` or call `.is_null()`.",
            )
        if other is Null:
            if not (isinstance(self.typ, ktypes.SumT) and ktypes.is_opt(self.typ)):
                _fail(diagnostics.Code.E206, "`Null` comparison requires an Opt value", "Use `Null` only on `Opt(...)`.")
            return self._predicate(ktypes.BOOL, f"({self._pred_src()} {op} null)", other)
        if isinstance(other, _SymExpr):
            if other.typ != self.typ or not (ktypes.is_scalar(self.typ) or ktypes.is_enum(self.typ)):
                _fail(
                    diagnostics.Code.E206,
                    f"`{op}` requires matching scalar or Enum types, got {wic.format_type(self.typ)} and {wic.format_type(other.typ)}",
                    "Compare matching Bool, Int, Float, String, or Enum values.",
                )
            return self._predicate(ktypes.BOOL, f"({self._pred_src()} {op} {other._pred_src()})", other)
        if not (ktypes.is_scalar(self.typ) or ktypes.is_enum(self.typ)):
            _fail(
                diagnostics.Code.E206,
                f"`{op}` requires scalar or Enum operands, got {wic.format_type(self.typ)}",
                "Compare scalar fields or `Opt` against `Null`.",
            )
        rsrc = _fmt_pred_lit(other, self.typ)
        return self._predicate(ktypes.BOOL, f"({self._pred_src()} {op} {rsrc})", other)

    def _ord_cmp(self, op: str, other: object) -> Self:
        if self.typ not in (ktypes.INT, ktypes.FLOAT):
            _fail(
                diagnostics.Code.E206,
                f"`{op}` requires Int or Float operands, got {wic.format_type(self.typ)}",
                "Ordering comparisons (`<`, `<=`, `>`, `>=`) are defined on Int and Float only.",
            )
        if isinstance(other, _SymExpr):
            if other.typ != self.typ:
                _fail(
                    diagnostics.Code.E206,
                    f"`{op}` requires matching types, got {wic.format_type(self.typ)} and {wic.format_type(other.typ)}",
                    "Compare Int with Int or Float with Float.",
                )
            rsrc = other._pred_src()
        else:
            rsrc = _fmt_pred_lit(other, self.typ)
        return self._predicate(ktypes.BOOL, f"({self._pred_src()} {op} {rsrc})", other)

    def is_null(self) -> Self:
        """Return predicate testing whether an `Opt(T)` handle is `Null`."""
        return self._eq_cmp("==", Null)

    def __and__(self, other: Self) -> Self:
        if not isinstance(other, _SymExpr):
            _fail(diagnostics.Code.E206, "`&` requires two symbolic Bool predicates", "Combine two Bool `SymExpr`s.")
        return self._predicate(ktypes.BOOL, f"({self._bool_src()} and {other._bool_src()})", other)

    def __or__(self, other: Self) -> Self:
        if not isinstance(other, _SymExpr):
            _fail(diagnostics.Code.E206, "`|` requires two symbolic Bool predicates", "Combine two Bool `SymExpr`s.")
        return self._predicate(ktypes.BOOL, f"({self._bool_src()} or {other._bool_src()})", other)

    def __invert__(self) -> Self:
        return self._predicate(ktypes.BOOL, f"(not {self._bool_src()})", None)

    def __eq__(self, other: object) -> TypingAny:
        return self._eq_cmp("==", other)

    def __ne__(self, other: object) -> TypingAny:
        return self._eq_cmp("!=", other)

    def __lt__(self, other: object) -> Self:
        return self._ord_cmp("<", other)

    def __le__(self, other: object) -> Self:
        return self._ord_cmp("<=", other)

    def __gt__(self, other: object) -> Self:
        return self._ord_cmp(">", other)

    def __ge__(self, other: object) -> Self:
        return self._ord_cmp(">=", other)


@dataclass(frozen=True, slots=True)
class _Source:
    """Where a tool output comes from: one of `stdout`, `stderr`, `glob(...)`, `path(...)` or `text(...)`."""

    kind: str
    arg: "str | _Source | None" = None

    def to_wic(self) -> str:
        """Format as the `.wic` source word."""
        if isinstance(self.arg, _Source):
            return f"{self.kind}({self.arg.to_wic()})"
        if isinstance(self.arg, str):
            return f"{self.kind}({syntax.format_quoted(self.arg)})"
        return self.kind


stdout = _Source("stdout")
stderr = _Source("stderr")


def glob(pattern: str) -> _Source:
    """Capture output file(s) in the task workdir matching `pattern`.

    Matches are sorted deterministically in Unicode code-point order.

    Args:
        pattern: Non-empty glob pattern relative to the task working directory
            (for example `'*.bam'` or `'results/*.csv'`).

    Returns:
        An output capture source for `Output(typ, glob(pattern))`.

    Raises:
        SophiosError: With `E102` if `pattern` is empty or not a string.
    """
    if not isinstance(pattern, str) or not pattern:
        _fail(diagnostics.Code.E102, f"`glob` takes a non-empty pattern, got {pattern!r}", "Pass e.g. `glob('*.bam')`.")
    return _Source("glob", pattern)


def path(name: str) -> _Source:
    """Capture an exact file or directory at `name` inside the task working directory.

    Args:
        name: Non-empty relative path (for example `'counts.tsv'` or `'out_dir'`).

    Returns:
        An output capture source for `Output(typ, path(name))`.

    Raises:
        SophiosError: With `E102` if `name` is empty or not a string.
    """
    if not isinstance(name, str) or not name:
        _fail(diagnostics.Code.E102, f"`path` takes a non-empty path, got {name!r}", "Pass e.g. `path('cfg.json')`.")
    return _Source("path", name)


def text(source: "_Source | str") -> _Source:
    """Read UTF-8 text from `stdout`, `stderr`, or a relative file path into a scalar output.

    Args:
        source: Either `types.stdout`, `types.stderr`, or a non-empty relative filename.

    Returns:
        An output capture source for `Output(String | Int | Float | Bool, text(...))`.

    Raises:
        SophiosError: With `E102` if `source` is not `stdout`, `stderr`, or a non-empty string.
    """
    if source is stdout or source is stderr or (isinstance(source, str) and source):
        return _Source("text", source)
    _fail(diagnostics.Code.E102, f"`text` reads `stdout`, `stderr` or a path, got {source!r}",
          "Pass `text(stdout)`, `text(stderr)` or `text('note.txt')`.")


@dataclass(frozen=True, slots=True)
class Output:
    """Output port declaration for a `Tool` pairing a type with a capture source.

    Attributes:
        typ: Output type specification (defaults are forbidden on outputs).
        source: Capture source: `stdout`, `stderr`, `glob(...)`, `path(...)`, or `text(...)`.
    """

    typ: TypeLike
    source: _Source

    def __post_init__(self) -> None:
        spec = as_type_spec(self.typ)
        if spec.default is not None:
            _fail(diagnostics.Code.E102, "Output ports cannot declare `default=`", "Remove `default=` from Output.")
        if not isinstance(self.source, _Source):
            _fail(
                diagnostics.Code.E102,
                f"An output's source is `stdout`, `stderr`, `glob(...)`, `path(...)` or `text(...)`, got {self.source!r}",
                "Pass e.g. `Output(File, glob('*.bam'))`.",
            )

    def to_wic_decl(self) -> str:
        """Format as canonical 0.2.0 `out_decl` string."""
        return f"{wic.format_type(as_type_spec(self.typ).typ)} = {self.source.to_wic()}"


class Inputs:
    """Named input port schema exposing typed attribute handles (for example `inp.reads`).

    Used both for `Tool(..., inputs=Inputs(...))` and `Workflow(..., inputs=Inputs(...))`.
    Accessing `inp.<name>` returns a typed symbolic handle that validates attribute
    access, predicates, and port bindings before compilation.
    """

    def __init__(self, **ports: TypeLike) -> None:
        """Declare named input ports.

        Args:
            **ports: Mapping from valid port identifiers to type specifications
                (such as `File`, `String(default='hi')`, `Opt(Int)`, or an `Enum` subclass).

        Raises:
            SophiosError: With `E102` if any port name is invalid or reserved.
            TypeError: If any port value is not a valid `sophios.api.python.types` spec.
        """
        specs: dict[str, _TypeSpec] = {}
        handles: dict[str, _SymExpr] = {}
        for name, raw in ports.items():
            if not syntax.IDENT_RE.match(name) or name in syntax.RESERVED_PORT_NAMES:
                _fail(diagnostics.Code.E102, f"Invalid input port name {name!r}", "Use a non-reserved identifier.")
            sp = as_type_spec(raw)
            specs[name] = sp
            handles[name] = _SymExpr(sp.typ, ref_name=name, is_input_port=True, declared=((name, sp),))
        self._specs = specs
        self._handles = handles

    def __getattr__(self, name: str) -> _SymExpr:
        if name in self._handles:
            return self._handles[name]
        raise AttributeError(f"Unknown input port {name!r}")

    def wic_dict(self) -> dict[str, str]:
        """Return canonical 0.2.0 `inputs:` mapping."""
        return {
            name: lift.format_port_decl(abt.PortDecl(name, sp.typ, sp.default))
            for name, sp in self._specs.items()
        }


class Outputs:
    """Named output port table for a `Tool` or `Workflow`.

    Pass `Output(type, source)` values when declaring a `Tool`, or step output handles
    / constants when declaring a `Workflow`.
    """

    def __init__(self, **outputs: TypingAny) -> None:
        """Declare named output ports.

        Args:
            **outputs: Mapping from valid output identifiers to `Output(...)` specs (for
                `Tool`) or step output handles / typed constants (for `Workflow`).

        Raises:
            SophiosError: With `E102` if any output name is invalid or reserved.
        """
        for name in outputs:
            if not syntax.IDENT_RE.match(name) or name in syntax.RESERVED_IDENTS:
                _fail(diagnostics.Code.E102, f"Invalid output port name {name!r}", "Use a non-reserved identifier.")
        self._items: dict[str, TypingAny] = dict(outputs)


@dataclass(frozen=True, slots=True)
class Needs:
    """Hardware and scheduler resource requirements for a `Tool`.

    Environment variables are declared separately via `Tool(..., env=...)`.

    Attributes:
        cores: Minimum CPU cores (`>= 1`).
        memory: RAM quantity string (for example `'4 GiB'` or `'512 MiB'`).
        disk: Scratch/output disk space quantity string (for example `'20 GiB'`).
        gpus: Number of GPUs requested (`>= 0`).
        time: Wall-clock limit string (for example `'30 m'`, `'2 h'`, or `'1 d'`).
        network: Whether the container requires outbound network access.
        gpu_runtime: Optional CUDA runtime minimum (for example `'12.6'`). Lowered on CWL;
            emits an informational `E303` note on Nextflow while still requesting `gpus`.
        gpu_capability: Optional GPU compute capability string (for example `'8.0'`).
            Lowered on CWL; emits an informational `E303` note on Nextflow.
    """

    cores: int | None = None
    memory: str | None = None
    disk: str | None = None
    gpus: int | None = None
    time: str | None = None
    network: bool | None = None
    gpu_runtime: str | None = None
    gpu_capability: str | None = None

    def __post_init__(self) -> None:
        if self.cores is not None and (isinstance(self.cores, bool) or self.cores < 1):
            _fail(diagnostics.Code.E102,
                  f"`cores` must be >= 1, got {self.cores!r}", "Pass a positive int for `cores`.")
        if self.gpus is not None and (isinstance(self.gpus, bool) or self.gpus < 0):
            _fail(diagnostics.Code.E102,
                  f"`gpus` must be >= 0, got {self.gpus!r}", "Pass a non-negative int for `gpus`.")
        if self.network is not None and not isinstance(self.network, bool):
            _fail(diagnostics.Code.E102, "`network` must be a bool", "Pass `True` or `False` for `network`.")
        if self.memory is not None:
            _, ds = syntax.parse_quantity(self.memory, "bytes")
            if ds:
                raise diagnostics.SophiosError(ds[0])
        if self.disk is not None:
            _, ds = syntax.parse_quantity(self.disk, "bytes")
            if ds:
                raise diagnostics.SophiosError(ds[0])
        if self.time is not None:
            _, ds = syntax.parse_quantity(self.time, "time")
            if ds:
                raise diagnostics.SophiosError(ds[0])
        for name, value in (("gpu_runtime", self.gpu_runtime), ("gpu_capability", self.gpu_capability)):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                _fail(
                    diagnostics.Code.E102,
                    f"`{name}` must be a non-blank string, got {value!r}",
                    f"Omit `{name}` or pass a non-blank string.",
                )

    def to_wic_dict(self) -> schema.NeedsDict:
        """Serialize to a 0.2.0 `NeedsDict`."""
        d: schema.NeedsDict = {}
        if self.cores is not None:
            d["cores"] = self.cores
        if self.memory is not None:
            d["memory"] = self.memory
        if self.disk is not None:
            d["disk"] = self.disk
        if self.gpus is not None:
            d["gpus"] = self.gpus
        if self.time is not None:
            d["time"] = self.time
        if self.network is not None:
            d["network"] = self.network
        if self.gpu_runtime is not None:
            d["gpu_runtime"] = self.gpu_runtime
        if self.gpu_capability is not None:
            d["gpu_capability"] = self.gpu_capability
        return d


@dataclass(frozen=True, slots=True)
class Stage:
    """Stage an input `File` or `Dir` port into a chosen path in the task workdir.

    Attributes:
        port: Top-level `Tool` input port handle (`inp.<port>`).
        as_path: Relative destination path inside the task working directory
            (may interpolate `{port}` references).
        writable: When `True`, stage a writable copy instead of a read-only mount.
    """

    port: _SymExpr
    as_path: str
    writable: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.port, _SymExpr) or not self.port.is_input_port or self.port.ref_name is None:
            _fail(diagnostics.Code.E102, "`Stage.port` must be a `Tool` input port handle", "Pass `inp.<port>`.")
        if "." in self.port.ref_name:
            _fail(diagnostics.Code.E102, "`Stage.port` must name a top-level input port", "Stage the port itself.")

    def to_wic_dict(self) -> schema.StageInputDict:
        """Serialize to a 0.2.0 `StageInputDict`."""
        assert self.port.ref_name is not None
        d: schema.StageInputDict = {"input": self.port.ref_name, "as": self.as_path}
        if self.writable:
            d["writable"] = True
        return d


@dataclass(frozen=True, slots=True)
class StageText:
    """Materialize a templated UTF-8 text file inside the task working directory.

    Attributes:
        text: File contents (may contain `{port}` template placeholders).
        as_path: Relative destination path inside the task working directory.
    """

    text: str
    as_path: str

    def to_wic_dict(self) -> schema.StageTextDict:
        """Serialize to a 0.2.0 `StageTextDict`."""
        return {"text": self.text, "as": self.as_path}


def _step_cls() -> type["Step"]:
    from ._model import Step

    return Step


def box(
    name: str,
    value: TypingAny,
    *,
    title: str | None = None,
    after: Sequence["Step"] = (),
    labels: Sequence[Label] = (),
) -> "Step":
    """Wrap a statically typed handle or literal into dynamic `Any` (`BoxExpr`).

    Args:
        name: Unique step identifier within the enclosing `Workflow`.
        value: Symbolic handle or constant value to box.
        title: Optional display label for `Workflow.draw()`.
        after: Ordering-only upstream step dependencies.
        labels: Optional scheduling/policy labels.

    Returns:
        A `Step` whose `.output` has type `Any`.
    """
    return _step_cls()._make_box(name, value, title=title, after=after, labels=labels)


def unbox(
    name: str,
    value: _SymExpr,
    as_type: TypeLike,
    *,
    title: str | None = None,
    after: Sequence["Step"] = (),
    labels: Sequence[Label] = (),
) -> "Step":
    """Narrow a dynamic `Any` handle to `as_type`, checked at runtime (`E504` on mismatch).

    Args:
        name: Unique step identifier within the enclosing `Workflow`.
        value: Symbolic handle of type `Any` (for example from an opaque task or `box()`).
        as_type: Target type specification to assert and recover statically.
        title: Optional display label for `Workflow.draw()`.
        after: Ordering-only upstream step dependencies.
        labels: Optional scheduling/policy labels.

    Returns:
        A `Step` whose `.output` has type `as_type`.

    Raises:
        SophiosError: With `E203` if `value` does not have type `Any`.
    """
    return _step_cls()._make_unbox(name, value, as_type_spec(as_type).typ, title=title, after=after, labels=labels)


def flatten(
    name: str,
    lists: _SymExpr,
    *,
    title: str | None = None,
    after: Sequence["Step"] = (),
    labels: Sequence[Label] = (),
) -> "Step":
    """Concatenate one level of nested lists (`List(List(T)) -> List(T)`).

    Args:
        name: Unique step identifier within the enclosing `Workflow`.
        lists: Symbolic handle of type `List(List(T))`.
        title: Optional display label for `Workflow.draw()`.
        after: Ordering-only upstream step dependencies.
        labels: Optional scheduling/policy labels.

    Returns:
        A `Step` whose `.output` has type `List(T)`.

    Raises:
        SophiosError: With `E203` if `lists` is not a `List(List(T))`.
    """
    return _step_cls()._make_flatten(name, lists, title=title, after=after, labels=labels)


def zip(
    name: str,
    *lists: _SymExpr,
    title: str | None = None,
    after: Sequence["Step"] = (),
    labels: Sequence[Label] = (),
) -> "Step":
    """Combine lists element-by-element into `List(Record(_0=..., _1=...))`.

    Args:
        name: Unique step identifier within the enclosing `Workflow`.
        *lists: One or more symbolic `List` handles walked in lockstep.
        title: Optional display label for `Workflow.draw()`.
        after: Ordering-only upstream step dependencies.
        labels: Optional scheduling/policy labels.

    Returns:
        A `Step` whose `.output` has type `List(Record(_0=T0, _1=T1, ...))`.

    Raises:
        SophiosError: With `E102` if no lists are given or `E203` if any operand is not a `List`.
    """
    return _step_cls()._make_rel_lists("zip", name, lists, title=title, after=after, labels=labels)


def product(
    name: str,
    *lists: _SymExpr,
    title: str | None = None,
    after: Sequence["Step"] = (),
    labels: Sequence[Label] = (),
) -> "Step":
    """Compute the Cartesian product of lists as `List(Record(_0=..., _1=...))`.

    Args:
        name: Unique step identifier within the enclosing `Workflow`.
        *lists: One or more symbolic `List` handles.
        title: Optional display label for `Workflow.draw()`.
        after: Ordering-only upstream step dependencies.
        labels: Optional scheduling/policy labels.

    Returns:
        A `Step` whose `.output` has type `List(Record(_0=T0, _1=T1, ...))`.

    Raises:
        SophiosError: With `E102` if no lists are given or `E203` if any operand is not a `List`.
    """
    return _step_cls()._make_rel_lists("product", name, lists, title=title, after=after, labels=labels)


def group_by(
    name: str,
    rows: _SymExpr,
    *,
    key: Callable[[_SymExpr], _SymExpr],
    title: str | None = None,
    after: Sequence["Step"] = (),
    labels: Sequence[Label] = (),
) -> "Step":
    """Group rows of a `List(Record)` by an `Int` or `String` key field, preserving order.

    Args:
        name: Unique step identifier within the enclosing `Workflow`.
        rows: Symbolic handle of type `List(Record(...))`.
        key: Function of one row selecting its key field (for example `lambda r: r.patient`).
        title: Optional display label for `Workflow.draw()`.
        after: Ordering-only upstream step dependencies.
        labels: Optional scheduling/policy labels.

    Returns:
        A `Step` whose `.output` has type `List(Record(key=K, items=List(Row)))`.

    Raises:
        SophiosError: With `E203` if `rows` is not `List(Record)` or the selected field
            is not `Int` or `String`.
    """
    return _step_cls()._make_group_by(name, rows, key, title=title, after=after, labels=labels)


def join(
    name: str,
    left: _SymExpr,
    right: _SymExpr,
    *,
    on: Callable[[_SymExpr, _SymExpr], tuple[_SymExpr, _SymExpr]],
    title: str | None = None,
    after: Sequence["Step"] = (),
    labels: Sequence[Label] = (),
) -> "Step":
    """Inner-join two `List(Record)` handles on matching `Int` or `String` key fields.

    Args:
        name: Unique step identifier within the enclosing `Workflow`.
        left: Left `List(Record)` handle.
        right: Right `List(Record)` handle.
        on: Function `(left_row, right_row) -> (left_row.field, right_row.field)`
            selecting the join key on each side.
        title: Optional display label for `Workflow.draw()`.
        after: Ordering-only upstream step dependencies.
        labels: Optional scheduling/policy labels.

    Returns:
        A `Step` whose `.output` has type `List(Record(key=K, left=LeftRow, right=RightRow))`.

    Raises:
        SophiosError: With `E203` if either input is not `List(Record)`, key fields are
            not `Int`/`String`, or left and right key types differ.
    """
    return _step_cls()._make_join(name, left, right, on, title=title, after=after, labels=labels)
