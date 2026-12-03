"""Zero-string Python 0.2.0 authoring API compiling through `surface/wic.py` (single path)."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import inspect
import json
from typing import Any, Generic, NoReturn, TypeVar

from sophios import diagnostics
from sophios.kernel import abt, statics, types
from . import syntax, wic
from .wic import from_wic

_T = TypeVar("_T")
_D = TypeVar("_D", bound=wic.WicDoc)

__all__ = [
    "Choose", "Entrypoint", "Enum", "Exec", "Flag", "Inputs", "Label", "Labels",
    "Map", "Match", "Needs", "Output", "Outputs", "Repeat", "Runtime", "Script",
    "Step", "SurfaceError", "SymExpr", "SymPred", "Tool", "TypeSpec", "Types",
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


_SYMBOL = object()


def symbol() -> Any:
    """Declare a member symbol inside a `class Mode(Enum):` definition."""
    return _SYMBOL


class Enum:
    """Base class for zero-string Sophios 0.2.0 `Enum` definitions."""

    _enum_type: types.SumT

    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        members = [name for name, val in cls.__dict__.items() if val is _SYMBOL]
        if not members:
            _fail(diagnostics.Code.E102, f"Enum {cls.__name__} needs at least one `symbol()`", "Add `Name = symbol()`.")
        et = types.enum_t(*members)
        cls._enum_type = et
        for name in members:
            setattr(cls, name, SymExpr(et, enum_label=name))


@dataclass(frozen=True, slots=True)
class TypeSpec:
    """Surface type specification optionally carrying a default value (supports `t1 | t2`)."""

    surface_type: syntax.SurfaceType
    default: bool | int | float | str | None = None

    def to_kernel(self) -> types.Type:
        """Lower to a canonical Kernel Type."""
        kt, diags = syntax.lower_surface_type(self.surface_type)
        if diags or kt is None:
            raise SurfaceError(diags[0])
        return kt

    def __or__(self, other: TypeSpec | type[Enum]) -> TypeSpec:
        rhs = _as_spec(other).surface_type
        lm = self.surface_type.members if isinstance(self.surface_type, syntax.UnionT) else (self.surface_type,)
        rm = rhs.members if isinstance(rhs, syntax.UnionT) else (rhs,)
        return TypeSpec(syntax.UnionT(lm + rm))


def _as_spec(raw: TypeSpec | type[Enum] | types.Type) -> TypeSpec:
    if isinstance(raw, TypeSpec):
        return raw
    if isinstance(raw, type) and issubclass(raw, Enum):
        return TypeSpec(raw._enum_type)
    return TypeSpec(raw)


class Types:
    """Zero-string constructors for all 0.2.0 Sophios types."""

    Unit = TypeSpec(types.UNIT)
    Bool = staticmethod(lambda *, default=None: TypeSpec(types.BOOL, default))
    Int = staticmethod(lambda *, default=None: TypeSpec(types.INT, default))
    Float = staticmethod(lambda *, default=None: TypeSpec(types.FLOAT, default))
    String = staticmethod(lambda *, default=None: TypeSpec(types.STRING, default))
    List = staticmethod(lambda elem: TypeSpec(types.ListT(_as_spec(elem).to_kernel())))
    Map = staticmethod(lambda val: TypeSpec(types.MapT(_as_spec(val).to_kernel())))
    Opt = staticmethod(lambda elem: TypeSpec(types.opt_t(_as_spec(elem).to_kernel())))

    @staticmethod
    def File(fmt: str | None = None, *, enc: types.Encoding | None = None, companions: Sequence[str] = ()) -> TypeSpec:
        return TypeSpec(types.FileT(fmt=fmt, enc=enc, companions=frozenset(companions)))

    @staticmethod
    def Dir(fmt: str | None = None, *, of: TypeSpec | type[Enum] | None = None) -> TypeSpec:
        return TypeSpec(types.DirT(fmt=fmt, of=_as_spec(of).to_kernel() if of is not None else None))

    @staticmethod
    def Record(**fields: TypeSpec | type[Enum]) -> TypeSpec:
        return TypeSpec(types.RecordT({k: _as_spec(v).to_kernel() for k, v in fields.items()}))

    @staticmethod
    def Sum(**arms: TypeSpec | type[Enum]) -> TypeSpec:
        return TypeSpec(types.SumT({k: _as_spec(v).to_kernel() for k, v in arms.items()}))


def _fmt_lit(val: object) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, str):
        return json.dumps(val)
    return "null" if val is None else str(val)


@dataclass(frozen=True, slots=True)
class SymPred:
    """Symbolic predicate expression built from Python operators on `SymExpr`."""

    source: str

    def __bool__(self) -> NoReturn:
        raise SurfaceError(
            syntax.diag_err(diagnostics.Code.E206,
                            "Cannot use Python `if`/`bool()` on a symbolic predicate", "Pass to `when=` or `Choose`.")
        )

    def __and__(self, other: SymPred) -> SymPred:
        return SymPred(f"({self.source} and {other.source})")

    def __or__(self, other: SymPred) -> SymPred:
        return SymPred(f"({self.source} or {other.source})")

    def __invert__(self) -> SymPred:
        return SymPred(f"(not {self.source})")


@dataclass(frozen=True, slots=True)
class SymExpr:
    """Symbolic typed handle referencing a port, binder, or Enum symbol."""

    typ: types.Type
    ref_name: str | None = None
    enum_label: str | None = None

    def __bool__(self) -> NoReturn:
        raise SurfaceError(
            syntax.diag_err(diagnostics.Code.E206, "Cannot use Python `if`/`bool()` on a symbolic value",
                            "Use `when=`, `Match`, or `Choose`.")
        )

    def _pred_src(self) -> str:
        if self.ref_name is not None:
            return self.ref_name
        if self.enum_label is not None:
            return f".{self.enum_label}"
        _fail(diagnostics.Code.E206, "Expression cannot appear directly in predicate", "Bind it first.")

    def _cmp(self, op: str, other: object) -> SymPred:
        rsrc = other._pred_src() if isinstance(other, SymExpr) else _fmt_lit(other)
        return SymPred(f"{self._pred_src()} {op} {rsrc}")

    def is_null(self) -> SymPred:
        return SymPred(f"{self._pred_src()} == null")

    def __eq__(self, other: object) -> Any:
        return self._cmp("==", other)

    def __ne__(self, other: object) -> Any:
        return self._cmp("!=", other)

    def __lt__(self, other: object) -> SymPred:
        return self._cmp("<", other)

    def __le__(self, other: object) -> SymPred:
        return self._cmp("<=", other)

    def __gt__(self, other: object) -> SymPred:
        return self._cmp(">", other)

    def __ge__(self, other: object) -> SymPred:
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
        tstr = wic.format_type(_as_spec(self.typ).surface_type)
        prefix = f"{tstr} text from" if self.text else f"{tstr} from"
        if self.stdout:
            return f"{prefix} stdout"
        if self.stderr:
            return f"{prefix} stderr"
        if self.path is not None:
            return f"{prefix} {json.dumps(self.path)}" if self.text else f"{prefix} path {json.dumps(self.path)}"
        return f"{prefix} {json.dumps(self.glob or name)}"


class Inputs:
    """Named port table exposing zero-string attribute handles (`inp.reads`)."""

    def __init__(self, **ports: TypeSpec | type[Enum]) -> None:
        self._specs = {k: _as_spec(v) for k, v in ports.items()}
        self._handles = {k: SymExpr(s.to_kernel(), ref_name=k) for k, s in self._specs.items()}

    def __getattr__(self, name: str) -> SymExpr:
        if name in self._handles:
            return self._handles[name]
        raise AttributeError(f"Unknown input port {name!r}")

    def wic_dict(self) -> dict[str, str]:
        """Return canonical 0.2.0 `inputs:` mapping."""
        return {
            k: f"{wic.format_type(s.surface_type)} = {_fmt_lit(s.default)}" if s.default is not None else wic.format_type(
                s.surface_type)
            for k, s in self._specs.items()
        }


class Outputs:
    """Named output declarations for `Tool` or `Workflow`."""

    def __init__(self, **outputs: Output | SymExpr) -> None:
        self._items = dict(outputs)


@dataclass(frozen=True, slots=True)
class Flag:
    """Conditional argv words emitted when a Bool or Opt port is active."""

    flag: str
    when: SymExpr
    extra: tuple[str | SymExpr | abt.PortRef, ...] = ()


@dataclass(frozen=True, slots=True)
class Repeat:
    """Repeated argv words emitted once per element of a List port."""

    over: SymExpr
    words: tuple[str | SymExpr | abt.PortRef, ...] = ()


@dataclass(frozen=True, slots=True)
class Exec:
    """Direct OS execve tool body (`Command`)."""

    program: str | SymExpr
    args: Sequence[str | SymExpr | abt.PortRef | Flag | Repeat] = ()


@dataclass(frozen=True, slots=True)
class Entrypoint:
    """Container OCI ENTRYPOINT tool body."""

    args: Sequence[str | SymExpr | abt.PortRef | Flag | Repeat] = ()


@dataclass(frozen=True, slots=True)
class Script:
    """Interpreter script tool body."""

    body: str
    interp: tuple[str, ...] = ("bash", "-euo", "pipefail")


def Needs(
    *, cores: int | None = None, memory: str | None = None, disk: str | None = None,
    gpus: int | None = None, time: str | None = None, network: bool | None = None,
    env: Mapping[str, str] | None = None,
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
    if env:
        out["env"] = dict(env)
    return out


def _arg_to_tpl(arg: str | SymExpr | abt.PortRef | Flag | Repeat) -> str:
    match arg:
        case str():
            return arg
        case abt.PortRef(p, f):
            return f"{{{p}.{f}}}" if f else f"{{{p}}}"
        case SymExpr(ref_name=name) if name is not None:
            return f"{{{name}}}"
        case Flag(flag, cond, extra) if cond.ref_name is not None:
            return f"{{{cond.ref_name}: {' '.join([_arg_to_tpl(flag), *(_arg_to_tpl(x) for x in extra)])}}}"
        case Repeat(over, words) if over.ref_name is not None:
            return f"{{{over.ref_name}: {' '.join(_arg_to_tpl(x) for x in words)}}}"
        case _:
            _fail(diagnostics.Code.E102, f"Unsupported command arg {arg!r}",
                  "Use str, port handle, Runtime, Flag, or Repeat.")


class _Compiled(Generic[_T, _D]):
    name: str
    _doc: _D
    _compiled: _T

    def to_kernel(self) -> _T:
        return self._compiled

    def to_doc(self) -> _D:
        return self._doc

    def write_wic(self) -> str:
        return wic.write_wic(self._doc)


class Tool(_Compiled[abt.Task, wic.ToolWicDoc]):
    """Zero-string 0.2.0 Tool builder compiling through `wic.elaborate_tool`."""

    def __init__(
        self, name: str, *, inputs: Inputs, outputs: Outputs, body: Exec | Entrypoint | Script,
        container: str | None = None, needs: wic.NeedsDict | None = None, labels: Sequence[Label] = (),
    ) -> None:
        self.name = name
        data: wic.ToolDict = {"tool": name}
        if container is not None:
            data["container"] = container
        if needs:
            data["needs"] = needs
        if labels:
            data["labels"] = [l.name for l in labels]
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
                if interp != ("bash", "-euo", "pipefail"):
                    data["interp"] = list(interp)
                data["script"] = src
        self._doc = wic.ToolWicDoc(data, "<python>")
        task, ds = wic.elaborate_tool(self._doc)
        if ds or task is None:
            raise SurfaceError(ds[0])
        self._compiled = task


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


class _OutputProxy:
    def __init__(self, owner: Step, rec_t: types.Type) -> None:
        self._owner = owner
        self._rec_t = rec_t

    def __getattr__(self, port: str) -> SymExpr:
        pt = wic.project_output_type(self._rec_t, port)
        if pt is None:
            raise AttributeError(f"Unknown output {port!r} on step {self._owner.name!r}")
        binder = self._owner._out_binds.setdefault(port, f"{self._owner.name}_{port}")
        return SymExpr(pt, ref_name=binder)


class Step:
    """Workflow step wrapping a Tool/Workflow call, Map, Match, or Choose."""

    _seq = 0

    def __init__(
        self, target: Tool | Workflow | None, *, name: str | None = None, when: SymPred | None = None,
        tolerate: Sequence[int] | bool | None = None, after: Sequence[Step] = (), labels: Sequence[Label] = (),
    ) -> None:
        Step._seq += 1
        self.name = name or (target.name if target is not None else f"step_{Step._seq}")
        self._target = target
        self._spec: wic.StepDict = {}
        if target is not None:
            self._spec["run"] = target.name
        if when is not None:
            self._spec["when"] = when.source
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

    def bind(self, **kwargs: object) -> Step:
        """Bind input ports to symbolic values or literals."""
        in_d = self._spec.setdefault("in", {})
        for k, v in kwargs.items():
            in_d[k] = _to_yaml_val(v)
        return self

    def _result_type(self) -> types.Type:
        if self._custom_type is not None:
            return self._custom_type
        assert self._target is not None
        base: types.Type = (
            types.RecordT(statics.check_workflow(self._target.to_kernel()).output_types)
            if isinstance(self._target, Workflow)
            else types.RecordT({o.name: o.typ for o in self._target.to_kernel().outputs})
        )
        if "when" in self._spec or "on_failure" in self._spec:
            base = types.opt_t(base)
        return types.ListT(base) if "map" in self._spec else base

    @property
    def outputs(self) -> _OutputProxy:
        """Zero-string proxy for this step's output ports."""
        return _OutputProxy(self, self._result_type())

    def _collect_targets(self, out: dict[str, abt.Task | abt.Workflow]) -> None:
        if self._target is not None:
            out[self._target.name] = self._target.to_kernel()
        out.update(self._nested_targets)

    def _to_step_dict(self) -> wic.StepDict:
        d: wic.StepDict = dict(self._spec)  # type: ignore[assignment]
        if self._out_binds:
            d["out"] = {p: syntax.tagged("!&", b) for p, b in self._out_binds.items()}
        return d


