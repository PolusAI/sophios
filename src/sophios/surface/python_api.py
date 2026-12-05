"""Zero-string Python 0.2.0 authoring API compiling through `surface/wic.py` (single path)."""
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import inspect
import math
import re
from typing import Any, NoReturn, Protocol, Self, cast

from sophios import diagnostics
from sophios.kernel import abt, statics, types
from . import syntax, wic
from .wic import from_wic

__all__ = [
    "CallableTarget", "Choose", "Entrypoint", "Enum", "Exec", "Flag", "Inputs", "Label", "Labels",
    "Map", "Match", "Needs", "OptArg", "Output", "Outputs", "Repeat", "Runtime", "Script",
    "Step", "SurfaceError", "SymExpr", "Tool", "TypeSpec", "Types",
    "Workflow", "from_wic", "symbol",
]


class SurfaceError(ValueError):
    """Error raised on invalid 0.2.0 Python API construction carrying a structured Diagnostic."""

    def __init__(self, diagnostic: diagnostics.Diagnostic) -> None:
        super().__init__(f"[{diagnostic.code}] {diagnostic.message}")
        self.diagnostic = diagnostic


def _fail(code: diagnostics.Code, message: str, fix: str) -> NoReturn:
    raise SurfaceError(syntax.diag_err(code, message, fix))


@dataclass(frozen=True, slots=True)
class Label:
    """User-defined or standard step/tool label."""

    name: str

    def __post_init__(self) -> None:
        if not self.name.strip():
            _fail(diagnostics.Code.E102, "Label name cannot be empty", "Provide a non-empty label.")


class Labels:
    """Standard built-in Sophios step/tool labels."""

    cpu = Label("cpu")
    high_cpu = Label("high_cpu")
    gpu = Label("gpu")
    high_mem = Label("high_mem")
    io = Label("io")


class Enum:
    """Base class for zero-string Sophios 0.2.0 `Enum` definitions."""

    _SYMBOL = object()
    _enum_type: types.SumT

    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        members = [name for name, val in cls.__dict__.items() if val is Enum._SYMBOL]
        if not members:
            _fail(diagnostics.Code.E102, f"Enum {cls.__name__} needs at least one `symbol()`", "Add `Name = symbol()`.")
        et = types.enum_t(*members)
        cls._enum_type = et
        for name in members:
            setattr(cls, name, SymExpr(et, enum_label=name))


def symbol() -> Any:
    """Declare a member symbol inside a `class Mode(Enum):` definition."""
    return Enum._SYMBOL


@dataclass(frozen=True, slots=True)
class TypeSpec:
    """Surface type specification optionally carrying a default value (supports `t1 | t2`)."""

    typ: types.Type
    default: bool | int | float | str | None = None

    def __or__(self, other: Self | type[Enum]) -> Self:
        rhs = _as_spec(other).typ
        if isinstance(self.typ, types.SumT) and syntax.is_union_sum(self.typ):
            lm: tuple[types.Type, ...] = tuple(arm for _, arm in self.typ.items)
        else:
            lm = (self.typ,)
        if isinstance(rhs, types.SumT) and syntax.is_union_sum(rhs):
            rm: tuple[types.Type, ...] = tuple(arm for _, arm in rhs.items)
        else:
            rm = (rhs,)
        arms: dict[str, types.Type] = {}
        for member in lm + rm:
            lbl = syntax.union_label(member)
            if lbl in arms:
                _fail(diagnostics.Code.E102, f"Union arms share label {lbl!r}", f"Use explicit Sum(...) for {lbl}.")
            arms[lbl] = member
        return type(self)(types.SumT(arms))


def _as_spec(raw: TypeSpec | type[Enum] | types.Type) -> TypeSpec:
    if isinstance(raw, TypeSpec):
        return raw
    if isinstance(raw, type) and issubclass(raw, Enum):
        return TypeSpec(raw._enum_type)
    return TypeSpec(raw)


