"""Python `@task` decorator turning typed Python functions into portable Kernel `CodeTask` tools."""
from collections.abc import Callable, Mapping, Sequence
import dataclasses
import enum
import inspect
from pathlib import Path
import sys
import types as pytypes
from typing import Any, Annotated, NoReturn, TypeAliasType, Union, get_args, get_origin, get_type_hints, overload

from sophios import diagnostics
from sophios.kernel import abt, statics, types as ktypes
from sophios.surface import lift, syntax, wic
from ._model import Tool, _labels_list
from ._specs import Needs, needs_wic_dict
from .types import Null, _EnumMeta, _TypeSpec, as_type_spec, check_python_constant

__all__ = ["task"]


def _fail(code: diagnostics.Code, msg: str, fix: str) -> NoReturn:
    raise diagnostics.SophiosError(syntax.diag_err(code, msg, fix, diagnostics.SourceSpan("<python>", 1, 1)))


def _resolve_fn_ref(fn: Callable[..., Any]) -> str:
    """Resolve `fn` to a dotted `pkg.mod.fn` import path; reject closures, methods, and bare `__main__` scripts."""
    if not inspect.isfunction(fn) or inspect.iscoroutinefunction(fn):
        _fail(
            diagnostics.Code.E102,
            "`@task` requires a synchronous top-level Python function",
            "Decorate a top-level `def` function (not `async def`).",
        )
    if "<locals>" in fn.__qualname__ or "." in fn.__qualname__:
        _fail(
            diagnostics.Code.E102,
            f"`@task` function {fn.__qualname__!r} must be defined at module top level",
            "Move the function to module scope.",
        )
    mod_name = fn.__module__
    if mod_name == "__main__":
        spec = getattr(sys.modules.get("__main__"), "__spec__", None)
        origin = getattr(spec, "origin", None)
        same_file = bool(origin and Path(origin).resolve() == Path(fn.__code__.co_filename).resolve())
        if spec is not None and isinstance(spec.name, str) and spec.name and spec.name != "__main__" and same_file:
            mod_name = spec.name
        else:
            _fail(
                diagnostics.Code.E102,
                f"`@task` {fn.__name__!r} cannot be defined in bare `__main__`",
                "Put `@task` functions in an importable module (or run with `python -m pkg.mod`).",
            )
    return f"{mod_name}.{fn.__name__}"


def _is_namedtuple_type(obj: object) -> bool:
    match obj:
        case type() if issubclass(obj, tuple) and hasattr(obj, "_fields"):
            return True
        case _:
            return False


def _struct_fields(cls: type[Any]) -> list[tuple[str, ktypes.Type]]:
    """Extract `(field_name, kernel_type)` pairs from a `@dataclass` or `NamedTuple` class."""
    hints = get_type_hints(cls, include_extras=True)
    names = [f.name for f in dataclasses.fields(cls)] if dataclasses.is_dataclass(cls) else list(cls._fields)
    if not names:
        _fail(diagnostics.Code.E102, f"Empty structured type {cls.__name__!r} has no fields", "Add at least one field.")
    out: list[tuple[str, ktypes.Type]] = []
    for name in names:
        if name not in hints:
            _fail(diagnostics.Code.E102, f"Missing type annotation for {cls.__name__}.{name}", "Annotate every field.")
        out.append((name, _py_type_to_kernel(hints[name])))
    return out