def _param_name(fn: Callable[..., Any]) -> str:
    params = list(inspect.signature(fn).parameters)
    if len(params) != 1:
        _fail(diagnostics.Code.E102, "Callable must take 1 parameter", "Use `lambda x: ...`.")
    return params[0]


def _arm_to_yaml(body: Step | SymExpr, nested: dict[str, abt.Task | abt.Workflow]) -> tuple[Any, types.Type]:
    if isinstance(body, Step):
        body._collect_targets(nested)
        return body._to_step_dict(), body._result_type()
    return _to_yaml_val(body), body.typ


def Map(over: SymExpr, body_fn: Callable[[SymExpr], Step], *, name: str | None = None, drop_nulls: bool = False) -> Step:
    """Symbolic-trace parallel map preserving `body_fn`'s authored parameter name."""
    if not isinstance(over.typ, types.ListT):
        _fail(diagnostics.Code.E203, f"Map requires List, got {wic.format_type(over.typ)}", "Pass a List handle.")
    et = over.typ.elem
    if drop_nulls and types.is_opt(et) and isinstance(et, types.SumT):
        et = et.arms["Some"]
    pname = _param_name(body_fn)
    inner = body_fn(SymExpr(et, ref_name=pname))
    mp: wic.MapDict = {"over": _to_yaml_val(over), "as": syntax.tagged("!&", pname)}
    if drop_nulls:
        mp["drop_nulls"] = True
    inner._spec["map"] = mp
    if name is not None:
        inner.name = name
    return inner