class Types:
    """Zero-string constructors for all 0.2.0 Sophios types."""

    Unit = TypeSpec(types.UNIT)

    @staticmethod
    def Bool(*, default: bool | None = None) -> TypeSpec:
        return TypeSpec(types.BOOL, default)

    @staticmethod
    def Int(*, default: int | None = None) -> TypeSpec:
        return TypeSpec(types.INT, default)

    @staticmethod
    def Float(*, default: float | None = None) -> TypeSpec:
        return TypeSpec(types.FLOAT, default)

    @staticmethod
    def String(*, default: str | None = None) -> TypeSpec:
        return TypeSpec(types.STRING, default)

    @staticmethod
    def List(elem: TypeSpec | type[Enum]) -> TypeSpec:
        return TypeSpec(types.ListT(_as_spec(elem).typ))

    @staticmethod
    def Map(val: TypeSpec | type[Enum]) -> TypeSpec:
        return TypeSpec(types.MapT(_as_spec(val).typ))

    @staticmethod
    def Opt(elem: TypeSpec | type[Enum]) -> TypeSpec:
        return TypeSpec(types.opt_t(_as_spec(elem).typ))

    @staticmethod
    def File(fmt: str | None = None, *, enc: types.Encoding | None = None, companions: Sequence[str] = ()) -> TypeSpec:
        return TypeSpec(types.FileT(fmt=fmt, enc=enc, companions=frozenset(companions)))

    @staticmethod
    def Dir(fmt: str | None = None, *, of: TypeSpec | type[Enum] | None = None) -> TypeSpec:
        return TypeSpec(types.DirT(fmt=fmt, of=_as_spec(of).typ if of is not None else None))

    @staticmethod
    def Record(**fields: TypeSpec | type[Enum]) -> TypeSpec:
        return TypeSpec(types.RecordT({k: _as_spec(v).typ for k, v in fields.items()}))

    @staticmethod
    def Sum(**arms: TypeSpec | type[Enum]) -> TypeSpec:
        return TypeSpec(types.SumT({k: _as_spec(v).typ for k, v in arms.items()}))


def _fmt_lit(val: object) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, float) and not math.isfinite(val):
        _fail(diagnostics.Code.E203, f"Non-finite float {val!r}", "Use a finite float.")
    if isinstance(val, str):
        return syntax.format_quoted(val)
    return "null" if val is None else str(val)


@dataclass(frozen=True, slots=True)
class SymExpr:
    """Symbolic typed handle referencing a port, binder, Enum symbol, or Bool predicate."""

    typ: types.Type
    ref_name: str | None = None
    enum_label: str | None = None
    pred_source: str | None = None

    def __bool__(self) -> NoReturn:
        raise SurfaceError(
            syntax.diag_err(
                diagnostics.Code.E206,
                "Cannot use Python `if`/`bool()` on a symbolic value",
                "Use `when=`, `Match`, or `Choose`.",
            )
        )

    def __getattr__(self, field: str) -> Self:
        if self.ref_name is not None:
            if isinstance(self.typ, types.RecordT) and field in self.typ.fields:
                return type(self)(self.typ.fields[field], ref_name=f"{self.ref_name}.{field}")
            if isinstance(self.typ, types.FileT) and field in ("basename", "nameroot", "nameext"):
                return type(self)(types.STRING, ref_name=f"{self.ref_name}.{field}")
            if isinstance(self.typ, types.DirT) and field == "basename":
                return type(self)(types.STRING, ref_name=f"{self.ref_name}.{field}")
        raise AttributeError(f"Unknown field {field!r} on {self.typ}")

    def _pred_src(self) -> str:
        if self.pred_source is not None:
            return self.pred_source
        if self.ref_name is not None:
            return self.ref_name
        if self.enum_label is not None:
            return f".{self.enum_label}"
        _fail(diagnostics.Code.E206, "Expression cannot appear directly in predicate", "Bind it first.")

    def _bool_src(self) -> str:
        if self.typ != types.BOOL:
            _fail(
                diagnostics.Code.E206,
                f"Predicate requires Bool, got {wic.format_type(self.typ)}",
                "Use a Bool expression.",
            )
        return self._pred_src()

    def _cmp(self, op: str, other: object) -> Self:
        rsrc = other._pred_src() if isinstance(other, SymExpr) else _fmt_lit(other)
        return type(self)(types.BOOL, pred_source=f"{self._pred_src()} {op} {rsrc}")

    def is_null(self) -> Self:
        return type(self)(types.BOOL, pred_source=f"{self._pred_src()} == null")

    def __and__(self, other: Self) -> Self:
        return type(self)(types.BOOL, pred_source=f"({self._bool_src()} and {other._bool_src()})")

    def __or__(self, other: Self) -> Self:
        return type(self)(types.BOOL, pred_source=f"({self._bool_src()} or {other._bool_src()})")

    def __invert__(self) -> Self:
        return type(self)(types.BOOL, pred_source=f"(not {self._bool_src()})")

    def __eq__(self, other: object) -> Any:
        return self._cmp("==", other)

    def __ne__(self, other: object) -> Any:
        return self._cmp("!=", other)

    def __lt__(self, other: object) -> Self:
        return self._cmp("<", other)

    def __le__(self, other: object) -> Self:
        return self._cmp("<=", other)

    def __gt__(self, other: object) -> Self:
        return self._cmp(">", other)

    def __ge__(self, other: object) -> Self:
        return self._cmp(">=", other)