def _py_type_to_kernel(ann: Any) -> ktypes.Type:
    """Translate a Python / Sophios type annotation into a strict Kernel `Type`."""
    match ann:
        case TypeAliasType():
            return _py_type_to_kernel(ann.__value__)
        case _TypeSpec(typ=typ):
            return typ
        case _EnumMeta():
            return as_type_spec(ann).typ
        case type() if ann is bool:
            return ktypes.BOOL
        case type() if ann is int:
            return ktypes.INT
        case type() if ann is float:
            return ktypes.FLOAT
        case type() if ann is str:
            return ktypes.STRING
        case type() if ann is Path:
            _fail(
                diagnostics.Code.E102,
                "Bare `Path` is ambiguous between `File` and `Dir`",
                "Annotate with `types.File` / `types.Dir` (or `Annotated[Path, types.File]` / `Annotated[Path, types.Dir]`).",
            )
        case type() if issubclass(ann, enum.Enum):
            members = [m.name for m in ann]
            if not members:
                _fail(diagnostics.Code.E102, f"Enum {ann.__name__!r} has no members", "Add at least one enum member.")
            return ktypes.SumT({m: ktypes.UNIT for m in members})
        case type() if dataclasses.is_dataclass(ann) or _is_namedtuple_type(ann):
            return ktypes.RecordT(dict(_struct_fields(ann)))
        case _ if ann is Any:
            return ktypes.ANY

    origin = get_origin(ann)
    args = get_args(ann)
    match origin:
        case _ if origin is Annotated and len(args) >= 2:
            for meta in args[1:]:
                match meta:
                    case _TypeSpec(typ=typ):
                        return typ
                    case _EnumMeta():
                        return as_type_spec(meta).typ
            return _py_type_to_kernel(args[0])
        case _ if origin in (Union, pytypes.UnionType):
            has_none = type(None) in args
            non_none = [a for a in args if a is not type(None)]
            if not non_none:
                _fail(diagnostics.Code.E102, "`None` is not a valid input type", "Use `T | None` for optional inputs.")
            if len(non_none) > 1:
                _fail(
                    diagnostics.Code.E102,
                    f"`@task` does not support multi-arm union annotation {ann!r}",
                    "Use `T | None` for optionals, an `Enum`, or a structured `@dataclass`/`NamedTuple`.",
                )
            inner = _py_type_to_kernel(non_none[0])
            return ktypes.opt_t(inner) if has_none else inner
        case _ if origin is list and len(args) == 1:
            return ktypes.ListT(_py_type_to_kernel(args[0]))
        case _ if origin is dict and len(args) == 2 and args[0] is str:
            return ktypes.MapT(_py_type_to_kernel(args[1]))
        case _:
            _fail(
                diagnostics.Code.E102,
                f"Unsupported `@task` type annotation {ann!r}",
                "Use Python builtins, `list[T]`, `dict[str, T]`, `T | None`, dataclass/NamedTuple, or `sophios.api.python.types`.",
            )


def _none_to_null(raw: Any) -> Any:
    """Replace Python `None` defaults with `types.Null` for `check_python_constant`."""
    if raw is None:
        return Null
    if isinstance(raw, list):
        return [_none_to_null(it) for it in raw]
    if isinstance(raw, Mapping):
        return {k: _none_to_null(v) for k, v in raw.items()}
    return raw


def _outputs_from_return(ret_ann: Any) -> tuple[abt.OutputDecl, ...]:
    match ret_ann:
        case TypeAliasType():
            return _outputs_from_return(ret_ann.__value__)
        case None:
            return ()
        case type() if ret_ann is type(None):
            return ()
        case type() if dataclasses.is_dataclass(ret_ann) or _is_namedtuple_type(ret_ann):
            return tuple(abt.OutputDecl(fn, ft, None) for fn, ft in _struct_fields(ret_ann))
        case _:
            return (abt.OutputDecl("result", _py_type_to_kernel(ret_ann), None),)


class _CodeTool(Tool):
    """A `Tool` backed by a Kernel `CodeTask` that remains directly callable in Python."""

    __slots__ = ("_fn",)
    _fn: Callable[..., Any]

    def __init__(self, compiled: abt.CodeTask, doc: wic.ToolWicDoc, fn: Callable[..., Any]) -> None:
        object.__setattr__(self, "name", compiled.name)
        object.__setattr__(self, "_compiled", compiled)
        object.__setattr__(self, "_doc", doc)
        object.__setattr__(self, "_run_ref", None)
        object.__setattr__(self, "_fn", fn)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """Invoke the underlying Python function directly."""
        return self._fn(*args, **kwargs)