def Match(
    scrutinee: SymExpr, *, name: str | None = None, after: Sequence[Step] = (),
    **arm_fns: Callable[[SymExpr], Step | SymExpr] | None,
) -> Step:
    """Symbolic-trace exhaustive Sum match preserving arm parameter names."""
    if not isinstance(scrutinee.typ, types.SumT):
        _fail(diagnostics.Code.E203,
              f"Match requires Sum, got {wic.format_type(scrutinee.typ)}", "Match on Sum/Opt/Enum.")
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
            if pname != "_" and pname != lbl.lower():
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
    *branches: tuple[SymPred, Step | SymExpr], default: Step | SymExpr,
    name: str | None = None, after: Sequence[Step] = (),
) -> Step:
    """Ordered predicate branch with mandatory default."""
    nested: dict[str, abt.Task | abt.Workflow] = {}
    br_list: list[wic.ChooseBranchDict] = [{"when": pred.source,
                                            "then": _arm_to_yaml(body, nested)[0]} for pred, body in branches]
    def_val, def_t = _arm_to_yaml(default, nested)
    step = Step(None, name=name or "choose", after=after)
    step._custom_type = def_t
    step._nested_targets = nested
    step._spec["choose"] = {"branches": br_list, "default": def_val}
    return step


class Workflow(_Compiled[abt.Workflow, wic.WorkflowWicDoc]):
    """Zero-string 0.2.0 Workflow builder compiling 1-to-1 to Kernel `abt.Workflow` and `.wic`."""

    def __init__(
        self, name: str, *, inputs: Inputs, steps: Sequence[Step], outputs: Outputs,
        tools: Mapping[str, Tool | Workflow] | None = None,
    ) -> None:
        self.name = name
        targets: dict[str, abt.Task | abt.Workflow] = {k: v.to_kernel() for k, v in (tools or {}).items()}
        for s in steps:
            s._collect_targets(targets)
        data: wic.WorkflowDict = {"workflow": name}
        if in_d := inputs.wic_dict():
            data["inputs"] = in_d
        if steps:
            data["steps"] = {s.name: s._to_step_dict() for s in steps}
        if outputs._items:
            data["outputs"] = {k: _to_yaml_val(v) for k, v in outputs._items.items()}
        self._doc = wic.WorkflowWicDoc(data, "<python>")
        wf, ds = wic.elaborate_workflow(self._doc, syntax.DictResolver(targets))
        if ds or wf is None:
            raise SurfaceError(ds[0])
        self._compiled = wf
