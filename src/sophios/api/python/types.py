"""User-facing 0.2.0 types, port schemas, tool specs, labels, and relational combinators."""
import builtins
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import inspect
import math
from typing import TYPE_CHECKING, Any as TypingAny, NoReturn, Self, cast

from sophios import diagnostics
from sophios.kernel import abt, types as ktypes
from sophios.surface import lift, schema, syntax, wic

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
    "Stage",
    "StageText",
    "String",
    "Sum",
    "Unit",
    "box",
    "flatten",
    "group_by",
    "join",
    "product",
    "symbol",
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
    """Base class for zero-string Sophios 0.2.0 `Enum` definitions."""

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
            setattr(cls, name, _SymExpr(et, enum_label=name))


def symbol() -> TypingAny:
    """Declare a member symbol inside a `class Mode(Enum):` definition."""
    return Enum._SYMBOL


@dataclass(frozen=True)
class _TypeSpec:
    """Internal wrapper holding a Kernel `Type` and optional validated default `abt.Val`."""

    typ: ktypes.Type
    default: abt.Val | None = None

    def __or__(self, other: "Self | type[Enum]") -> "_TypeSpec":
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
        f"Expected a `sophios.api.python.types` specification (e.g. Int(), String(), File()), got {raw!r}"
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
            "Use `Step.map`, `flatten`, `zip`, or typed port bindings instead.",
        )