class Runtime:
    """Built-in runtime holes (`Runtime.cores`, `Runtime.memory`)."""

    cores = abt.PortRef("runtime", "cores")
    memory = abt.PortRef("runtime", "memory")


@dataclass(frozen=True, slots=True)
class Output:
    """Tool output declaration pairing a TypeSpec with its capture source."""

    typ: TypeSpec | type[Enum]
    glob: str | None = None
    path: str | None = None
    stdout: bool = False
    stderr: bool = False
    text: bool = False

    def to_wic_decl(self, name: str) -> str:
        """Format as canonical 0.2.0 `out_decl` string."""
        tstr = wic.format_type(_as_spec(self.typ).typ)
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
    """Named port table exposing zero-string attribute handles (`inp.reads`)."""

    def __init__(self, **ports: TypeSpec | type[Enum]) -> None:
        self._specs = {k: _as_spec(v) for k, v in ports.items()}
        self._handles = {k: SymExpr(s.typ, ref_name=k) for k, s in self._specs.items()}

    def __getattr__(self, name: str) -> SymExpr:
        if name in self._handles:
            return self._handles[name]
        raise AttributeError(f"Unknown input port {name!r}")

    def wic_dict(self) -> dict[str, str]:
        """Return canonical 0.2.0 `inputs:` mapping."""
        result: dict[str, str] = {}
        for k, s in self._specs.items():
            tstr = wic.format_type(s.typ)
            result[k] = f"{tstr} = {_fmt_lit(s.default)}" if s.default is not None else tstr
        return result


class Outputs:
    """Named output declarations for `Tool` or `Workflow`."""

    def __init__(self, **outputs: Output | SymExpr) -> None:
        self._items = dict(outputs)


type CmdArg = str | SymExpr | abt.PortRef | Flag | OptArg | Repeat


@dataclass(frozen=True, slots=True)
class Flag:
    """Conditional argv words emitted when a Bool or Opt(Bool) port is true."""

    flag: str
    when: SymExpr
    extra: tuple[CmdArg, ...] = ()


@dataclass(frozen=True, slots=True)
class OptArg:
    """Eliminate an Opt(tau) port with a fresh lambda binder (`{port as x: ...}`)."""

    opt: SymExpr
    body_fn: Callable[[SymExpr], Sequence[CmdArg]]


@dataclass(frozen=True, slots=True)
class Repeat:
    """Iterate over a List(tau) port with a fresh lambda binder (`{port as x: ...}`)."""

    over: SymExpr
    body_fn: Callable[[SymExpr], Sequence[CmdArg]]


@dataclass(frozen=True, slots=True)
class Exec:
    """Direct OS execve tool body (`Command`)."""

    program: str | SymExpr
    args: Sequence[CmdArg] = ()


@dataclass(frozen=True, slots=True)
class Entrypoint:
    """Container OCI ENTRYPOINT tool body."""

    args: Sequence[CmdArg] = ()


@dataclass(frozen=True, slots=True)
class Script:
    """Interpreter script tool body (raw script text; default bash -euo pipefail)."""

    body: str
    interp: str | Sequence[str] = ("bash", "-euo", "pipefail")


def Needs(
    *,
    cores: int | None = None,
    memory: str | None = None,
    disk: str | None = None,
    gpus: int | None = None,
    time: str | None = None,
    network: bool | None = None,
) -> wic.NeedsDict:
    """Build statically typed 0.2.0 `needs:` mapping from human quantities."""
    out: wic.NeedsDict = {}
    if cores is not None:
        out["cores"] = cores
    if memory is not None:
        out["memory"] = memory
    if disk is not None:
        out["disk"] = disk
    if gpus is not None:
        out["gpus"] = gpus
    if time is not None:
        out["time"] = time
    if network is not None:
        out["network"] = network
    return out