def _build_code_tool(
    fn: Callable[..., Any],
    *,
    name: str | None,
    container: str | None,
    needs: Needs | None,
    labels: Sequence[str],
) -> _CodeTool:
    fn_ref = _resolve_fn_ref(fn)
    task_name = fn.__name__ if name is None else name
    if not syntax.IDENT_RE.match(task_name) or task_name in syntax.RESERVED_IDENTS:
        _fail(diagnostics.Code.E102, f"Invalid task name {task_name!r}", "Use a non-reserved identifier.")
    sig = inspect.signature(fn)
    hints = get_type_hints(fn, include_extras=True)
    ports: list[abt.PortDecl] = []
    for pname, param in sig.parameters.items():
        if param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            _fail(
                diagnostics.Code.E102,
                f"`@task` does not allow positional-only or varargs parameter {pname!r}",
                "Declare explicit keyword-callable parameters.",
            )
        if pname in syntax.RESERVED_PORT_NAMES:
            _fail(diagnostics.Code.E102, f"Reserved parameter name {pname!r}", "Rename the parameter.")
        if pname not in hints:
            _fail(
                diagnostics.Code.E102,
                f"Missing type annotation for parameter {pname!r}",
                "Annotate every parameter.",
            )
        pt = _py_type_to_kernel(hints[pname])
        default_val = (
            None
            if param.default is inspect.Parameter.empty
            else check_python_constant(_none_to_null(param.default), pt)
        )
        ports.append(abt.PortDecl(pname, pt, default_val))
    if "return" not in hints:
        _fail(
            diagnostics.Code.E102,
            f"Missing return type annotation on {fn.__name__!r}",
            "Annotate the return type (or `-> None`).",
        )
    outputs = _outputs_from_return(hints["return"])

    data: wic.ToolDict = {"tool": task_name}
    if container is not None:
        data["container"] = container
    if needs is not None and (nd := needs_wic_dict(needs)):
        data["needs"] = nd
    if labels:
        data["labels"] = _labels_list(labels)
    if ports:
        data["inputs"] = {p.name: lift.format_port_decl(p) for p in ports}
    if outputs:
        data["outputs"] = {o.name: wic.format_type(o.typ) for o in outputs}
    data["python"] = fn_ref
    compiled, diags = wic.elaborate_tool(wic.ToolWicDoc(data))
    if diags or not isinstance(compiled, abt.CodeTask):
        raise diagnostics.SophiosError(diags[0])
    checked = statics.check_task(compiled)
    if checked:
        raise diagnostics.SophiosError(wic.static_error_to_diagnostic(checked[0]))
    lifted, ldiags = lift.to_wic_doc(compiled)
    assert isinstance(lifted, wic.ToolWicDoc) and not ldiags, ldiags
    return _CodeTool(compiled, lifted, fn)


@overload
def task(fn: Callable[..., Any]) -> _CodeTool: ...


@overload
def task(
    *,
    name: str | None = None,
    container: str | None = None,
    needs: Needs | None = None,
    labels: Sequence[str] = (),
) -> Callable[[Callable[..., Any]], _CodeTool]: ...


def task(
    fn: Callable[..., Any] | None = None,
    *,
    name: str | None = None,
    container: str | None = None,
    needs: Needs | None = None,
    labels: Sequence[str] = (),
) -> _CodeTool | Callable[[Callable[..., Any]], _CodeTool]:
    """Decorate a typed top-level Python function as a portable Sophios `CodeTask` `Tool`.

    The returned object is both a `Tool` (for `Step`, `.write()`, `.compile()`, `.emit()`)
    and directly callable in Python.
    """
    if fn is not None:
        return _build_code_tool(fn, name=name, container=container, needs=needs, labels=labels)
    return lambda target: _build_code_tool(target, name=name, container=container, needs=needs, labels=labels)