def check_python_constant(raw: TypingAny, expected: ktypes.Type) -> abt.Val:
    """Validate a Python constant value against `expected` under strict 0.2.0 call-site rules."""
    if raw is None:
        _fail(
            diagnostics.Code.E203,
            "`None` is not a valid 0.2.0 port binding or default",
            "Omit the keyword argument to use default/inference, or pass `types.Null` to bind `null`.",
        )
    if isinstance(raw, Mapping):
        _reject_cwl_dict(raw)

    if isinstance(expected, ktypes.SumT) and ktypes.is_opt(expected):
        if raw is Null:
            return abt.InjVal("Null", abt.UNIT_VAL)
        inner_val = check_python_constant(raw, expected.arms["Some"])
        return abt.InjVal("Some", inner_val)

    if raw is Null:
        _fail(
            diagnostics.Code.E203,
            f"`Null` requires an `Opt(...)` port, got {wic.format_type(expected)}",
            "Wrap the port type in `Opt(...)` or pass a non-null value.",
        )

    if isinstance(expected, (ktypes.FileT, ktypes.DirT)):
        _fail(
            diagnostics.Code.E203,
            f"{wic.format_type(expected)} ports require a symbolic port handle, not {type(raw).__name__}",
            "Declare a workflow input in `Inputs(...)` and pass `wf_in.<port>`.",
        )

    if isinstance(expected, ktypes.SumT) and ktypes.is_enum(expected):
        if isinstance(raw, _SymExpr) and raw.enum_label is not None and raw.typ == expected:
            return abt.InjVal(raw.enum_label, abt.UNIT_VAL)
        _fail(
            diagnostics.Code.E203,
            f"Enum port {wic.format_type(expected)} requires a typed Enum symbol, got {raw!r}",
            "Pass a `class Mode(Enum):` member such as `Mode.Fast` (never a string).",
        )

    if isinstance(raw, _SymExpr):
        _fail(
            diagnostics.Code.E203,
            "Symbolic handle cannot be used as a static default or nested inside an untyped container",
            "Pass a constant value for `default=`, or bind the port directly to the symbolic handle.",
        )

    if isinstance(expected, ktypes.AnyT):
        lit_e, diags = wic.check_yaml_literal(_prepare_yaml_constant(raw, expected), expected)
        if diags or lit_e is None or not isinstance(lit_e, abt.Lit):
            raise diagnostics.SophiosError(diags[0])
        return lit_e.value

    if isinstance(expected, ktypes.SumT) and syntax.is_union_sum(expected):
        hits: list[tuple[str, abt.Val]] = []
        for lbl, arm in expected.items:
            try:
                hits.append((lbl, check_python_constant(raw, arm)))
            except diagnostics.SophiosError:
                continue
        if len(hits) == 1:
            return abt.InjVal(hits[0][0], hits[0][1])
        msg = f"Ambiguous constant for {wic.format_type(expected)}" if hits else f"Value {raw!r} matches no union arm"
        _fail(diagnostics.Code.E203, msg, f"Pass a value matching {wic.format_type(expected)}.")

    if isinstance(expected, ktypes.SumT):
        if isinstance(raw, Mapping) and len(raw) == 1:
            tag, payload = next(iter(raw.items()))
            if isinstance(tag, str) and tag in expected.arms:
                return abt.InjVal(tag, check_python_constant(payload, expected.arms[tag]))
        _fail(
            diagnostics.Code.E203,
            f"Sum {wic.format_type(expected)} requires `{{tag: payload}}` mapping",
            f"Use one of labels: {', '.join(expected.arms)}.",
        )

    if isinstance(expected, ktypes.BoolT):
        if isinstance(raw, bool):
            return abt.BoolVal(raw)
        _fail(diagnostics.Code.E203, f"Expected Bool, got {type(raw).__name__}", "Pass `True` or `False`.")

    if isinstance(expected, ktypes.IntT):
        if isinstance(raw, int) and not isinstance(raw, bool):
            return abt.IntVal(raw)
        _fail(diagnostics.Code.E203, f"Expected Int, got {type(raw).__name__}", "Pass an `int` (not `bool`).")

    if isinstance(expected, ktypes.FloatT):
        if isinstance(raw, float) and math.isfinite(raw):
            return abt.FloatVal(raw)
        _fail(diagnostics.Code.E203, f"Expected finite Float, got {raw!r}", "Pass a finite `float` (e.g. `1.0`).")

    if isinstance(expected, ktypes.StringT):
        if isinstance(raw, str):
            return abt.StringVal(raw)
        _fail(diagnostics.Code.E203, f"Expected String, got {type(raw).__name__}", "Pass a `str`.")

    if expected == ktypes.UNIT:
        if raw == {}:
            return abt.UNIT_VAL
        _fail(diagnostics.Code.E203, f"Expected Unit `{{}}`, got {raw!r}", "Pass `{}` for Unit.")

    if isinstance(expected, ktypes.ListT):
        if isinstance(raw, (list, tuple)):
            return abt.ListVal(tuple(check_python_constant(it, expected.elem) for it in raw))
        _fail(diagnostics.Code.E203, f"Expected List, got {type(raw).__name__}", "Pass a Python `list` or `tuple`.")

    if isinstance(expected, ktypes.MapT):
        if isinstance(raw, Mapping):
            pairs: list[tuple[str, abt.Val]] = []
            for k, v in raw.items():
                if not isinstance(k, str):
                    _fail(diagnostics.Code.E203, f"Map key must be str, got {k!r}", "Use string keys.")
                pairs.append((k, check_python_constant(v, expected.value)))
            return abt.MapVal(tuple(pairs))
        _fail(diagnostics.Code.E203, f"Expected Map dict, got {type(raw).__name__}", "Pass a `dict[str, V]`.")

    if isinstance(expected, ktypes.RecordT):
        if isinstance(raw, Mapping):
            expected_keys = set(expected.fields)
            for ek in raw:
                if ek not in expected_keys:
                    _fail(diagnostics.Code.E203,
                          f"Unexpected Record field {ek!r}", f"Allowed: {sorted(expected_keys)}.")
            rec_pairs: list[tuple[str, abt.Val]] = []
            for fn, ft in expected.items:
                if fn not in raw:
                    _fail(diagnostics.Code.E203, f"Missing Record field {fn!r}", f"Provide field `{fn}`.")
                rec_pairs.append((fn, check_python_constant(raw[fn], ft)))
            return abt.RecordVal(tuple(rec_pairs))
        _fail(diagnostics.Code.E203, f"Expected Record mapping, got {type(raw).__name__}", "Pass a field mapping.")

    _fail(diagnostics.Code.E203,
          f"Value {raw!r} does not match {wic.format_type(expected)}", "Match declared port type.")


def _prepare_yaml_constant(raw: TypingAny, expected: ktypes.Type) -> TypingAny:
    del expected
    if raw is Null:
        return None
    if isinstance(raw, (bool, int, float, str)):
        return raw
    if isinstance(raw, (list, tuple)):
        return [_prepare_yaml_constant(x, ktypes.ANY) for x in raw]
    if isinstance(raw, Mapping):
        _reject_cwl_dict(raw)
        return {k: _prepare_yaml_constant(v, ktypes.ANY) for k, v in raw.items()}
    _fail(diagnostics.Code.E203, f"Unsupported Any value {raw!r}", "Pass scalars, lists, or string-keyed dicts.")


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
    """Ordered homogeneous `List(elem)` type specification."""
    lt = ktypes.ListT(as_type_spec(elem).typ)
    if default is _UNSET:
        return _TypeSpec(lt)
    return _TypeSpec(lt, check_python_constant(default, lt))