def _arg_to_tpl(arg: CmdArg) -> str:
    match arg:
        case str():
            return syntax.format_cmd_lit(arg)
        case abt.PortRef(p, f):
            return f"{{{p}.{f}}}" if f else f"{{{p}}}"
        case SymExpr(ref_name=name) if name is not None:
            return f"{{{name}}}"
        case Flag(flag, cond, extra) if cond.ref_name is not None:
            return f"{{{cond.ref_name}: {' '.join([_arg_to_tpl(flag), *(_arg_to_tpl(x) for x in extra)])}}}"
        case OptArg(opt, body_fn) if opt.ref_name is not None:
            if not (isinstance(opt.typ, types.SumT) and types.is_opt(opt.typ)):
                _fail(diagnostics.Code.E203,
                      f"OptArg requires Opt, got {wic.format_type(opt.typ)}", "Pass an Opt handle.")
            binder = _param_name(body_fn)
            words = body_fn(SymExpr(opt.typ.arms["Some"], ref_name=binder))
            return f"{{{opt.ref_name} as {binder}: {' '.join(_arg_to_tpl(x) for x in words)}}}"
        case Repeat(over, body_fn) if over.ref_name is not None:
            if not isinstance(over.typ, types.ListT):
                _fail(diagnostics.Code.E203,
                      f"Repeat requires List, got {wic.format_type(over.typ)}", "Pass a List handle.")
            binder = _param_name(body_fn)
            words = body_fn(SymExpr(over.typ.elem, ref_name=binder))
            return f"{{{over.ref_name} as {binder}: {' '.join(_arg_to_tpl(x) for x in words)}}}"
        case _:
            _fail(
                diagnostics.Code.E102,
                f"Unsupported command arg {arg!r}",
                "Use str, port handle, Runtime, Flag, OptArg, or Repeat.",
            )


class Tool:
    """Zero-string 0.2.0 Tool builder compiling through `wic.elaborate_tool`."""

    def __init__(
        self,
        name: str,
        *,
        inputs: Inputs,
        outputs: Outputs,
        body: Exec | Entrypoint | Script,
        container: str | None = None,
        needs: wic.NeedsDict | None = None,
        env: Mapping[str, str] | None = None,
        labels: Sequence[Label] = (),
        stdin: SymExpr | None = None,
        stdout: str | None = None,
        stderr: str | None = None,
        stage: Sequence[wic.StageDict] = (),
    ) -> None:
        self.name = name
        data: wic.ToolDict = {"tool": name}
        if container is not None:
            data["container"] = container
        if needs:
            data["needs"] = needs
        if env:
            data["env"] = dict(env)
        if labels:
            data["labels"] = [l.name for l in labels]
        if stdin is not None and stdin.ref_name is not None:
            data["stdin"] = stdin.ref_name
        if stdout is not None:
            data["stdout"] = stdout
        if stderr is not None:
            data["stderr"] = stderr
        if stage:
            data["stage"] = list(stage)
        if in_d := inputs.wic_dict():
            data["inputs"] = in_d
        out_d: dict[str, str] = {}
        for oname, spec in outputs._items.items():
            if not isinstance(spec, Output):
                _fail(diagnostics.Code.E102, f"Tool output {oname!r} must be Output(...)", "Wrap in Output(...).")
            out_d[oname] = spec.to_wic_decl(oname)
        if out_d:
            data["outputs"] = out_d
        match body:
            case Exec(prog, args):
                data["command"] = " ".join([_arg_to_tpl(prog), *(_arg_to_tpl(a) for a in args)])
            case Entrypoint(args):
                data["entrypoint"] = " ".join(_arg_to_tpl(a) for a in args)
            case Script(src, interp):
                if interp == ("bash", "-euo", "pipefail"):
                    data["script"] = src
                elif isinstance(interp, str):
                    data["script"] = {"interp": interp, "body": src}
                else:
                    data["script"] = {"interp": list(interp), "body": src}
        self._doc = wic.ToolWicDoc(data, "<python>")
        task, ds = wic.elaborate_tool(self._doc)
        if ds or task is None:
            raise SurfaceError(ds[0])
        self._compiled = task

    @property
    def ref(self) -> str:
        """Canonical `run:` reference string for `.wic` serialization."""
        return self.name

    def to_kernel(self) -> abt.Task:
        """Return the elaborated Kernel Task."""
        return self._compiled

    def to_doc(self) -> wic.ToolWicDoc:
        """Return the Stage-1 validated ToolWicDoc."""
        return self._doc

    def write_wic(self) -> str:
        """Serialize this Tool to canonical YAML 1.2 `.wic` text."""
        return wic.write_wic(self._doc)