def Map(value: TypeLike, *, default: Mapping[str, TypingAny] = _UNSET) -> _TypeSpec:
    """String-keyed homogeneous `Map(value)` type specification."""
    mt = ktypes.MapT(as_type_spec(value).typ)
    if default is _UNSET:
        return _TypeSpec(mt)
    return _TypeSpec(mt, check_python_constant(default, mt))


def Opt(inner: TypeLike, *, default: TypingAny = _UNSET) -> _TypeSpec:
    """Nullable `Opt(inner)` (`Sum({Null: Unit, Some: inner})`) type specification."""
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
    """Closed labeled product `Record` (`Record(a=Int(), b=String())` or `Record({...}, default=...)`)."""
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
    """Closed labeled `Sum` (`Sum(Left=Int(), Right=String())` or `Sum({...}, default=...)`)."""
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


def _param_names(fn: Callable[..., TypingAny], expected: int) -> list[str]:
    params = list(inspect.signature(fn).parameters)
    if len(params) != expected:
        _fail(
            diagnostics.Code.E102,
            f"Callable must take {expected} parameter(s), got {len(params)}",
            f"Accept {expected} parameter(s).",
        )
    for p in params:
        if p in syntax.RESERVED_IDENTS or p == "runtime":
            _fail(diagnostics.Code.E102, f"Reserved binder name {p!r}", "Rename the lambda parameter.")
    return params


@dataclass(frozen=True, slots=True)
class _RuntimeHole:
    field: str


class Runtime:
    """Task-only `{runtime.cores}` and `{runtime.memory}` command placeholders."""

    cores = _RuntimeHole("cores")
    memory = _RuntimeHole("memory")


@dataclass(frozen=True, slots=True)
class _CmdClause:
    """Rendered `{port: ...}` or `{port as x: ...}` argv combinator produced from an input handle."""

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
    projected_field: str | None = None

    def __bool__(self) -> bool:
        raise diagnostics.SophiosError(
            syntax.diag_err(
                diagnostics.Code.E206,
                "Cannot use Python `if`/`bool()` on a symbolic value",
                "Use `Step(..., when=...)`, `Step.match(...)`, or `Step.choose(...)`.",
            )
        )

    def __getattr__(self, field: str) -> Self:
        if self.ref_name is not None:
            if isinstance(self.typ, ktypes.RecordT) and field in self.typ.fields:
                return type(self)(
                    self.typ.fields[field],
                    ref_name=f"{self.ref_name}.{field}",
                    is_input_port=self.is_input_port,
                    projected_field=field,
                )
            if isinstance(self.typ, ktypes.FileT) and field in ("basename", "nameroot", "nameext"):
                return type(self)(ktypes.STRING, ref_name=f"{self.ref_name}.{field}", is_input_port=self.is_input_port)
            if isinstance(self.typ, ktypes.DirT) and field == "basename":
                return type(self)(ktypes.STRING, ref_name=f"{self.ref_name}.{field}", is_input_port=self.is_input_port)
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
            return type(self)(self.typ.elem, pred_source=f"{src}[{idx_s}]")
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
            return type(self)(self.typ.value, pred_source=f"{src}[{key_s}]")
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
                "Use `.opt(lambda x: ...)` for non-Bool optional ports.",
            )
        if not words:
            _fail(diagnostics.Code.E102, "`.flag()` requires at least one argument word",
                  "Pass e.g. `inp.quiet.flag('--quiet')`.")
        rendered = " ".join(render_cmd_arg(w) for w in words)
        return _CmdClause(f"{{{ref}: {rendered}}}")

    def opt(self, fn: Callable[[Self], Sequence[CommandArg] | CommandArg]) -> _CmdClause:
        """Emit traced argv words when this `Opt(T)` input is `Some(x)`."""
        ref = self._require_input_handle("opt")
        if not (isinstance(self.typ, ktypes.SumT) and ktypes.is_opt(self.typ)):
            _fail(
                diagnostics.Code.E203,
                f"`.opt()` requires Opt(T), got {wic.format_type(self.typ)}",
                "Wrap the input type in `Opt(...)`.",
            )
        binder = _param_names(fn, 1)[0]
        handle = type(self)(self.typ.arms["Some"], ref_name=binder, is_input_port=True)
        words = _normalize_cmd_seq(fn(handle))
        if not words:
            _fail(diagnostics.Code.E102, "`.opt()` body cannot be empty", "Return one or more argv words.")
        rendered = " ".join(render_cmd_arg(w) for w in words)
        return _CmdClause(f"{{{ref} as {binder}: {rendered}}}")

    def repeat(self, fn: Callable[[Self], Sequence[CommandArg] | CommandArg]) -> _CmdClause:
        """Emit traced argv words for each element of this `List(T)` input."""
        ref = self._require_input_handle("repeat")
        if not isinstance(self.typ, ktypes.ListT):
            _fail(
                diagnostics.Code.E203,
                f"`.repeat()` requires List(T), got {wic.format_type(self.typ)}",
                "Declare the input as `List(...)`.",
            )
        binder = _param_names(fn, 1)[0]
        handle = type(self)(self.typ.elem, ref_name=binder, is_input_port=True)
        words = _normalize_cmd_seq(fn(handle))
        if not words:
            _fail(diagnostics.Code.E102, "`.repeat()` body cannot be empty", "Return one or more argv words.")
        rendered = " ".join(render_cmd_arg(w) for w in words)
        return _CmdClause(f"{{{ref} as {binder}: {rendered}}}")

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
            return type(self)(ktypes.BOOL, pred_source=f"({self._pred_src()} {op} null)")
        if isinstance(other, _SymExpr):
            if other.typ != self.typ or not (ktypes.is_scalar(self.typ) or ktypes.is_enum(self.typ)):
                _fail(
                    diagnostics.Code.E206,
                    f"`{op}` requires matching scalar or Enum types, got {wic.format_type(self.typ)} and {wic.format_type(other.typ)}",
                    "Compare matching Bool, Int, Float, String, or Enum values.",
                )
            return type(self)(ktypes.BOOL, pred_source=f"({self._pred_src()} {op} {other._pred_src()})")
        if not (ktypes.is_scalar(self.typ) or ktypes.is_enum(self.typ)):
            _fail(
                diagnostics.Code.E206,
                f"`{op}` requires scalar or Enum operands, got {wic.format_type(self.typ)}",
                "Compare scalar fields or `Opt` against `Null`.",
            )
        rsrc = _fmt_pred_lit(other, self.typ)
        return type(self)(ktypes.BOOL, pred_source=f"({self._pred_src()} {op} {rsrc})")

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
        return type(self)(ktypes.BOOL, pred_source=f"({self._pred_src()} {op} {rsrc})")

    def is_null(self) -> Self:
        """Return predicate testing whether an `Opt(T)` handle is `Null`."""
        return self._eq_cmp("==", Null)

    def __and__(self, other: Self) -> Self:
        if not isinstance(other, _SymExpr):
            _fail(diagnostics.Code.E206, "`&` requires two symbolic Bool predicates", "Combine two Bool `SymExpr`s.")
        return type(self)(ktypes.BOOL, pred_source=f"({self._bool_src()} and {other._bool_src()})")

    def __or__(self, other: Self) -> Self:
        if not isinstance(other, _SymExpr):
            _fail(diagnostics.Code.E206, "`|` requires two symbolic Bool predicates", "Combine two Bool `SymExpr`s.")
        return type(self)(ktypes.BOOL, pred_source=f"({self._bool_src()} or {other._bool_src()})")

    def __invert__(self) -> Self:
        return type(self)(ktypes.BOOL, pred_source=f"(not {self._bool_src()})")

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
class Output:
    """Declarative `Tool` output port specification (`glob`, `path`, `stdout`, `stderr`, `text`)."""

    typ: TypeLike
    glob: str | None = None
    path: str | None = None
    stdout: bool = False
    stderr: bool = False
    text: bool = False

    def __post_init__(self) -> None:
        spec = as_type_spec(self.typ)
        if spec.default is not None:
            _fail(diagnostics.Code.E102, "Output ports cannot declare `default=`", "Remove `default=` from Output.")

    def to_wic_decl(self, name: str) -> str:
        """Format as canonical 0.2.0 `out_decl` string."""
        tstr = wic.format_type(as_type_spec(self.typ).typ)
        if self.text:
            if self.stdout:
                return f"{tstr} = text(stdout)"
            if self.stderr:
                return f"{tstr} = text(stderr)"
            return f"{tstr} = text({syntax.format_quoted(self.path or self.glob or name)})"
        if self.stdout:
            return f"{tstr} = stdout"
        if self.stderr:
            return f"{tstr} = stderr"
        if self.path is not None:
            return f"{tstr} = path({syntax.format_quoted(self.path)})"
        return f"{tstr} = glob({syntax.format_quoted(self.glob or name)})"