def _to_yaml_val(obj: object) -> Any:
    if isinstance(obj, SymExpr):
        if obj.ref_name is not None:
            return syntax.tagged("!*", obj.ref_name)
        if obj.enum_label is not None:
            return obj.enum_label
    if isinstance(obj, (bool, int, float, str)) or obj is None:
        return obj
    if isinstance(obj, (list, tuple)):
        return [_to_yaml_val(x) for x in obj]
    if isinstance(obj, Mapping):
        return {str(k): _to_yaml_val(v) for k, v in obj.items()}
    _fail(diagnostics.Code.E203, f"Unsupported value {obj!r} in binding", "Pass a symbolic handle or literal.")


class CallableTarget(Protocol):
    """Any tool or workflow callable from a Python Step (0.2.0, .cwl, .nf, std, or legacy)."""

    @property
    def name(self) -> str:
        """Default step identifier (e.g. `smina`)."""

    @property
    def ref(self) -> str:
        """Target reference written to `run:` in `.wic`."""

    def to_kernel(self) -> abt.Task | abt.Workflow:
        """Return the Kernel Task or Workflow."""


type _StepRef = Step


class _OutputProxy:
    def __init__(self, owner: _StepRef, rec_t: types.Type) -> None:
        self._owner = owner
        self._rec_t = rec_t

    def _port(self, port: str) -> SymExpr:
        pt = wic.project_output_type(self._rec_t, port)
        if pt is None:
            raise AttributeError(f"Unknown output {port!r} on step {self._owner.name!r}")
        safe_port = re.sub(r"[^A-Za-z0-9_]", "_", port)
        binder = self._owner._out_binds.setdefault(port, f"{self._owner.name}_{safe_port}")
        return SymExpr(pt, ref_name=binder)

    def __getattr__(self, port: str) -> SymExpr:
        return self._port(port)

    def __getitem__(self, port: str) -> SymExpr:
        return self._port(port)


def _register_target(
    out: dict[str, abt.Task | abt.Workflow], name: str, target: abt.Task | abt.Workflow
) -> None:
    if (prev := out.get(name)) is not None and prev != target:
        _fail(
            diagnostics.Code.E202,
            f"Conflicting target name {name!r}",
            "Give each distinct Tool/Workflow a unique name.",
        )
    out[name] = target


class Step:
    """Workflow step wrapping a Tool/Workflow call, Map, Match, or Choose."""

    def __init__(
        self,
        target: CallableTarget | None,
        *,
        name: str | None = None,
        when: SymExpr | None = None,
        tolerate: Sequence[int] | bool | None = None,
        after: Sequence[Self] = (),
        labels: Sequence[Label] = (),
    ) -> None:
        self.name = name or (target.name if target is not None else "step")
        self._target = target
        self._spec: wic.StepDict = {}
        self._maps: list[wic.MapDict] = []
        if target is not None:
            self._spec["run"] = target.ref
        if when is not None:
            self._spec["when"] = when._bool_src()
        if tolerate is True:
            self._spec["on_failure"] = "tolerate"
        elif isinstance(tolerate, Sequence):
            self._spec["on_failure"] = {"tolerate": list(tolerate)}
        if after:
            self._spec["after"] = [s.name for s in after]
        if labels:
            self._spec["labels"] = [l.name for l in labels]
        self._out_binds: dict[str, str] = {}
        self._custom_type: types.Type | None = None
        self._nested_targets: dict[str, abt.Task | abt.Workflow] = {}

    def bind(self, **kwargs: object) -> Self:
        """Bind input ports to symbolic values or literals."""
        in_d = self._spec.setdefault("in", {})
        for k, v in kwargs.items():
            in_d[k] = _to_yaml_val(v)
        return self

    def _result_type(self) -> types.Type:
        if self._custom_type is not None:
            base: types.Type = self._custom_type
        else:
            assert self._target is not None
            kt = self._target.to_kernel()
            base = (
                types.RecordT(statics.check_workflow(kt).output_types)
                if isinstance(kt, abt.Workflow)
                else types.RecordT({o.name: o.typ for o in kt.outputs})
            )
            if "when" in self._spec or "on_failure" in self._spec:
                base = types.opt_t(base)
        for _ in self._maps:
            base = types.ListT(base)
        return base

    @property
    def outputs(self) -> _OutputProxy:
        """Zero-string proxy for this step's output ports."""
        return _OutputProxy(self, self._result_type())

    def _collect_targets(self, out: dict[str, abt.Task | abt.Workflow]) -> None:
        if self._target is not None:
            _register_target(out, self._target.ref, self._target.to_kernel())
        for k, v in self._nested_targets.items():
            _register_target(out, k, v)

    def _to_step_dict(self) -> wic.StepDict:
        d: wic.StepDict = dict(self._spec)  # type: ignore[assignment]
        if self._maps:
            d["map"] = self._maps[0] if len(self._maps) == 1 else list(self._maps)
        if self._out_binds:
            d["out"] = {p: syntax.tagged("!&", b) for p, b in self._out_binds.items()}
        return d