class Inputs:
    """Named input port table exposing zero-string attribute handles (`inp.reads`)."""

    def __init__(self, **ports: TypeLike) -> None:
        specs: dict[str, _TypeSpec] = {}
        handles: dict[str, _SymExpr] = {}
        for name, raw in ports.items():
            if not syntax.IDENT_RE.match(name) or name in syntax.RESERVED_IDENTS:
                _fail(diagnostics.Code.E102, f"Invalid input port name {name!r}", "Use a non-reserved identifier.")
            sp = as_type_spec(raw)
            specs[name] = sp
            handles[name] = _SymExpr(sp.typ, ref_name=name, is_input_port=True)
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
    """Named output declarations for `Tool` (`Output(...)`) or `Workflow` (`SymExpr` / literals)."""

    def __init__(self, **outputs: TypingAny) -> None:
        for name in outputs:
            if not syntax.IDENT_RE.match(name) or name in syntax.RESERVED_IDENTS:
                _fail(diagnostics.Code.E102, f"Invalid output port name {name!r}", "Use a non-reserved identifier.")
        self._items: dict[str, TypingAny] = dict(outputs)


@dataclass(frozen=True, slots=True)
class Needs:
    """Hardware and scheduler resource needs for a `Tool` (`env=` is top-level on `Tool`)."""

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
    """Stage an input `File`/`Dir` port into the task workdir (`{input: port, as: ..., writable?: ...}`)."""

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
    """Materialize a templated text file in the task workdir (`{text: ..., as: ...}`)."""

    text: str
    as_path: str

    def to_wic_dict(self) -> schema.StageTextDict:
        """Serialize to a 0.2.0 `StageTextDict`."""
        return {"text": self.text, "as": self.as_path}


def _step_cls() -> type["Step"]:
    from ._model import Step

    return Step


def box(
    value: TypingAny,
    *,
    name: str = "box",
    title: str | None = None,
    after: Sequence["Step"] = (),
    labels: Sequence[Label] = (),
) -> "Step":
    """Explicitly box a typed symbolic handle or literal into `Any` (`BoxExpr`)."""
    return _step_cls()._make_box(value, name=name, title=title, after=after, labels=labels)


def unbox(
    value: _SymExpr,
    as_type: TypeLike,
    *,
    name: str = "unbox",
    title: str | None = None,
    after: Sequence["Step"] = (),
    labels: Sequence[Label] = (),
) -> "Step":
    """Explicitly unbox an `Any` symbolic handle to `as_type` (`UnboxExpr`, checked in dynamics)."""
    return _step_cls()._make_unbox(value, as_type_spec(as_type).typ, name=name, title=title, after=after, labels=labels)


def flatten(
    lists: _SymExpr,
    *,
    name: str = "flatten",
    title: str | None = None,
    after: Sequence["Step"] = (),
    labels: Sequence[Label] = (),
) -> "Step":
    """Flatten a `List(List(T))` handle into `List(T)` (`FlattenExpr`)."""
    return _step_cls()._make_flatten(lists, name=name, title=title, after=after, labels=labels)


def zip(
    *lists: _SymExpr,
    name: str = "zip",
    title: str | None = None,
    after: Sequence["Step"] = (),
    labels: Sequence[Label] = (),
) -> "Step":
    """Lockstep zip one or more `List` handles into `List(Record(_0=..., _1=...))` (`ZipExpr`)."""
    return _step_cls()._make_rel_lists("zip", lists, name=name, title=title, after=after, labels=labels)


def product(
    *lists: _SymExpr,
    name: str = "product",
    title: str | None = None,
    after: Sequence["Step"] = (),
    labels: Sequence[Label] = (),
) -> "Step":
    """Cartesian product one or more `List` handles into `List(Record(_0=..., _1=...))` (`ProductExpr`)."""
    return _step_cls()._make_rel_lists("product", lists, name=name, title=title, after=after, labels=labels)


def group_by(
    rows: _SymExpr,
    *,
    key: Callable[[_SymExpr], _SymExpr],
    name: str = "group_by",
    title: str | None = None,
    after: Sequence["Step"] = (),
    labels: Sequence[Label] = (),
) -> "Step":
    """Order-preserving grouping of `List(Record)` by an `Int` or `String` field (`key=lambda r: r.id`)."""
    return _step_cls()._make_group_by(rows, key, name=name, title=title, after=after, labels=labels)


def join(
    left: _SymExpr,
    right: _SymExpr,
    *,
    on: Callable[[_SymExpr, _SymExpr], tuple[_SymExpr, _SymExpr]],
    name: str = "join",
    title: str | None = None,
    after: Sequence["Step"] = (),
    labels: Sequence[Label] = (),
) -> "Step":
    """Inner join two `List(Record)` handles on matching `Int`/`String` fields (`on=lambda l, r: (l.id, r.id)`)."""
    return _step_cls()._make_join(left, right, on, name=name, title=title, after=after, labels=labels)


_PY_ZIP = builtins.zip
_ = cast(TypingAny, _PY_ZIP)