def _param_names(fn: Callable[..., Any], expected: int) -> list[str]:
    params = list(inspect.signature(fn).parameters)
    if len(params) != expected:
        _fail(
            diagnostics.Code.E102,
            f"Callable must take {expected} parameter(s), got {len(params)}",
            f"Accept {expected} parameter(s).",
        )
    for p in params:
        if p in syntax.RESERVED_IDENTS:
            _fail(diagnostics.Code.E102, f"Reserved binder name {p!r}", "Rename lambda parameter.")
    return params


def _param_name(fn: Callable[..., Any]) -> str:
    return _param_names(fn, 1)[0]


def _arm_to_yaml(body: Step | SymExpr, nested: dict[str, abt.Task | abt.Workflow]) -> tuple[Any, types.Type]:
    if isinstance(body, Step):
        body._collect_targets(nested)
        return body._to_step_dict(), body._result_type()
    return _to_yaml_val(body), body.typ


def Map(
    over: SymExpr | Sequence[SymExpr],
    body_fn: Callable[..., Step],
    *,
    name: str | None = None,
    drop_nulls: bool = False,
) -> Step:
    """Symbolic-trace parallel map (single list or lockstep lists) preserving parameter names."""
    if not isinstance(over, SymExpr):
        items = list(over)
        if not items:
            _fail(diagnostics.Code.E102, "Map requires at least one List", "Pass one or more List handles.")
        if len(items) == 1:
            return Map(items[0], body_fn, name=name, drop_nulls=drop_nulls)
        if drop_nulls:
            _fail(
                diagnostics.Code.E102,
                "`drop_nulls` is only supported on single-list `Map`",
                "Filter nulls before lockstep mapping.",
            )
        elem_types: list[types.Type] = []
        for it in items:
            if not isinstance(it.typ, types.ListT):
                _fail(diagnostics.Code.E203, f"Map requires List, got {wic.format_type(it.typ)}", "Pass List handles.")
            elem_types.append(it.typ.elem)
        pnames = _param_names(body_fn, len(items))
        inner = body_fn(*(SymExpr(et, ref_name=pn) for et, pn in zip(elem_types, pnames)))
        mp: wic.MapDict = {
            "over": [_to_yaml_val(it) for it in items],
            "as": [syntax.tagged("!&", pn) for pn in pnames],
        }
        inner._maps.insert(0, mp)
        if name is not None:
            inner.name = name
        return inner

    if not isinstance(over.typ, types.ListT):
        _fail(diagnostics.Code.E203, f"Map requires List, got {wic.format_type(over.typ)}", "Pass a List handle.")
    et = over.typ.elem
    if drop_nulls and types.is_opt(et) and isinstance(et, types.SumT):
        et = et.arms["Some"]
    pname = _param_name(body_fn)
    inner = body_fn(SymExpr(et, ref_name=pname))
    mp = {"over": _to_yaml_val(over), "as": syntax.tagged("!&", pname)}
    if drop_nulls:
        mp["drop_nulls"] = True
    inner._maps.insert(0, mp)
    if name is not None:
        inner.name = name
    return inner


def Match(
    scrutinee: SymExpr,
    *,
    name: str | None = None,
    after: Sequence[Step] = (),
    **arm_fns: Callable[[SymExpr], Step | SymExpr] | None,
) -> Step:
    """Symbolic-trace exhaustive Sum match preserving arm parameter names."""
    if not isinstance(scrutinee.typ, types.SumT):
        _fail(
            diagnostics.Code.E203,
            f"Match requires Sum, got {wic.format_type(scrutinee.typ)}",
            "Match on Sum/Opt/Enum.",
        )
    cases: dict[str, Any] = {}
    nested: dict[str, abt.Task | abt.Workflow] = {}
    arm_t: types.Type | None = None
    for lbl, fn in arm_fns.items():
        if fn is None:
            cases[lbl] = None
            arm_t = arm_t or types.UNIT
        elif callable(fn):
            pname = _param_name(fn)
            res = fn(SymExpr(scrutinee.typ.arms.get(lbl) or types.UNIT, ref_name=pname))
            val, rtype = _arm_to_yaml(res, nested)
            arm_t = arm_t or rtype
            if pname != "_":
                tag = syntax.tagged("!&", pname)
                cases[lbl] = ({"as": tag} | val) if isinstance(res, Step) else {"as": tag, "then": val}
            else:
                cases[lbl] = val
        else:
            cases[lbl] = _to_yaml_val(fn)
    step = Step(None, name=name or "match", after=after)
    step._custom_type = arm_t or types.UNIT
    step._nested_targets = nested
    step._spec["match"] = {"on": _to_yaml_val(scrutinee), "cases": cases}
    return step


def Choose(
    *branches: tuple[SymExpr, Step | SymExpr],
    default: Step | SymExpr,
    name: str | None = None,
    after: Sequence[Step] = (),
) -> Step:
    """Ordered predicate branch with mandatory default."""
    nested: dict[str, abt.Task | abt.Workflow] = {}
    arms: list[wic.ChooseArmDict] = []
    for pred, body in branches:
        val, _ = _arm_to_yaml(body, nested)
        if isinstance(body, Step):
            arm: dict[str, Any] = {"when": pred._bool_src()} | val
        else:
            arm = {"when": pred._bool_src(), "then": val}
        arms.append(cast(wic.ChooseArmDict, arm))
    def_val, def_t = _arm_to_yaml(default, nested)
    arms.append(cast(wic.ChooseArmDict, {"else": def_val}))
    step = Step(None, name=name or "choose", after=after)
    step._custom_type = def_t
    step._nested_targets = nested
    step._spec["choose"] = arms
    return step


class Workflow:
    """Zero-string 0.2.0 Workflow builder compiling 1-to-1 to Kernel `abt.Workflow` and `.wic`."""

    def __init__(
        self,
        name: str,
        *,
        inputs: Inputs,
        steps: Sequence[Step],
        outputs: Outputs,
        tools: Mapping[str, CallableTarget] | None = None,
    ) -> None:
        self.name = name
        targets: dict[str, abt.Task | abt.Workflow] = {}
        for k, v in (tools or {}).items():
            _register_target(targets, k, v.to_kernel())
        for s in steps:
            s._collect_targets(targets)
        data: wic.WorkflowDict = {"workflow": name}
        if in_d := inputs.wic_dict():
            data["inputs"] = in_d
        if steps:
            step_map: dict[str, wic.StepDict] = {}
            for s in steps:
                if s.name in step_map:
                    _fail(
                        diagnostics.Code.E202,
                        f"Duplicate step name {s.name!r}",
                        "Pass a distinct `name=` to each Step.",
                    )
                step_map[s.name] = s._to_step_dict()
            data["steps"] = step_map
        if outputs._items:
            data["outputs"] = {k: _to_yaml_val(v) for k, v in outputs._items.items()}
        self._doc = wic.WorkflowWicDoc(data, "<python>")
        wf, ds = wic.elaborate_workflow(self._doc, syntax.DictResolver(targets))
        if ds or wf is None:
            raise SurfaceError(ds[0])
        self._compiled = wf

    @property
    def ref(self) -> str:
        """Canonical `run:` reference string for `.wic` serialization."""
        return self.name

    def to_kernel(self) -> abt.Workflow:
        """Return the elaborated Kernel Workflow."""
        return self._compiled

    def to_doc(self) -> wic.WorkflowWicDoc:
        """Return the Stage-1 validated WorkflowWicDoc."""
        return self._doc

    def write_wic(self) -> str:
        """Serialize this Workflow to canonical YAML 1.2 `.wic` text."""
        return wic.write_wic(self._doc)
