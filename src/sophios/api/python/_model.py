"""Core 0.2.0 `Tool`, `Step`, and `Workflow` authoring and compilation classes."""
import asyncio
from collections.abc import Callable, Mapping, Sequence
import math
from pathlib import Path
import re
import sys
from typing import Any, NoReturn, Self, overload
from ruamel.yaml.comments import TaggedScalar

import graphviz

from sophios import config as sophios_config, diagnostics, driver, runners
from sophios.doors.cwl import CwlImporter
from sophios.doors.protocols import Artifact, sanitize_ident
from sophios.kernel import abt, statics, types as ktypes
from sophios.runtime import RunHandle, RunResult, backends, local
from sophios.surface import infer as surface_infer, lift, schema, syntax, wic
from ._specs import (
    Inputs,
    Needs,
    Outputs,
    Stage,
    StageData,
    StageText,
    _Capture,
    _is_type_like,
    inputs_wic_dict,
    needs_wic_dict,
    stage_wic_dict,
)
from .types import (
    CommandArg,
    Null,
    TypeLike,
    _CaseToken,
    _InputExpr,
    _JoinArg,
    _PredExpr,
    _RuntimeHole,
    _SymExpr,
    _TypeSpec,
    _fail,
    as_type_spec,
    case_keys,
    check_python_constant,
    in_scope,
    render_cmd_arg,
)

__all__ = ["Step", "Tool", "Workflow"]


def _raise_diags(diags: Sequence[diagnostics.Diagnostic]) -> NoReturn:
    errors = [d for d in diags if d.severity is diagnostics.Severity.ERROR]
    raise diagnostics.SophiosError(errors if errors else diags)


def _unwrap_single_field(typ: ktypes.Type) -> tuple[str, ktypes.Type] | None:
    """Peel List/Opt wrappers to detect a 1-field RecordT, returning `(field, projected_type)`."""
    match typ:
        case ktypes.RecordT(items) if len(items) == 1:
            return items[0]
        case ktypes.RecordT():
            return None
        case ktypes.ListT(elem):
            inner = _unwrap_single_field(elem)
            return None if inner is None else (inner[0], ktypes.ListT(inner[1]))
        case ktypes.SumT() as st if ktypes.is_opt(st):
            inner = _unwrap_single_field(st.arms["Some"])
            return None if inner is None else (inner[0], ktypes.opt_t(inner[1]))
        case _:
            return None


def _is_empty_record(typ: ktypes.Type) -> bool:
    match typ:
        case ktypes.RecordT(()):
            return True
        case ktypes.ListT(elem):
            return _is_empty_record(elem)
        case ktypes.SumT() as st if ktypes.is_opt(st):
            return _is_empty_record(st.arms["Some"])
        case _:
            return False


def _is_record_list(typ: ktypes.Type) -> bool:
    return isinstance(typ, ktypes.ListT) and isinstance(typ.elem, ktypes.RecordT)


def _step_as_handle(step: "Step", accepts: Callable[[ktypes.Type], bool] | None = None) -> _SymExpr:
    """Resolve a bare `Step` to a handle; unwrap 1-port call steps unless `accepts(whole.typ)` holds."""
    handle = step._handle()
    if step._custom_type is None:
        if _is_empty_record(handle._typ):
            _fail(
                diagnostics.Code.E203,
                f"Step {step.name!r} has no outputs",
                "Reference a step that produces at least one output.",
            )
        if accepts is not None and accepts(handle._typ):
            return handle
        if (single := _unwrap_single_field(handle._typ)) is not None:
            return _SymExpr(single[1], f"{handle._ref_name}.{single[0]}", handle._declared)
    return handle


def _as_handle(raw: object, accepts: Callable[[ktypes.Type], bool] | None = None) -> Any:
    return _step_as_handle(raw, accepts) if isinstance(raw, Step) else raw


def _has_sym_expr(raw: object) -> bool:
    match raw:
        case _PredExpr() | Step():
            return True
        case list() | tuple():
            return any(_has_sym_expr(it) for it in raw)
        case Mapping():
            return any(_has_sym_expr(v) for v in raw.values())
        case _:
            return False


def _written_or_none(raw: object, expected: ktypes.Type) -> Any:
    """`raw` lowered against `expected`, or None when it does not match."""
    try:
        return _arg_to_wic_val(raw, expected)
    except diagnostics.SophiosError:
        return None


def _arg_to_wic_val(raw: object, expected: ktypes.Type | None = None) -> Any:
    """Validate and lower a Python call/output value to its canonical `.wic` YAML node."""
    if raw is None:
        _fail(
            diagnostics.Code.E203,
            "`None` is not a valid 0.2.0 port binding or output value",
            "Omit the keyword argument to use default/inference, or pass `types.Null` to bind `null`.",
        )
    match raw:
        case Path() if expected is None:
            _fail(diagnostics.Code.E203, f"Path {str(raw)!r} needs a File or Dir port",
                  "Bind it to a File or Dir port.")
        case Path() if isinstance(expected, (ktypes.FileT, ktypes.DirT)):
            check_python_constant(raw, expected)
            return syntax.tagged("!ii", raw.as_posix())
        case _CaseToken(typ, label):
            if expected is not None:
                _, cdiags = wic.coerce_expr(
                    abt.InjExpr(label, abt.Lit(abt.UNIT_VAL), typ),
                    typ,
                    expected,
                )
                if cdiags:
                    _raise_diags(cdiags)
            return label
        case Step():
            fits = (lambda t: not wic.coerce_expr(abt.Var("_probe"), t, expected)[1]) if expected is not None else None
            return _arg_to_wic_val(_step_as_handle(raw, fits), expected)
        case _SymExpr():
            if expected is not None:
                _, cdiags = wic.coerce_expr(abt.Var("_probe"), raw._typ, expected)
                if cdiags:
                    _raise_diags(cdiags)
            return syntax.tagged("!*", raw._ref_name)
        case _PredExpr():
            _fail(
                diagnostics.Code.E206,
                "Predicate expression can only be used in `.when(...)` or `Step.choose`, not as a data value",
                "Pass a port handle, step output, or constant value.",
            )
    if expected is not None and _has_sym_expr(raw):
        match expected:
            case ktypes.SumT() if ktypes.is_opt(expected):
                return _arg_to_wic_val(raw, expected.arms["Some"])
            case ktypes.ListT(elem) if isinstance(raw, (list, tuple)):
                return [_arg_to_wic_val(it, elem) for it in raw]
            case ktypes.MapT(val_t) if isinstance(raw, Mapping):
                out_map: dict[str, Any] = {}
                for k, v in raw.items():
                    if not isinstance(k, str):
                        _fail(diagnostics.Code.E203, f"Map key must be str, got {k!r}", "Use string keys.")
                    out_map[k] = _arg_to_wic_val(v, val_t)
                return out_map
            case ktypes.RecordT(rec_items) if isinstance(raw, Mapping):
                expected_keys = set(expected.fields)
                for ek in raw:
                    if ek not in expected_keys:
                        _fail(diagnostics.Code.E203,
                              f"Unexpected Record field {ek!r}", f"Allowed: {sorted(expected_keys)}.")
                out_rec: dict[str, Any] = {}
                for fn, ft in rec_items:
                    if fn not in raw:
                        _fail(diagnostics.Code.E203, f"Missing Record field {fn!r}", f"Provide field `{fn}`.")
                    out_rec[fn] = _arg_to_wic_val(raw[fn], ft)
                return out_rec
            case ktypes.SumT() if syntax.is_union_sum(expected):
                picked = syntax.union_arm(raw, expected, _written_or_none)
                if isinstance(picked, diagnostics.Diagnostic):
                    raise diagnostics.SophiosError(picked)
                return lift.union_yaml(picked[0], picked[1], expected)
            case ktypes.SumT() if isinstance(raw, Mapping) and len(raw) == 1:
                tag, payload = next(iter(raw.items()))
                if isinstance(tag, str) and tag in expected.arms:
                    return {tag: _arg_to_wic_val(payload, expected.arms[tag])}
    if expected is not None:
        checked = check_python_constant(raw, expected)
        return lift.val_to_yaml(checked, expected)
    if raw is Null:
        _fail(diagnostics.Code.E203, "`Null` requires an explicit `Opt(...)` type context", "Bind `Null` to an `Opt` port.")
    if isinstance(raw, (bool, int, str)):
        return raw
    if isinstance(raw, float):
        if not math.isfinite(raw):
            _fail(diagnostics.Code.E203, f"Non-finite float {raw!r}", "Pass a finite float.")
        return raw
    if isinstance(raw, Mapping) and raw:
        rec_out: dict[str, Any] = {}
        for rk, rv in raw.items():
            if not isinstance(rk, str) or not syntax.IDENT_RE.match(rk):
                _fail(diagnostics.Code.E203, f"Invalid record field name {rk!r}", "Use valid identifier keys.")
            rec_out[rk] = _arg_to_wic_val(rv, None)
        return rec_out
    _fail(
        diagnostics.Code.E203,
        f"Value {raw!r} requires a declared port type context",
        "Bind container literals to a typed `Tool`/`Workflow` port.",
    )


def _default_search_paths(
    ref: str | Path | None,
    base_dir: Path | None,
    search_dirs: Sequence[Path],
    namespace_dirs: Mapping[str, Sequence[Path]] | None,
) -> tuple[Sequence[Path], Mapping[str, Sequence[Path]] | None]:
    """Load `sophios.toml` search paths when neither `search_dirs` nor `namespace_dirs` was given."""
    if search_dirs or namespace_dirs is not None:
        return search_dirs, namespace_dirs
    start: Path | None = base_dir
    if isinstance(ref, (str, Path)):
        raw_path = Path(str(ref).partition("#")[0])
        cand = raw_path if raw_path.is_absolute() else (base_dir or Path.cwd()) / raw_path
        if cand.exists():
            start = cand
    cfg_search, cfg_ns = sophios_config.resolve_search_paths(start)
    return tuple(cfg_search), (cfg_ns or None)


def _find_v02_wic_file(
    ref: str | Path,
    *,
    base_dir: Path | None,
    search_dirs: Sequence[Path],
    namespace_dirs: Mapping[str, Sequence[Path]] | None,
) -> tuple[Path, str] | None:
    """Resolve `ref` via `CompositeResolver.find_file`; return `(path, text)` if it is `.wic`."""
    ref_str = str(ref)
    if "#" in ref_str:
        return None
    resolver = driver.CompositeResolver(base_dir=base_dir, search_dirs=search_dirs, namespace_dirs=namespace_dirs)
    resolved = resolver.find_file(ref_str)
    if resolved is None or resolved.suffix.lower() != ".wic":
        return None
    return resolved, resolved.read_text(encoding="utf-8")


class Tool:
    """Immutable 0.2.0 tool description compiling 1-to-1 to a Kernel `Task` and `.wic`.

    A `Tool` wraps a single containerized (or host) command or script with typed
    inputs, output captures, optional working-directory staging, environment
    variables, and hardware/scheduler requirements (`Needs`).

    Provide exactly one execution body: `command=`, `entrypoint=`, `script=`, or `python=`.
    """

    __slots__ = ("_compiled", "_doc", "_run_ref", "name")
    name: str
    _doc: wic.ToolWicDoc | None
    _compiled: abt.Task
    _run_ref: str | None

    def __init__(
        self,
        name: str,
        *,
        inputs: Inputs | None = None,
        outputs: Outputs | None = None,
        command: Sequence[CommandArg] | None = None,
        entrypoint: Sequence[CommandArg] | None = None,
        script: str | None = None,
        python: str | None = None,
        args: Sequence[CommandArg] | None = None,
        interp: str | Sequence[str] | None = None,
        container: str | None = None,
        env: Mapping[str, str | _SymExpr | _RuntimeHole | _JoinArg] | None = None,
        needs: Needs | None = None,
        stage: Sequence[Stage | StageData | StageText] = (),
        stdin: _SymExpr | None = None,
        labels: Sequence[str] = (),
        secrets: Sequence[str] = (),
    ) -> None:
        """Build and statically validate a 0.2.0 `Tool`.

        Args:
            name: Identifier matching `[A-Za-z_][A-Za-z0-9_]*` and not reserved.
            inputs: Declared input ports (`Inputs(...)`).
            outputs: Declared output ports (`Outputs(...)`) mapping port names to
                captures (`stdout`, `stderr`, `path(...)`, `glob(...)`, or `read(...)`),
                or bare types when `python=` is set.
            command: Explicit argv sequence overriding the container entrypoint.
                Mutually exclusive with `entrypoint`, `script`, and `python`.
            entrypoint: Arguments passed to the container image's `ENTRYPOINT`.
                Mutually exclusive with `command`, `script`, and `python`.
            script: Script body executed by `interp` (defaults to `bash -euo pipefail`).
                Mutually exclusive with `command`, `entrypoint`, and `python`.
            python: Importable dotted `pkg.mod.fn` callable reference executed as a
                portable `CodeTask`. Mutually exclusive with `command`, `entrypoint`, and `script`.
            interp: Interpreter command for `script` (for example `'python3'` or
                `['python3', '-u']`). Only valid alongside `script`.
            container: Container image reference (for example `'debian:bookworm-slim'`).
                Omit to run directly on the host.
            env: Environment variables mapped to literal/template strings or input handles.
            needs: Hardware and scheduler requirements (`Needs(...)`).
            stage: Files, directories, or templated text materialized into the task workdir.
            stdin: Tool input port handle (`inp.<file_port>`) connected to standard input.
            labels: Scheduling labels attached to the tool (emitted as Nextflow `label` directives).
            secrets: Credential environment-variable names injected securely at runtime.

        Raises:
            TypeError: If `inputs`, `outputs`, `needs`, `stage`, `command`,
                or `entrypoint` receives a value of the wrong type.
            SophiosError: With `E102`/`E201`–`E206` if the tool declaration fails syntax
                or static type checking.
        """
        if not syntax.IDENT_RE.match(name) or name in syntax.RESERVED_IDENTS:
            _fail(diagnostics.Code.E102, f"Invalid Tool name {name!r}", "Use a valid identifier for `Tool` name.")
        for param, val, cls_t in (("inputs", inputs, Inputs), ("outputs", outputs, Outputs), ("needs", needs, Needs)):
            if val is not None and not isinstance(val, cls_t):
                raise TypeError(f"`{param}` must be a `sophios.api.python.{cls_t.__name__}` instance, not a plain dict")

        modes = [m for m in (command, entrypoint, script, python) if m is not None]
        if len(modes) != 1:
            _fail(
                diagnostics.Code.E102,
                f"Tool {name!r} requires exactly one of `command=`, `entrypoint=`, `script=`, or `python=`",
                "Specify one execution body (`command=[...]`, `entrypoint=[...]`, `script='...'`, or `python='pkg.mod.fn'`).",
            )
        if python is not None and not isinstance(python, str):
            raise TypeError("`python=` must be a dotted `module.function` string")
        if interp is not None and script is None:
            _fail(diagnostics.Code.E102, "`interp=` is only valid alongside `script=`", "Remove `interp=` or use `script=`.")
        if args is not None and script is None:
            _fail(diagnostics.Code.E102, "`args=` is only valid alongside `script=`",
                  "Pass arguments in `command=`/`entrypoint=` or use `script=`.")

        data: wic.ToolDict = {"tool": name}
        if container is not None:
            data["container"] = container
        if needs is not None and (nd := needs_wic_dict(needs)):
            data["needs"] = nd
        if labels:
            data["labels"] = _labels_list(labels)
        if secrets:
            data["secrets"] = _secrets_list(secrets)
        if env:
            env_d: dict[str, str] = {}
            for ek, ev in env.items():
                if isinstance(ev, _JoinArg):
                    env_d[ek] = ev.env_source
                elif isinstance(ev, (_RuntimeHole, _InputExpr)):
                    env_d[ek] = render_cmd_arg(ev)
                elif isinstance(ev, _PredExpr):
                    _fail(diagnostics.Code.E102, f"Invalid env handle {ek!r}", "Use an input handle or template str.")
                else:
                    env_d[ek] = str(ev)
            data["env"] = env_d
        if stdin is not None:
            if not isinstance(stdin, _InputExpr):
                _fail(diagnostics.Code.E102, "`stdin=` must be a Tool input port handle", "Pass `inp.<file_port>`.")
            data["stdin"] = stdin._ref_name
        eff_stdout: str | None = None
        eff_stderr: str | None = None
        if stage:
            st_list: list[schema.StageDict] = []
            for st_item in stage:
                match st_item:
                    case Stage() | StageData() | StageText():
                        st_list.append(stage_wic_dict(st_item))
                    case _:
                        raise TypeError("`stage` items must be `Stage`, `StageData`, or `StageText` instances")
            data["stage"] = st_list
        if inputs is not None and (in_d := inputs_wic_dict(inputs)):
            data["inputs"] = in_d
        if outputs is not None and outputs._items:
            out_d: dict[str, str] = {}
            if python is not None:
                for oname, spec in outputs._items.items():
                    if isinstance(spec, _Capture):
                        _fail(
                            diagnostics.Code.E102,
                            f"`python=` tool output {oname!r} cannot declare a capture",
                            "Pass a bare type (for example `Outputs(result=types.Int)`).",
                        )
                    if not _is_type_like(spec):
                        raise TypeError(
                            f"`python=` tool output {oname!r} must be a type specification, got {spec!r}"
                        )
                    out_spec = as_type_spec(spec)
                    if out_spec.default is not None:
                        _fail(
                            diagnostics.Code.E102,
                            f"Output port {oname!r} cannot declare `default=`",
                            "Remove `default=` from the output type.",
                        )
                    out_d[oname] = wic.format_type(out_spec.typ)
            else:
                for oname, spec in outputs._items.items():
                    if not isinstance(spec, _Capture):
                        raise TypeError(
                            f"Tool output {oname!r} must be a capture (`stdout`, `stderr`, `path(...)`, `glob(...)`, or `read(...)`)"
                        )
                    out_d[oname] = spec.to_wic_decl()
                    if spec.stream_kind == "stdout" and spec.stream_file is not None:
                        if eff_stdout is not None and eff_stdout != spec.stream_file:
                            _fail(
                                diagnostics.Code.E102,
                                f"Conflicting stdout filenames {eff_stdout!r} and {spec.stream_file!r}",
                                "Name the stdout file once (for example `stdout('counts.txt')`).",
                            )
                        eff_stdout = spec.stream_file
                    elif spec.stream_kind == "stderr" and spec.stream_file is not None:
                        if eff_stderr is not None and eff_stderr != spec.stream_file:
                            _fail(
                                diagnostics.Code.E102,
                                f"Conflicting stderr filenames {eff_stderr!r} and {spec.stream_file!r}",
                                "Name the stderr file once (for example `stderr('err.log')`).",
                            )
                        eff_stderr = spec.stream_file
            data["outputs"] = out_d
        if eff_stdout is not None:
            data["stdout"] = eff_stdout
        if eff_stderr is not None:
            data["stderr"] = eff_stderr

        if command is not None:
            if isinstance(command, str):
                raise TypeError("`command=` must be a sequence of argv words/handles, not a bare string")
            if not command:
                _fail(diagnostics.Code.E102, "`command=` cannot be empty", "Provide the program and arguments.")
            data["command"] = " ".join(render_cmd_arg(a) for a in command)
        elif entrypoint is not None:
            if isinstance(entrypoint, str):
                raise TypeError("`entrypoint=` must be a sequence of argv words/handles, not a bare string")
            data["entrypoint"] = " ".join(render_cmd_arg(a) for a in entrypoint)
        elif python is not None:
            data["python"] = python
        else:
            assert script is not None
            if args is not None:
                if isinstance(args, str):
                    raise TypeError("`args=` must be a sequence of argv words/handles, not a bare string")
                if args:
                    data["args"] = " ".join(render_cmd_arg(a) for a in args)
            if interp is None or tuple(interp) == ("bash", "-euo", "pipefail") or interp == "bash":
                data["script"] = script
            else:
                interp_val: str | list[str] = interp if isinstance(interp, str) else list(interp)
                data["script"] = {"interp": interp_val, "body": script}

        doc = wic.ToolWicDoc(data, "<python>")
        task, ds = wic.elaborate_tool(doc)
        if ds or task is None:
            _raise_diags(ds)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "_doc", doc)
        object.__setattr__(self, "_compiled", task)
        object.__setattr__(self, "_run_ref", None)

    def __setattr__(self, attr: str, value: object) -> None:
        raise AttributeError("`Tool` instances are immutable")

    @classmethod
    def _from_task(
        cls,
        name: str,
        task: abt.Task,
        *,
        doc: wic.ToolWicDoc | None = None,
        run_ref: str | None = None,
    ) -> Self:
        inst = object.__new__(cls)
        object.__setattr__(inst, "name", name)
        object.__setattr__(inst, "_doc", doc)
        object.__setattr__(inst, "_compiled", task)
        object.__setattr__(inst, "_run_ref", run_ref)
        return inst

    @classmethod
    def _load_clt(cls, clt: Any, *, base_dir: Path | None = None) -> Self:
        if hasattr(clt, "save") and callable(clt.save) and type(clt).__name__ == "CommandLineTool":
            raw_doc = clt.save(top=True, relative_uris=False)
            tool_name = sanitize_ident(str(raw_doc.get("id") or "cwl_tool").rsplit("#", 1)[-1])
        else:
            raw_doc = dict(clt)
            if raw_doc.get("class") == "Workflow":
                _fail(
                    diagnostics.Code.E103,
                    "CWL `Workflow` cannot be loaded with `Tool.load`",
                    "Write the CWL Workflow to disk and call `Workflow.load(path)`.",
                )
            if raw_doc.get("class") != "CommandLineTool":
                raise TypeError("`Tool.load` requires a CWL `CommandLineTool` mapping (`class: CommandLineTool`)")
            tool_name = sanitize_ident(str(raw_doc.get("id") or "cwl_tool").rsplit("#", 1)[-1])
        yaml_text = syntax.dump_yaml(raw_doc)
        loaded, ds = CwlImporter().load_string(yaml_text, tool_name, base_dir=base_dir)
        if ds or loaded is None:
            _raise_diags(ds)
        assert isinstance(loaded, (abt.ExecTask, abt.ScriptTask, abt.OpaqueTask, abt.CodeTask))
        doc: wic.ToolWicDoc | None = None
        if isinstance(loaded, (abt.ExecTask, abt.ScriptTask)):
            converted, _ = wic.to_wic_doc(loaded)
            if isinstance(converted, wic.ToolWicDoc):
                doc = converted
        return cls._from_task(tool_name, loaded, doc=doc)

    @classmethod
    def _load_wic_tool(cls, raw_text: str, src_path: str, run_ref: str | None) -> Self:
        doc, pdiags = wic.parse_wic(raw_text, src_path)
        if pdiags or doc is None:
            _raise_diags(pdiags)
        if not isinstance(doc, wic.ToolWicDoc):
            _fail(
                diagnostics.Code.E203,
                f"Document {src_path!r} declares `workflow:`, not `tool:`",
                "Use `Workflow.load(...)` for workflow documents.",
            )
        task, ediags = wic.elaborate_tool(doc)
        if ediags or task is None:
            _raise_diags(ediags)
        return cls._from_task(task.name, task, doc=doc, run_ref=run_ref)

    @classmethod
    def load(
        cls,
        ref: Any = None,
        *,
        text: str | None = None,
        base_dir: Path | None = None,
        search_dirs: Sequence[Path] = (),
        namespace_dirs: Mapping[str, Sequence[Path]] | None = None,
    ) -> Self:
        """Load a tool from `.wic`, `.cwl`, `.nf#PROCESS`, `std/`, raw `.wic` text, or a CWL `CommandLineTool`.

        Args:
            ref: Path, stem, Nextflow `path/to/module.nf#PROCESS`, `cwl_utils`
                `CommandLineTool`, or raw CWL `CommandLineTool` mapping.
            text: Raw 0.2.0 `tool:` `.wic` YAML text (mutually exclusive with `ref`).
            base_dir: Directory used to resolve relative references (defaults to CWD).
            search_dirs: Additional directories searched in order for relative references.
            namespace_dirs: Optional namespace-keyed search directories (from `sophios.toml`).

        Returns:
            An immutable `Tool` wrapping the loaded Kernel task.

        Raises:
            TypeError: If neither or both of `ref` and `text` are given, or `ref` has an unsupported type.
            SophiosError: With `E104` if not found, `E101`–`E103` on parse errors, or
                `E203` if the target is a `Workflow` rather than a `Tool`.
        """
        if text is not None:
            if ref is not None:
                raise TypeError("Pass either `ref` or `text=`, not both")
            return cls._load_wic_tool(text, "<string>", None)
        if ref is None:
            raise TypeError("`Tool.load` requires a path/reference, CWL `CommandLineTool`, or `text=`")
        is_clt = (
            (hasattr(ref, "save") and callable(ref.save) and type(ref).__name__ == "CommandLineTool")
            or isinstance(ref, Mapping)
        )
        if is_clt:
            return cls._load_clt(ref, base_dir=base_dir)
        if not isinstance(ref, (str, Path)):
            raise TypeError(
                "`Tool.load` expects a path/reference, `cwl_utils` `CommandLineTool`, or CWL `CommandLineTool` mapping"
            )
        search_dirs, namespace_dirs = _default_search_paths(ref, base_dir, search_dirs, namespace_dirs)
        found = _find_v02_wic_file(ref, base_dir=base_dir, search_dirs=search_dirs, namespace_dirs=namespace_dirs)
        if found is not None:
            wic_file, raw_wic = found
            return cls._load_wic_tool(raw_wic, str(wic_file), str(ref))
        loaded = driver.load(ref, base_dir=base_dir, search_dirs=search_dirs, namespace_dirs=namespace_dirs)
        obj = loaded.kernel
        is_cwl_wf = (
            isinstance(obj, abt.OpaqueTask)
            and obj.dialect == "cwl"
            and isinstance(obj.payload, Mapping)
            and bool(obj.payload.get("is_workflow"))
        )
        if isinstance(obj, abt.Workflow) or is_cwl_wf:
            _fail(
                diagnostics.Code.E203,
                f"Target {str(ref)!r} is a Workflow, not a Tool",
                "Use `Workflow.load(...)` instead of `Tool.load(...)`.",
            )
        return cls._from_task(loaded.name, obj, run_ref=str(ref))

    def to_kernel(self) -> abt.Task:
        """Return the statically checked Kernel `Task` (`ExecTask`, `ScriptTask`, or `OpaqueTask`).

        Returns:
            The underlying immutable Kernel task representation.
        """
        return self._compiled

    def write(
        self,
        path: Path | str | None = None,
        *,
        convert: bool = False,
        scaffold: bool = False,
    ) -> str:
        """Serialize this `Tool` to canonical 0.2.0 `.wic` YAML text, optionally writing `path`.

        Tools constructed in Python or loaded from native 0.2.0 `.wic` already have native
        `.wic` text. Tools loaded from `.cwl` or `.nf` require `convert=True` to
        lift portable definitions into `.wic` (or `scaffold=True` for an editable stub).

        Args:
            path: Optional file path to write the UTF-8 `.wic` text to.
            convert: Convert a foreign-loaded portable tool into `.wic` text.
            scaffold: Emit an editable `.wic` stub when a foreign tool is opaque.

        Returns:
            Canonical UTF-8 `.wic` YAML text.

        Raises:
            SophiosError: With `E301` if the tool was only loaded from a foreign format
                and `convert=False`, or if an opaque tool cannot be converted without
                `scaffold=True`.
        """
        if scaffold:
            rendered = wic.write_wic(_to_wic_doc(self._compiled, scaffold=True))
        elif self._doc is not None:
            rendered = wic.write_wic(self._doc)
        elif not convert:
            _refuse_unconverted("Tool", self.name, self._run_ref)
        else:
            rendered = wic.write_wic(_convert(self._compiled))
        if path is not None:
            dest = Path(path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(rendered, encoding="utf-8")
        return rendered

    def emit(self, target: str = "cwl") -> Artifact:
        """Emit a standalone target artifact for this `Tool` through the registered back door.

        On `'cwl'`, returns a standalone CWL v1.2 `CommandLineTool` (`<name>.cwl`).
        On `'nextflow'`, returns a standalone Nextflow DSL2 bundle. Call `.write(out)`
        on the returned `Artifact` to save it to disk.

        Args:
            target: Target backend name: `'cwl'` (default) or `'nextflow'`.

        Returns:
            A compiled target `Artifact` with `.root_file`, `.files`, and `.write(out)`.

        Raises:
            ValueError: If `target` is not `'cwl'` or `'nextflow'`.
            SophiosError: With `E301`–`E303` if the target refuses this tool.
        """
        if target not in ("cwl", "nextflow"):
            raise ValueError(f"unknown target {target!r}; the targets are cwl, nextflow")
        res = driver.compile_task(self._compiled, target=target)
        if not res.ok or res.artifact is None:
            _raise_diags(res.diagnostics)
        return res.artifact


type _CallTarget = Tool | Workflow


_NAME_IN_PREDICATE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")


def _record_fields(typ: ktypes.Type) -> tuple[str, ...]:
    """The output ports of a step's result type, under any `List` or `Opt` its `each` and `when` add."""
    if isinstance(typ, ktypes.ListT):
        return _record_fields(typ.elem)
    if ktypes.is_opt(typ):
        return _record_fields(typ.arms["Some"])
    return tuple(name for name, _ in typ.items) if isinstance(typ, ktypes.RecordT) else ()


def _read_refs(node: object) -> frozenset[str]:
    """Every reference a workflow document reads, with its fields (`name.port`): its `!*` references and those in its
    `when:` predicates. A document written in place in a step's `run:` has names of its own and is not read into."""
    match node:
        case TaggedScalar():
            return frozenset({str(node.value)}) if syntax.tag_of(node) == "!*" else frozenset()
        case list() | tuple():
            return frozenset().union(*(_read_refs(item) for item in node))
        case dict():
            refs: set[str] = set()
            for key, value in node.items():
                if key == "when" and isinstance(value, str):
                    refs.update(_NAME_IN_PREDICATE.findall(value))
                elif not (key == "run" and isinstance(value, dict)):
                    refs.update(_read_refs(value))
            return frozenset(refs)
        case _:
            return frozenset()


def _read_names(node: object) -> frozenset[str]:
    """Every name a workflow document reads."""
    return frozenset(ref.split(".", 1)[0] for ref in _read_refs(node))


def _register_target(
    out: dict[str, abt.Task | abt.Workflow], name: str, target: abt.Task | abt.Workflow
) -> None:
    if (prev := out.get(name)) is not None and prev != target:
        _fail(
            diagnostics.Code.E202,
            f"{name!r} names two different tools, workflows or files in this workflow and its sub-workflows",
            "Give each distinct `Tool` or sub-`Workflow` its own name, "
            "and load two files that share a reference by paths that tell them apart.",
        )
    out[name] = target


def _reference(run_ref: str) -> str:
    """A reference as `run:` writes it: a native `.wic` file without its ending."""
    return run_ref.removesuffix(".wic")


def _run_value(target: _CallTarget) -> str | wic.ToolDict | wic.WorkflowDict:
    """What a step's `run:` holds: the reference of a thing read from a file, else its own text in place."""
    if target._run_ref is not None:
        return _reference(target._run_ref)
    if target._doc is not None:
        return target._doc.data
    return target.name


def _ports(target: _CallTarget) -> dict[str, abt.PortDecl]:
    return {port.name: port for port in target.to_kernel().inputs}


def _target_type(target: _CallTarget) -> ktypes.Type:
    """The record of outputs a step that runs `target` gives."""
    kobj = target.to_kernel()
    if isinstance(kobj, abt.Workflow):
        return ktypes.RecordT(statics.check_workflow(kobj).output_types)
    return ktypes.RecordT({o.name: o.typ for o in kobj.outputs})


def _declared_in(raw: object) -> tuple[tuple[str, _TypeSpec], ...]:
    """The workflow inputs a bound value reads, each with its own declaration."""
    match raw:
        case _PredExpr():
            return raw._declared
        case list() | tuple():
            return tuple(decl for item in raw for decl in _declared_in(item))
        case Mapping():
            return tuple(decl for item in raw.values() for decl in _declared_in(item))
        case _:
            return ()


def _arm_value(body: object, expected: ktypes.Type | None) -> tuple[Any, ktypes.Type]:
    """A plain value a `match` case or `choose` branch gives, with its type."""
    if isinstance(body, Step):
        raise TypeError(f"A branch names a `Tool` or `Workflow` to run, not the step {body.name!r}")
    if isinstance(body, _SymExpr):
        return _arg_to_wic_val(body, expected), (expected or body._typ)
    if expected is not None:
        return _arg_to_wic_val(body, expected), expected
    val_yaml = _arg_to_wic_val(body, None)
    match body:
        case bool():
            return val_yaml, ktypes.BOOL
        case int():
            return val_yaml, ktypes.INT
        case float():
            return val_yaml, ktypes.FLOAT
        case Mapping():
            fields: dict[str, ktypes.Type] = {}
            for rk, rv in body.items():
                _, ft = _arm_value(rv, None)
                fields[str(rk)] = ft
            return val_yaml, ktypes.RecordT(fields)
        case _:
            return val_yaml, ktypes.STRING


def _branches(
    arms: Sequence[object],
) -> tuple[list[Any], tuple[bool, ...], tuple[_CallTarget, ...], ktypes.Type, tuple[tuple[str, _TypeSpec], ...]]:
    """Each branch written (`{run: ...}`, a value, or null for `Null`), which run, targets, type, and declared inputs."""
    bodies: list[Any] = [None] * len(arms)
    runs: list[_CallTarget] = []
    declared: list[tuple[str, _TypeSpec]] = []
    arm_t: ktypes.Type | None = None
    for idx, arm in enumerate(arms):
        if arm is None:
            _fail(
                diagnostics.Code.E203,
                "`None` is not a valid branch value in `Step.match` / `Step.choose`",
                "Pass `types.Null` for an absent/no-op branch.",
            )
        if isinstance(arm, (Tool, Workflow)):
            bodies[idx] = {"run": _run_value(arm)}
            runs.append(arm)
            arm_t = arm_t or _target_type(arm)
    for idx, arm in enumerate(arms):
        if arm is not Null and not isinstance(arm, (Tool, Workflow)):
            bodies[idx], val_t = _arm_value(arm, arm_t)
            arm_t = arm_t or val_t
            declared.extend(_declared_in(arm))
    if arm_t is None:
        _fail(diagnostics.Code.E203, "Every branch is `Null`", "Run a tool or give a value in one branch.")
    if any(arm is Null for arm in arms) and not ktypes.is_opt(arm_t):
        arm_t = ktypes.opt_t(arm_t)
    running = tuple(isinstance(arm, (Tool, Workflow)) for arm in arms)
    return bodies, running, tuple(runs), arm_t, tuple(declared)


def _case_label(key: object, matched_t: ktypes.SumT) -> str:
    """The case a `Step.match` key names: it must be one of the labels the matched type exposes."""
    for label, exposed in case_keys(matched_t).items():
        if key is exposed:
            return label
    _fail(
        diagnostics.Code.E205,
        f"Match key {key!r} is not a case of {wic.format_type(matched_t)}",
        "Key the table by the matched type's own cases: `Mode.Fast`, `Some`/`Null`, `File`/`Dir`, `Shape.circle`.",
    )


def _labels_list(labels: Sequence[str]) -> list[str]:
    label_list = list(labels)
    if any(not isinstance(lbl, str) or not lbl for lbl in label_list):
        _fail(diagnostics.Code.E102, "`labels=` items must be non-empty strings", "Pass e.g. `labels=['gpu']`.")
    return label_list


def _secrets_list(secrets: Sequence[str]) -> list[str]:
    if isinstance(secrets, str):
        raise TypeError("`secrets=` must be a sequence of secret names, not a bare string")
    secret_list = list(secrets)
    if any(not isinstance(sec, str) or not syntax.IDENT_RE.match(sec) for sec in secret_list):
        _fail(
            diagnostics.Code.E102,
            "`secrets=` items must be valid environment variable identifiers ([A-Za-z_][A-Za-z0-9_]*)",
            "Pass e.g. `secrets=['API_TOKEN']`.",
        )
    return secret_list


type TolerateSpec = Sequence[int | str] | str | bool | None


def _meta_spec(
    spec: wic.StepDict,
    *,
    title: str | None,
    tolerate: TolerateSpec,
    after: Sequence["Step"],
    labels: Sequence[str] = (),
) -> wic.StepDict:
    """`spec` with the options a step is made with: its title, failure policy, labels, and order."""
    if title is not None:
        spec["title"] = title
    if tolerate is True:
        spec["on_failure"] = "tolerate"
    elif tolerate is not None and tolerate is not False:
        codes, diags = syntax.parse_tolerate_codes(tolerate, None)
        if diags or codes is None:
            _raise_diags(diags)
        spec["on_failure"] = syntax.format_tolerate_codes(codes)
    if after:
        for dep in after:
            if not isinstance(dep, Step):
                raise TypeError("`after=` items must be `Step` instances")
        spec["after"] = [s.name for s in after]
    if labels:
        spec["labels"] = _labels_list(labels)
    return spec


def _check_step_name(name: object) -> str:
    if not isinstance(name, str):
        raise TypeError(f"A step's name comes first, as a string, not {type(name).__name__}")
    if not syntax.IDENT_RE.match(name) or name in syntax.RESERVED_IDENTS:
        _fail(diagnostics.Code.E102, f"Invalid step name {name!r}", "Use a non-reserved identifier.")
    return name


class Step:
    """Immutable workflow step executing a `Tool`, sub-`Workflow`, `match`, `choose`, or relational op.

    Every combinator (`.bind()`, `.each()`, `.when()`) returns a new `Step` without
    mutating the receiver, so steps can be chained fluently and reused safely.
    """

    name: str
    _target: _CallTarget | None
    _runs: tuple[_CallTarget, ...]
    _run_cases: tuple[str | None, ...]
    _spec: wic.StepDict
    _loops: tuple[dict[str, Any], ...]
    _items: tuple[_SymExpr, ...]
    _custom_type: ktypes.Type | None
    _declared: tuple[tuple[str, _TypeSpec], ...]

    __slots__ = (
        "_custom_type",
        "_declared",
        "_items",
        "_loops",
        "_run_cases",
        "_runs",
        "_spec",
        "_target",
        "name",
    )

    @overload
    def __init__(
        self,
        target: _CallTarget,
        /,
        *,
        title: str | None = None,
        tolerate: TolerateSpec = None,
        after: Sequence[Self] = (),
        labels: Sequence[str] = (),
    ) -> None: ...

    @overload
    def __init__(
        self,
        name: str,
        target: _CallTarget,
        /,
        *,
        title: str | None = None,
        tolerate: TolerateSpec = None,
        after: Sequence[Self] = (),
        labels: Sequence[str] = (),
    ) -> None: ...

    def __init__(
        self,
        first: str | _CallTarget,
        target: _CallTarget | None = None,
        /,
        *,
        title: str | None = None,
        tolerate: TolerateSpec = None,
        after: Sequence[Self] = (),
        labels: Sequence[str] = (),
    ) -> None:
        """Create a step that invokes `target`.

        Pass `Step(target)` to default the step name to `target.name`, or
        `Step(name, target)` to give the step an explicit name.

        Args:
            first: Either the target (`Tool` or `Workflow`) or an explicit step name.
            target: A `Tool` or sub-`Workflow` when an explicit `name` is given first.
            title: Human-readable label shown in `Workflow.draw()` diagrams.
            tolerate: Failure-tolerance policy. Pass `True` to tolerate exit code `1`
                (turning exit `1` into `Null` and wrapping the step's output in `Opt`),
                or a sequence of positive exit codes (for example `[1, 2]`) to tolerate
                only those specific codes.
            after: Upstream steps that must finish before this step starts, even without a
                data edge between them.

        Raises:
            TypeError: If `name` is not a string, `target` is not a `Tool`/`Workflow`, or
                `after` contains invalid items.
            SophiosError: With `E102` if `name` is reserved/invalid or `tolerate` contains
                non-positive exit codes.
        """
        if target is None:
            if not isinstance(first, (Tool, Workflow)):
                raise TypeError(
                    f"A step runs a `Tool` or a `Workflow`, not {type(first).__name__} "
                    "(pass `Step(tool)` or `Step(name, tool)`)"
                )
            resolved_name = first.name
            resolved_target = first
        else:
            resolved_name = _check_step_name(first)
            if not isinstance(target, (Tool, Workflow)):
                raise TypeError(
                    f"A step runs a `Tool` or a `Workflow`, not {type(target).__name__} "
                    "(load a file with `Tool.load(...)` or `Workflow.load(...)`)"
                )
            resolved_target = target
        _check_step_name(resolved_name)
        spec = _meta_spec(
            {"run": _run_value(resolved_target)}, title=title, tolerate=tolerate, after=after, labels=labels
        )
        self._set(
            name=resolved_name,
            _target=resolved_target,
            _runs=(resolved_target,),
            _run_cases=(None,),
            _spec=spec,
            _loops=(),
            _items=(),
            _custom_type=None,
            _declared=(),
        )

    def _set(self, **fields: Any) -> Self:
        """Give a step being built its fields; once returned, a step does not change."""
        for field, value in fields.items():
            object.__setattr__(self, field, value)
        return self

    def __setattr__(self, attr: str, value: object) -> None:
        raise AttributeError("`Step` instances are immutable")

    @classmethod
    def _internal(
        cls,
        name: str,
        spec: wic.StepDict,
        *,
        custom_type: ktypes.Type,
        runs: tuple[_CallTarget, ...] = (),
        run_cases: tuple[str | None, ...] = (),
        declared: tuple[tuple[str, _TypeSpec], ...] = (),
    ) -> Self:
        """A step that runs no single target: a `match`, a `choose`, or a relational op.

        `run_cases` names, for each of `runs`, the `match` case it sits in (`None` in a `choose`).
        """
        return object.__new__(cls)._set(
            name=_check_step_name(name), _target=None, _runs=runs, _run_cases=run_cases, _spec=spec, _loops=(),
            _items=(), _custom_type=custom_type, _declared=declared,
        )

    def _evolve(
        self,
        *,
        spec: wic.StepDict | None = None,
        loops: tuple[dict[str, Any], ...] | None = None,
        items: tuple[_SymExpr, ...] = (),
        declared: tuple[tuple[str, _TypeSpec], ...] = (),
    ) -> Self:
        """A copy of this step with a new spec or more loops, items and read inputs."""
        fields = {slot: getattr(self, slot) for slot in Step.__slots__}
        fields.update(_spec=self._spec if spec is None else spec, _loops=self._loops if loops is None else loops,
                      _items=self._items + items, _declared=self._declared + declared)
        return object.__new__(type(self))._set(**fields)

    def _seen_in_case(self, raw: object, label: str | None) -> object:
        """What `raw` means in case `label`: what the case carries when `raw` is the matched name, else `raw`."""
        match = self._spec.get("match")
        if label is None or match is None:
            return raw
        val = _as_handle(raw)
        if (
            not isinstance(val, _SymExpr)
            or val._ref_name != str(match["on"].value)
            or not isinstance(val._typ, ktypes.SumT)
        ):
            return raw
        payload = val._typ.arms[label]
        if payload == ktypes.UNIT:
            return raw
        return _SymExpr(payload, val._ref_name)

    def _bind_in(self, port: str, raw: object) -> Self:
        """Bind `port` to `raw` on the step, checked in every branch that has the port as that branch reads it."""
        written: list[Any] = []
        for target, label in zip(self._runs, self._run_cases):
            if port in _ports(target):
                written.append(_arg_to_wic_val(self._seen_in_case(raw, label), _ports(target)[port].typ))
        spec = self._spec.copy()
        spec["in"] = {**self._spec.get("in", {}), port: written[0]}
        return self._evolve(spec=spec, declared=_declared_in(raw))

    def bind(self, inputs: Inputs | None = None, /, **values: object) -> Self:
        """Bind input ports of this step to handles, literals, item functions, or an exact-matching `Inputs`.

        Re-binding an already bound port replaces its previous value. When called after
        `.each(...)`, any keyword value may be a callable receiving the enclosing loop
        items positionally in the order they were introduced. Passing an `Inputs` table
        positionally binds every still-unbound input port of the step (including ports
        with defaults) by exact port-name match.

        Args:
            inputs: Optional `Inputs` table whose port names must exactly match all
                still-unbound input ports of this step (mutually exclusive with `**values`).
            **values: Mapping of target input port names to workflow input handles,
                upstream step outputs, typed Python constants, `Path` values (for `File`
                or `Dir` ports), or callables of the loop items.

        Returns:
            A new `Step` with the bindings applied.

        Raises:
            TypeError: If the positional argument is not an `Inputs` instance.
            SophiosError: With `E203` on unknown port names, `Inputs` mismatch, or type
                mismatches; `E202` if a port is already bound as an `.each()` item; or
                `E102` if both `inputs` and `**values` are passed or a callable has the
                wrong arity.
        """
        step = self
        items = {str(item._ref_name) for item in self._items}
        bindings: Mapping[str, object] = values
        if inputs is not None:
            if not isinstance(inputs, Inputs):
                raise TypeError(
                    f"Positional argument to `.bind(...)` must be an `Inputs` instance, not {type(inputs).__name__}"
                )
            if values:
                _fail(
                    diagnostics.Code.E102,
                    "Pass either an `Inputs` table or keyword arguments to `.bind(...)`, not both",
                    "Use `.bind(wf_in)` for an exact match or `.bind(port=...)` for explicit ports.",
                )
            all_ports = {p for target in self._runs for p in _ports(target)}
            unbound = all_ports - set(self._spec.get("in", {})) - items
            if set(inputs._handles) != unbound:
                _fail(
                    diagnostics.Code.E203,
                    f"`.bind(Inputs)` requires exact port match for step {self.name!r}: "
                    f"step expects {sorted(unbound)}, Inputs has {sorted(inputs._handles)}",
                    "Bind ports explicitly with `.bind(port=wf_in.port)` when port names differ.",
                )
            bindings = inputs._handles
        for port, raw in bindings.items():
            if not any(port in _ports(target) for target in self._runs):
                allowed = sorted({p for target in self._runs for p in _ports(target)})
                _fail(
                    diagnostics.Code.E203,
                    f"Unknown input port {port!r} for step {self.name!r}",
                    f"Allowed inputs: {', '.join(allowed) or '(none)'}.",
                )
            if port in items:
                _fail(diagnostics.Code.E202, f"Port {port!r} already gets an item from `.each`",
                      "Bind the port or give it an item, not both.")
            step = step._bind_in(port, in_scope(raw, self._items))
        return step

    def each(self, *, drop_nulls: bool = False, **lists: "_SymExpr | Step | Callable[..., _SymExpr | Step]") -> Self:
        """Scatter this step over one or more `List` handles.

        Lists passed in a single `.each(...)` call are zipped in lockstep; chaining a
        second `.each(...)` nests an inner loop inside the outer loop. An item name that
        matches an input port of the target binds that port directly; any other name
        introduces a loop binder available to subsequent `.bind()`, `.when()`, and nested
        `.each()` callables.

        Args:
            drop_nulls: If `True` (single list only), filter `Null` elements from a
                `List(Opt(T))` before running the step on each present `T`.
            **lists: Mapping from item binder names to `List` handles (or callables of
                outer loop items returning a `List` handle).

        Returns:
            A new `Step` whose output type is wrapped in `List(...)`.

        Raises:
            SophiosError: With `E102` on empty/invalid lists or multi-list `drop_nulls`,
                `E202` on duplicate or already-bound names, or `E203` on non-`List` inputs.
        """
        if not lists:
            _fail(diagnostics.Code.E102, "`.each()` needs at least one list", "Pass e.g. `.each(sample=wf_in.samples)`.")
        if drop_nulls and len(lists) != 1:
            _fail(diagnostics.Code.E102, "`drop_nulls=True` takes a single list", "Drop the absent items before.")
        level: dict[str, Any] = {}
        items: list[_SymExpr] = []
        declared: list[tuple[str, _TypeSpec]] = []
        taken = {str(item._ref_name) for item in self._items}
        for item_name, raw in lists.items():
            values = _as_handle(in_scope(raw, self._items))
            if not syntax.IDENT_RE.match(item_name) or item_name in syntax.RESERVED_PORT_NAMES:
                _fail(diagnostics.Code.E102, f"Invalid item name {item_name!r}", "Use a non-reserved identifier.")
            if item_name in taken:
                _fail(diagnostics.Code.E202, f"Duplicate item name {item_name!r}", "Name each item once.")
            if item_name in self._spec.get("in", {}):
                _fail(diagnostics.Code.E202, f"Port {item_name!r} is already bound",
                      "Bind the port or give it an item, not both.")
            if not isinstance(values, _SymExpr) or not isinstance(values._typ, ktypes.ListT):
                got = wic.format_type(values._typ) if isinstance(values, _SymExpr) else type(values).__name__
                _fail(diagnostics.Code.E203, f"`.each({item_name}=...)` requires a List, got {got}",
                      "Pass a List handle.")
            elem = values._typ.elem
            if drop_nulls:
                if (opt_inner := ktypes.opt_elem(elem)) is None:
                    _fail(diagnostics.Code.E203, f"`drop_nulls` requires List(Opt(T)), got {wic.format_type(values._typ)}",
                          "Use List(Opt(...)).")
                elem = opt_inner
            level[item_name] = _arg_to_wic_val(values)
            items.append(_SymExpr(elem, item_name))
            declared.extend(values._declared)
        if drop_nulls:
            level["drop_nulls"] = True
        return self._evolve(loops=(*self._loops, level), items=tuple(items), declared=tuple(declared))

    def when(self, condition: "_PredExpr | Step | Callable[..., _PredExpr | Step]") -> Self:
        """Guard this step so it runs only when `condition` evaluates to `True`.

        When `condition` is `False` at runtime, the step is skipped and produces `Null`
        (wrapping the step's output type in `Opt`). Calling `.when()` again replaces the
        previous guard.

        Args:
            condition: A symbolic `Bool` handle/comparison, or a callable of the enclosing
                `.each()` loop items returning a symbolic `Bool` predicate.

        Returns:
            A new `Step` with the guard applied.

        Raises:
            TypeError: If `condition` does not evaluate to a symbolic expression.
            SophiosError: With `E206` if `condition` is not `Bool`-typed, or `E102` on
                callable arity mismatch.
        """
        holds = _as_handle(in_scope(condition, self._items))
        if not isinstance(holds, _PredExpr):
            raise TypeError("`.when(...)` takes a Bool handle, a comparison, or a function of the loop items")
        spec = self._spec.copy()
        spec["when"] = holds._bool_src()
        return self._evolve(spec=spec, declared=holds._declared)

    def _binder(self) -> str:
        """The name a workflow reads this step's value by; a port is a field of it (`_out_<step>.<port>`)."""
        return sanitize_ident(f"_out_{self.name}")

    def _out_for(self, read_names: frozenset[str]) -> object | None:
        """This step's `out:` in a workflow that reads `read_names`: its value under its name, or nothing."""
        return syntax.tagged("!&", self._binder()) if self._binder() in read_names else None

    def _result_type(self) -> ktypes.Type:
        if self._custom_type is not None:
            base: ktypes.Type = self._custom_type
        else:
            assert self._target is not None
            base = _target_type(self._target)
        if "when" in self._spec or "on_failure" in self._spec:
            base = ktypes.opt_t(base)
        for _ in self._loops:
            base = ktypes.ListT(base)
        return base

    def _handle(self) -> _SymExpr:
        """Internal typed handle for this step's output value."""
        return _SymExpr(self._result_type(), self._binder())

    def __getitem__(self, key: object) -> Any:
        """Access an output port by name (`step['name']`) or index a List step (`step[0]`)."""
        return self._handle()[key]

    def __getattr__(self, port: str) -> Any:
        """Access a Record output port directly (`step.<port>`)."""
        if port.startswith("_") and not (len(port) > 1 and port[1:].isdigit()):
            raise AttributeError(port)
        return getattr(self._handle(), port)

    def _collect_targets(self, out: dict[str, abt.Task | abt.Workflow]) -> None:
        for target in self._runs:
            ref = _reference(target._run_ref) if target._run_ref is not None else target.name
            _register_target(out, ref, target.to_kernel())
            if isinstance(target, Workflow):
                # A sub-workflow written in place still names what it loaded, so those references come along.
                for ref, loaded_target in target._loaded.items():
                    _register_target(out, ref, loaded_target)

    def _to_step_dict(self) -> wic.StepDict:
        d = self._spec.copy()
        block: dict[str, Any] = {}
        for level in reversed(self._loops):
            block = level | ({"each": block} if block else {})
        if block:
            d["each"] = block
        return d

    @classmethod
    def pipe(
        cls,
        name: str,
        steps: Sequence[Self],
        *,
        title: str | None = None,
        tolerate: TolerateSpec = None,
        after: Sequence[Self] = (),
        labels: Sequence[str] = (),
        infer: bool = True,
        strict_inference: bool = False,
        converters: Sequence[_CallTarget] = (),
    ) -> Self:
        """Group an ordered sequence of `Step` instances into a scoped subworkflow step.

        Every item in `steps` must be a `Step` (never a bare `Tool`): tools never
        run directly in Sophios. Unbound inputs are promoted to the scope's inputs,
        unread outputs become its outputs, and intermediate step outputs stay private.
        """
        _check_step_name(name)
        step_list = list(steps)
        if not step_list:
            _fail(diagnostics.Code.E102, "`Step.pipe` requires at least one Step", "Pass one or more `Step` instances.")
        for item in step_list:
            if not isinstance(item, Step):
                raise TypeError(
                    f"`Step.pipe` takes `Step` instances, not {type(item).__name__} "
                    "(wrap a tool as `Step('name', tool)` — tools never run directly)"
                )
        sub_wf = Workflow(
            name,
            steps=step_list,
            title=title,
            infer=infer,
            strict_inference=strict_inference,
            converters=converters,
        )
        return cls(name, sub_wf, title=title, tolerate=tolerate, after=after, labels=labels)

    @classmethod
    def match(
        cls,
        name: str,
        value: "_SymExpr | Self",
        table: Mapping[object, "_CallTarget | object"],
        *,
        title: str | None = None,
        tolerate: TolerateSpec = None,
        after: Sequence[Self] = (),
        labels: Sequence[str] = (),
    ) -> Self:
        """Dispatch exhaustively on the runtime case of an `Enum`, `Opt`, union, or `Sum`.

        Every case of `value`'s type must appear in `table`, keyed by the type's own
        case objects (`Mode.Fast`, `types.Some`/`types.Null`, `types.File`/`types.Dir`,
        or `MySum.arm`) — never by raw strings. Branches may run a `Tool` or `Workflow`,
        return a plain value/handle, or be `types.Null` (no-op producing `Null`). Subsequent
        `.bind()`, `.each()`, and `.when()` calls apply across all running branches.

        Args:
            name: Unique step identifier within the enclosing `Workflow`.
            value: Symbolic handle of type `Enum`, `Opt`, union, or `Sum`.
            table: Exhaustive mapping from case objects to branch targets/values (or `types.Null`).
            title: Human-readable label shown in `Workflow.draw()`.
            tolerate: Failure-tolerance policy (`True` or sequence of positive exit codes).
            after: Ordering-only upstream step dependencies.

        Returns:
            An immutable `Step` representing the exhaustive case dispatch.

        Raises:
            TypeError: If `table` is empty or not a mapping, or a branch passes a `Step`.
            SophiosError: With `E203` if `value` is not a sum type, or `E205` if a key
                is not a valid case of `value`'s type (or cases are missing at check time).
        """
        val = _as_handle(value)
        if not isinstance(val, _SymExpr) or not isinstance(val._typ, ktypes.SumT):
            got = wic.format_type(val._typ) if isinstance(val, _SymExpr) else type(val).__name__
            _fail(diagnostics.Code.E203, f"`Step.match` requires an Enum, an Opt, a union or a Sum, got {got}",
                  "Match on a handle whose type has cases.")
        if not isinstance(table, Mapping) or not table:
            raise TypeError("`Step.match` takes a dict from cases to what runs, e.g. {Mode.Fast: quick}")
        labels_of = [_case_label(member, val._typ) for member in table]
        bodies, running, runs, arm_t, arm_decl = _branches(list(table.values()))
        run_cases = tuple(label for label, runs_here in zip(labels_of, running) if runs_here)
        spec = _meta_spec(
            {"match": {"on": _arg_to_wic_val(val), "cases": dict(zip(labels_of, bodies))}},
            title=title, tolerate=tolerate, after=after, labels=labels,
        )
        return cls._internal(
            name, spec, custom_type=arm_t, runs=runs, run_cases=run_cases, declared=(*val._declared, *arm_decl)
        )

    @classmethod
    def choose(
        cls,
        name: str,
        *branches: tuple["_PredExpr | Self", "_CallTarget | object"],
        default: "_CallTarget | object",
        title: str | None = None,
        tolerate: TolerateSpec = None,
        after: Sequence[Self] = (),
        labels: Sequence[str] = (),
    ) -> Self:
        """Select the first branch whose `Bool` predicate holds, or fall back to `default`.

        Args:
            name: Unique step identifier within the enclosing `Workflow`.
            *branches: Ordered `(condition, target_or_value)` pairs evaluated top to bottom.
            default: Fallback `Tool`, `Workflow`, value/handle, or `types.Null` when no branch holds.
            title: Human-readable label shown in `Workflow.draw()`.
            tolerate: Failure-tolerance policy (`True` or sequence of positive exit codes).
            after: Ordering-only upstream step dependencies.

        Returns:
            An immutable `Step` representing the multi-branch conditional.

        Raises:
            TypeError: If any branch is not a `(Bool_expr, target_or_value)` 2-tuple.
            SophiosError: With `E206` if a branch condition is not `Bool`, or `E203` if
                a branch passes `None`, every branch is `types.Null`, or branch output types disagree.
        """
        declared: list[tuple[str, _TypeSpec]] = []
        preds: list[_PredExpr] = []
        for branch in branches:
            if not isinstance(branch, tuple) or len(branch) != 2:
                raise TypeError("Each `Step.choose` branch must be a `(condition, tool)` pair")
            pred = _as_handle(branch[0])
            if not isinstance(pred, _PredExpr):
                raise TypeError("Each `Step.choose` branch must be a `(condition, tool)` pair")
            preds.append(pred)
            declared.extend(pred._declared)
        bodies, running, runs, arm_t, arm_decl = _branches([body for _, body in branches] + [default])
        declared.extend(arm_decl)
        choose_arms: list[Any] = []
        for pred, body, runs_here in zip(preds, bodies, running):
            if runs_here:
                choose_arms.append({"when": pred._bool_src(), "run": body["run"]})
            else:
                choose_arms.append({"when": pred._bool_src(), "then": body})
        choose_arms.append({"else": bodies[-1]})
        spec = _meta_spec({"choose": choose_arms}, title=title, tolerate=tolerate, after=after, labels=labels)
        no_case = tuple(None for _ in runs)
        return cls._internal(name, spec, custom_type=arm_t, runs=runs, run_cases=no_case, declared=tuple(declared))

    @classmethod
    def _value_step(
        cls,
        name: str,
        spec: wic.StepDict,
        custom_type: ktypes.Type,
        declared: tuple[tuple[str, _TypeSpec], ...],
        *,
        title: str | None,
        after: Sequence[Self],
    ) -> Self:
        full = _meta_spec(spec, title=title, tolerate=None, after=after)
        return cls._internal(name, full, custom_type=custom_type, declared=declared)

    @classmethod
    def box(
        cls,
        name: str,
        value: Any,
        *,
        title: str | None = None,
        after: Sequence[Self] = (),
    ) -> Self:
        """Wrap a statically typed handle or literal into dynamic `Any` (`BoxExpr`).

        Args:
            name: Unique step identifier within the enclosing `Workflow`.
            value: Symbolic handle or constant value to box.
            title: Optional display label for `Workflow.draw()`.
            after: Ordering-only upstream step dependencies.

        Returns:
            A `Step` producing `Any`.
        """
        val = _as_handle(value, lambda _: True)
        spec: wic.StepDict = {"box": _arg_to_wic_val(val, None)}
        return cls._value_step(name, spec, ktypes.ANY, _declared_in(val), title=title, after=after)

    @classmethod
    def unbox(
        cls,
        name: str,
        value: "_SymExpr | Self",
        as_type: TypeLike,
        *,
        title: str | None = None,
        after: Sequence[Self] = (),
    ) -> Self:
        """Narrow a dynamic `Any` handle to `as_type`, checked at runtime (`E504` on mismatch).

        Args:
            name: Unique step identifier within the enclosing `Workflow`.
            value: Symbolic handle of type `Any` (for example from an opaque task or `Step.box`).
            as_type: Target type specification to assert and recover statically.
            title: Optional display label for `Workflow.draw()`.
            after: Ordering-only upstream step dependencies.

        Returns:
            A `Step` producing a value of type `as_type`.

        Raises:
            SophiosError: With `E203` if `value` does not have type `Any`.
        """
        val = _as_handle(value)
        if not isinstance(val, _SymExpr) or not isinstance(val._typ, ktypes.AnyT):
            got = wic.format_type(val._typ) if isinstance(val, _SymExpr) else type(val).__name__
            _fail(diagnostics.Code.E203,
                  f"`unbox` requires an `Any` handle, got {got}", "Pass an `Any` port or `Step.box(...)`.")
        as_t = as_type_spec(as_type).typ
        spec: wic.StepDict = {"unbox": {"value": _arg_to_wic_val(val), "as": wic.format_type(as_t)}}
        return cls._value_step(name, spec, as_t, val._declared, title=title, after=after)

    @classmethod
    def flatten(
        cls,
        name: str,
        lists: "_SymExpr | Self",
        *,
        title: str | None = None,
        after: Sequence[Self] = (),
    ) -> Self:
        """Concatenate one level of nested lists (`List(List(T)) -> List(T)`).

        Args:
            name: Unique step identifier within the enclosing `Workflow`.
            lists: Symbolic handle of type `List(List(T))`.
            title: Optional display label for `Workflow.draw()`.
            after: Ordering-only upstream step dependencies.

        Returns:
            A `Step` producing `List(T)`.

        Raises:
            SophiosError: With `E203` if `lists` is not a `List(List(T))`.
        """
        val = _as_handle(lists)
        if not isinstance(val, _SymExpr) or not (
            isinstance(val._typ, ktypes.ListT) and isinstance(val._typ.elem, ktypes.ListT)
        ):
            got = wic.format_type(val._typ) if isinstance(val, _SymExpr) else type(val).__name__
            _fail(diagnostics.Code.E203, f"`flatten` requires List(List(T)), got {got}", "Pass a nested List handle.")
        spec: wic.StepDict = {"flatten": _arg_to_wic_val(val)}
        return cls._value_step(name, spec, val._typ.elem, val._declared, title=title, after=after)

    @classmethod
    def drop_nulls(
        cls,
        name: str,
        items: "_SymExpr | Self",
        *,
        title: str | None = None,
        after: Sequence[Self] = (),
    ) -> Self:
        """Drop `Null` entries from an optional list (`List(Opt(T)) -> List(T)`)."""
        val = _as_handle(items)
        match val:
            case _SymExpr(_typ=ktypes.ListT(elem)) if (inner := ktypes.opt_elem(elem)) is not None:
                spec: wic.StepDict = {"drop_nulls": _arg_to_wic_val(val)}
                return cls._value_step(name, spec, ktypes.ListT(inner), val._declared, title=title, after=after)
        got = wic.format_type(val._typ) if isinstance(val, _SymExpr) else type(val).__name__
        _fail(diagnostics.Code.E203, f"`drop_nulls` requires List(Opt(T)), got {got}", "Pass a List(Opt(...)) handle.")

    @classmethod
    def product(
        cls,
        name: str,
        *lists: "_SymExpr | Self",
        title: str | None = None,
        after: Sequence[Self] = (),
    ) -> Self:
        """Compute the Cartesian product of lists as `List(Record(_0=..., _1=...))`.

        Args:
            name: Unique step identifier within the enclosing `Workflow`.
            *lists: One or more symbolic `List` handles.
            title: Optional display label for `Workflow.draw()`.
            after: Ordering-only upstream step dependencies.

        Returns:
            A `Step` producing `List(Record(_0=T0, _1=T1, ...))`.

        Raises:
            SophiosError: With `E102` if no lists are given or `E203` if any operand is not a `List`.
        """
        if not lists:
            _fail(diagnostics.Code.E102, "`product` requires at least one List", "Pass one or more List handles.")
        handles = [_as_handle(item) for item in lists]
        elem_ts: list[ktypes.Type] = []
        for item in handles:
            if not isinstance(item, _SymExpr) or not isinstance(item._typ, ktypes.ListT):
                got = wic.format_type(item._typ) if isinstance(item, _SymExpr) else type(item).__name__
                _fail(
                    diagnostics.Code.E203,
                    f"`product` requires List operands, got {got}",
                    "Pass symbolic List handles.",
                )
            elem_ts.append(item._typ.elem)
        rec_t = ktypes.RecordT({f"_{i}": t for i, t in enumerate(elem_ts)})
        spec: wic.StepDict = {"product": [_arg_to_wic_val(it) for it in handles]}
        return cls._value_step(
            name, spec, ktypes.ListT(rec_t), _declared_in(handles), title=title, after=after
        )

    @classmethod
    def group_by(
        cls,
        name: str,
        rows: "_SymExpr | Self",
        *,
        key: Callable[[_SymExpr], _SymExpr],
        title: str | None = None,
        after: Sequence[Self] = (),
    ) -> Self:
        """Group rows of a `List(Record)` by an `Int` or `String` key field, preserving order.

        Args:
            name: Unique step identifier within the enclosing `Workflow`.
            rows: Symbolic handle of type `List(Record(...))`.
            key: Function of one row selecting its key field (for example `lambda r: r.patient`).
            title: Optional display label for `Workflow.draw()`.
            after: Ordering-only upstream step dependencies.

        Returns:
            A `Step` producing `List(Record(key=K, items=List(Row)))`.

        Raises:
            SophiosError: With `E203` if `rows` is not `List(Record)` or the selected field
                is not `Int` or `String`.
        """
        val = _as_handle(rows, _is_record_list)
        rec_t = _record_rows(val, "group_by")
        (field,) = _row_fields(key, (rec_t,), "group_by")
        kt = _key_field(rec_t, field, "group_by")
        out_t = ktypes.ListT(ktypes.RecordT({"key": kt, "items": ktypes.ListT(rec_t)}))
        spec: wic.StepDict = {"group_by": {"over": _arg_to_wic_val(val), "key": field}}
        return cls._value_step(name, spec, out_t, val._declared, title=title, after=after)

    @classmethod
    def join(
        cls,
        name: str,
        left: "_SymExpr | Self",
        right: "_SymExpr | Self",
        *,
        on: Callable[[_SymExpr, _SymExpr], tuple[_SymExpr, _SymExpr]],
        title: str | None = None,
        after: Sequence[Self] = (),
    ) -> Self:
        """Inner-join two `List(Record)` handles on matching `Int` or `String` key fields.

        Args:
            name: Unique step identifier within the enclosing `Workflow`.
            left: Left `List(Record)` handle.
            right: Right `List(Record)` handle.
            on: Function `(left_row, right_row) -> (left_row.field, right_row.field)`
                selecting the join key on each side.
            title: Optional display label for `Workflow.draw()`.
            after: Ordering-only upstream step dependencies.

        Returns:
            A `Step` producing `List(Record(key=K, left=LeftRow, right=RightRow))`.

        Raises:
            SophiosError: With `E203` if either input is not `List(Record)`, key fields are
                not `Int`/`String`, or left and right key types differ.
        """
        lval = _as_handle(left, _is_record_list)
        rval = _as_handle(right, _is_record_list)
        lrec = _record_rows(lval, "join")
        rrec = _record_rows(rval, "join")
        lk, rk = _row_fields(on, (lrec, rrec), "join")
        lkt = _key_field(lrec, lk, "join")
        if _key_field(rrec, rk, "join") != lkt:
            _fail(diagnostics.Code.E203, f"`join` keys ({lk!r}, {rk!r}) must have one type", "Join matching fields.")
        out_t = ktypes.ListT(ktypes.RecordT({"key": lkt, "left": lrec, "right": rrec}))
        on_spec: str | list[str] = lk if lk == rk else [lk, rk]
        spec: wic.StepDict = {"join": {"left": _arg_to_wic_val(lval), "right": _arg_to_wic_val(rval), "on": on_spec}}
        declared = lval._declared + rval._declared
        return cls._value_step(name, spec, out_t, declared, title=title, after=after)


def _record_rows(rows: _SymExpr, op: str) -> ktypes.RecordT:
    """The row type of a `List(Record)` handle given to `op`."""
    if not isinstance(rows, _SymExpr) or not (
        isinstance(rows._typ, ktypes.ListT) and isinstance(rows._typ.elem, ktypes.RecordT)
    ):
        got = wic.format_type(rows._typ) if isinstance(rows, _SymExpr) else type(rows).__name__
        _fail(diagnostics.Code.E203, f"`{op}` requires List(Record), got {got}", "Pass a List(Record) handle.")
    return rows._typ.elem


def _row_fields(select: object, row_types: Sequence[ktypes.RecordT], op: str) -> tuple[str, ...]:
    """The field of each row that `select`, a function of the rows, returns (a tuple when there are two rows)."""
    rows = tuple(_SymExpr(row_t, f"_row{idx}") for idx, row_t in enumerate(row_types))
    selected = in_scope(select, rows)
    picked = selected if isinstance(selected, tuple) else (selected,)
    fields: list[str] = []
    for handle, row, row_t in zip(picked, rows, row_types):
        if isinstance(handle, _SymExpr):
            row_name, _, field = handle._ref_name.partition(".")
            if row_name == row._ref_name and field in row_t.fields:
                fields.append(field)
    if len(picked) != len(rows) or len(fields) != len(rows):
        _fail(diagnostics.Code.E203, f"`{op}` takes a function that returns one field of each row",
              "Write e.g. `key=lambda r: r.id` or `on=lambda a, b: (a.id, b.sample)`.")
    return tuple(fields)


def _key_field(rec_t: ktypes.RecordT, key: str, op: str) -> ktypes.Type:
    """The type of the `Int` or `String` field `key` of `rec_t` that `op` keys on."""
    kt = rec_t.fields.get(key)
    if kt not in (ktypes.INT, ktypes.STRING):
        _fail(diagnostics.Code.E203, f"`{op}` key {key!r} must be an Int or String field of {wic.format_type(rec_t)}",
              "Key on an Int or String field.")
    return kt


def _required_unbound(step: Step) -> dict[str, ktypes.Type]:
    """The ports with no default and not optional that `step` leaves unbound in some branch."""
    bound = set(step._spec.get("in", {})) | {str(item._ref_name) for item in step._items}
    needed: dict[str, ktypes.Type] = {}
    for target in step._runs:
        for port in target.to_kernel().inputs:
            optional = ktypes.is_opt(port.typ)
            if port.name in bound or port.default is not None or optional:
                continue
            needed.setdefault(port.name, port.typ)
    return needed


def _name_clash(workflow: str, name: str, what: str) -> NoReturn:
    _fail(
        diagnostics.Code.E202,
        f"Workflow {workflow!r} has two inputs named {name!r} ({what})",
        "Say which with `inputs=`, or bind the port on one of the steps.",
    )


def _declared_inputs_only(
    workflow: str, steps: Sequence[Step], outputs: Outputs | None
) -> Inputs:
    """Gather explicitly referenced `Inputs` handles without eagerly promoting unbound step ports."""
    declared: dict[str, _TypeSpec] = {}
    sources: list[tuple[tuple[str, _TypeSpec], ...]] = [step._declared for step in steps]
    if outputs is not None:
        sources.append(_declared_in(list(outputs._items.values())))
    for name, spec in (decl for source in sources for decl in source):
        if declared.setdefault(name, spec) != spec:
            _name_clash(workflow, name, "two different declarations")
    documents: list[Any] = [step._to_step_dict() for step in steps]
    if outputs is not None:
        documents.extend(_arg_to_wic_val(value, None) for value in outputs._items.values())
    read = _read_names(documents)
    made = frozenset(step._binder() for step in steps)
    specs = {name: spec for name, spec in declared.items() if name in read and name not in made}
    return Inputs(**specs)


def _sync_derived_outputs_to_doc(
    wf: abt.Workflow,
    steps: Sequence[Step],
    step_map: dict[str, wic.StepDict],
    data: wic.WorkflowDict,
) -> None:
    """Populate `data['outputs']` and required `step['out']` binders for auto-derived outputs."""
    by_bind = {f"_step_{s.name}": s for s in steps}
    binding_exprs = {b.var: b.expr for b in wf.bindings}
    out_d: dict[str, Any] = {}
    used_binders: set[str] = {p.name for p in wf.inputs} | {s.name for s in steps}
    for s_dict in step_map.values():
        existing_out = s_dict.get("out")
        if isinstance(existing_out, TaggedScalar):
            used_binders.add(str(existing_out.value))
        elif isinstance(existing_out, dict):
            used_binders.update(str(v.value) for v in existing_out.values() if isinstance(v, TaggedScalar))

    def _claim(base: str) -> str:
        cand = base
        idx = 2
        while cand in used_binders:
            cand = f"{base}_{idx}"
            idx += 1
        used_binders.add(cand)
        return cand

    def _find_field_name(expr: abt.Expr) -> str | None:
        match expr:
            case abt.FieldExpr(_, fname):
                return fname
            case abt.InjExpr("Some", inner, _):
                return _find_field_name(inner)
            case abt.MapExpr(_, body, _):
                return _find_field_name(body)
            case abt.CaseExpr(_, arms):
                for arm in arms:
                    if arm.label == "Some":
                        return _find_field_name(arm.body)
        return None

    def _step_and_field(expr: abt.Expr) -> tuple[str, str | None] | None:
        match expr:
            case abt.Var(v) if v in by_bind:
                return v, None
            case abt.Var(v) if v in binding_exprs:
                return _step_and_field(binding_exprs[v])
            case abt.FieldExpr(abt.Var(v), fname) if v in by_bind:
                return v, fname
            case abt.MapExpr(_, body, over):
                inner = _step_and_field(over)
                if inner is not None and inner[1] is None:
                    sub = _find_field_name(body)
                    if sub is not None:
                        return inner[0], sub
            case abt.CaseExpr(scrut, arms):
                inner = _step_and_field(scrut)
                if inner is not None and inner[1] is None:
                    for arm in arms:
                        if arm.label == "Some":
                            sub = _find_field_name(arm.body)
                            if sub is not None:
                                return inner[0], sub
        return None

    for oname, oexpr in wf.outputs:
        found = _step_and_field(oexpr)
        if found is None:
            if isinstance(oexpr, abt.Var):
                out_d[oname] = syntax.tagged("!*", oexpr.name)
            continue
        sbind, fname = found
        step = by_bind[sbind]
        sdict = step_map[step.name]
        if fname is None:
            existing = sdict.get("out")
            if isinstance(existing, TaggedScalar):
                bname = str(existing.value)
            else:
                bname = _claim(step._binder())
                sdict["out"] = syntax.tagged("!&", bname)
            out_d[oname] = syntax.tagged("!*", bname)
        else:
            existing = sdict.get("out")
            if isinstance(existing, TaggedScalar):
                out_d[oname] = syntax.tagged("!*", f"{existing.value}.{fname}")
            else:
                out_map: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
                if fname in out_map and isinstance(out_map[fname], TaggedScalar):
                    bname = str(out_map[fname].value)
                else:
                    bname = _claim(f"{step._binder()}_{fname}")
                    out_map[fname] = syntax.tagged("!&", bname)
                    sdict["out"] = out_map
                out_d[oname] = syntax.tagged("!*", bname)
    if out_d:
        data["outputs"] = out_d


def _inference_policy_from_kwargs(
    *,
    infer: bool,
    strict_inference: bool,
    converters: Sequence[_CallTarget],
) -> surface_infer.InferencePolicy:
    conv_kernels: list[abt.Task | abt.Workflow] = []
    for conv in converters:
        if not isinstance(conv, (Tool, Workflow)):
            raise TypeError(f"`converters` items must be `Tool` or `Workflow` instances, got {type(conv).__name__}")
        conv_kernels.append(conv.to_kernel())
    return surface_infer.InferencePolicy(
        disabled=not infer,
        strict=strict_inference,
        converters=tuple(conv_kernels),
    )


class Workflow:
    """Immutable 0.2.0 workflow compiling 1-to-1 to a Kernel `Workflow` and `.wic`.

    A `Workflow` composes ordered `Step` instances with typed inputs and outputs,
    checks the complete graph at construction time, and exposes `.compile()`,
    `.check()`, `.draw()`, `.run()`, `.start()`, `.run_async()`, and `.write()`.
    """

    name: str
    _doc: wic.WorkflowWicDoc | None
    _compiled: abt.Workflow
    _run_ref: str | None
    _base_dir: Path | None
    _loaded: dict[str, abt.Task | abt.Workflow]
    _notes: tuple[diagnostics.Diagnostic, ...]
    _search_dirs: tuple[Path, ...]
    _namespace_dirs: Mapping[str, tuple[Path, ...]] | None

    __slots__ = (
        "_base_dir",
        "_compiled",
        "_doc",
        "_loaded",
        "_namespace_dirs",
        "_notes",
        "_run_ref",
        "_search_dirs",
        "name",
    )

    def __init__(
        self,
        name: str,
        *,
        title: str | None = None,
        inputs: Inputs | None = None,
        steps: Sequence[Step] = (),
        outputs: Outputs | None = None,
        infer: bool = True,
        strict_inference: bool = False,
        converters: Sequence[_CallTarget] = (),
    ) -> None:
        """Compose and statically check a 0.2.0 `Workflow`.

        When `inputs` is omitted, Sophios first infers edges between `steps` (when
        `infer=True`), then promotes any still-unbound required step port to a workflow
        input alongside explicitly referenced `Inputs` handles. When `outputs` is omitted,
        every unread step output becomes a workflow output.

        Args:
            name: Unique workflow identifier matching `[A-Za-z_][A-Za-z0-9_]*`.
            title: Human-readable title shown in `draw()` diagrams.
            inputs: Explicit workflow input table (`Inputs(...)`). Omit to derive
                from handles used by `steps` after edge inference.
            steps: Ordered sequence of `Step` instances forming the DAG.
            outputs: Explicit workflow outputs (`Outputs(...)`). Omit to expose all
                unread step outputs.
            infer: Enable Stage-2a edge inference for unbound required step ports.
            strict_inference: Promote ambiguous or fallback `E208` notes to hard errors.
            converters: Optional `Tool`/`Workflow` pool for depth-1 converter synthesis.

        Raises:
            TypeError: If `inputs`, `outputs`, `steps`, or `converters` has invalid types.
            SophiosError: With `E102`/`E201`–`E208` if validation or static checking fails.
        """
        if not syntax.IDENT_RE.match(name) or name in syntax.RESERVED_IDENTS:
            _fail(diagnostics.Code.E102, f"Invalid Workflow name {name!r}", "Use a non-reserved identifier.")
        if inputs is not None and not isinstance(inputs, Inputs):
            raise TypeError("`inputs` must be a `sophios.api.python.Inputs` instance, not a plain dict")
        if outputs is not None and not isinstance(outputs, Outputs):
            raise TypeError("`outputs` must be a `sophios.api.python.Outputs` instance, not a plain dict")

        targets: dict[str, abt.Task | abt.Workflow] = {}

        names: set[str] = set()
        for s in steps:
            if not isinstance(s, Step):
                raise TypeError(f"`steps` items must be `Step` instances, got {type(s).__name__}")
            if s.name in names:
                _fail(
                    diagnostics.Code.E202,
                    f"Duplicate step name {s.name!r} in workflow {name!r}",
                    "Give each step its own name: `Step('distinct_name', tool)`.",
                )
            names.add(s.name)
        policy = _inference_policy_from_kwargs(
            infer=infer, strict_inference=strict_inference, converters=converters
        )
        inputs_omitted = inputs is None
        outputs_omitted = outputs is None
        if inputs is None:
            inputs = _declared_inputs_only(name, steps, outputs)

        step_map: dict[str, wic.StepDict] = {}
        for s in steps:
            s._collect_targets(targets)
            step_map[s.name] = s._to_step_dict()

        data: wic.WorkflowDict = {"workflow": name}
        if title is not None:
            data["title"] = title
        if converters:
            data["converters"] = [_run_value(c) for c in converters]
        if inputs is not None and (in_d := inputs_wic_dict(inputs)):
            data["inputs"] = in_d
        if step_map:
            data["steps"] = step_map
        if outputs is not None and outputs._items:
            out_d: dict[str, Any] = {}
            for oname, oval in outputs._items.items():
                if isinstance(oval, _Capture):
                    raise TypeError(f"Workflow output {oname!r} takes a step output/input handle, not a Tool capture")
                out_d[oname] = _arg_to_wic_val(oval, None)
            data["outputs"] = out_d
        read_names = _read_names(data)
        for s in steps:
            if (step_out := s._out_for(read_names)) is not None:
                step_map[s.name]["out"] = step_out

        doc = wic.WorkflowWicDoc(data, "<python>")
        resolver = _RecordingResolver(syntax.DictResolver(targets))
        wf, ds = wic.elaborate_workflow(
            doc,
            resolver,
            policy=policy,
            promote_unbound=inputs_omitted,
            derive_outputs=outputs_omitted,
        )
        errors = [d for d in ds if d.severity is diagnostics.Severity.ERROR]
        if errors or wf is None:
            _raise_diags(errors or ds)
        if inputs_omitted and wf.inputs:
            data["inputs"] = {p.name: lift.format_port_decl(p) for p in wf.inputs}
        if outputs_omitted and wf.outputs:
            _sync_derived_outputs_to_doc(wf, steps, step_map, data)
        notes = tuple(d for d in ds if d.severity is diagnostics.Severity.NOTE)

        object.__setattr__(self, "name", name)
        object.__setattr__(self, "_doc", doc)
        object.__setattr__(self, "_compiled", wf)
        object.__setattr__(self, "_run_ref", None)
        object.__setattr__(self, "_base_dir", None)
        object.__setattr__(self, "_loaded", resolver.resolved)
        object.__setattr__(self, "_notes", notes)
        object.__setattr__(self, "_search_dirs", ())
        object.__setattr__(self, "_namespace_dirs", None)

    @property
    def notes(self) -> tuple[diagnostics.Diagnostic, ...]:
        """Informational diagnostics (such as `E208` inferred-edge notes) collected during elaboration."""
        return self._notes

    def __setattr__(self, attr: str, value: object) -> None:
        raise AttributeError("`Workflow` instances are immutable")

    @classmethod
    def _from_kernel(
        cls,
        name: str,
        wf: abt.Workflow,
        *,
        doc: wic.WorkflowWicDoc | None = None,
        run_ref: str | None = None,
        base_dir: Path | None = None,
        loaded: Mapping[str, abt.Task | abt.Workflow] | None = None,
        notes: tuple[diagnostics.Diagnostic, ...] = (),
        search_dirs: Sequence[Path] = (),
        namespace_dirs: Mapping[str, Sequence[Path]] | None = None,
    ) -> Self:
        inst = object.__new__(cls)
        object.__setattr__(inst, "name", name)
        object.__setattr__(inst, "_doc", doc)
        object.__setattr__(inst, "_compiled", wf)
        object.__setattr__(inst, "_run_ref", run_ref)
        object.__setattr__(inst, "_base_dir", base_dir)
        object.__setattr__(inst, "_loaded", dict(loaded or {}))
        object.__setattr__(inst, "_notes", notes)
        object.__setattr__(inst, "_search_dirs", tuple(Path(p) for p in search_dirs))
        norm_ns = {k: tuple(Path(p) for p in v) for k, v in namespace_dirs.items()} if namespace_dirs else None
        object.__setattr__(inst, "_namespace_dirs", norm_ns)
        return inst

    @classmethod
    def _load_wic_workflow(
        cls,
        raw_text: str,
        src_path: str,
        eff_dir: Path,
        run_ref: str | None,
        *,
        run_base_dir: Path | None = None,
        search_dirs: Sequence[Path],
        namespace_dirs: Mapping[str, Sequence[Path]] | None,
        tool_registry: Mapping[str, _CallTarget] | None,
        infer: bool,
        strict_inference: bool,
        converters: Sequence[_CallTarget],
    ) -> Self:
        doc, pdiags = wic.parse_wic(raw_text, src_path)
        if pdiags or doc is None:
            _raise_diags(pdiags)
        if not isinstance(doc, wic.WorkflowWicDoc):
            _fail(
                diagnostics.Code.E203,
                f"Document {src_path!r} declares `tool:`, not `workflow:`",
                "Use `Tool.load(...)` for tool documents.",
            )
        policy = _inference_policy_from_kwargs(
            infer=infer, strict_inference=strict_inference, converters=converters
        )
        disk_res = driver.CompositeResolver(
            base_dir=eff_dir,
            search_dirs=search_dirs,
            namespace_dirs=namespace_dirs,
            inference_policy=policy,
        )
        reg_map = {k: v.to_kernel() for k, v in (tool_registry or {}).items()}
        resolver = _RecordingResolver(_OverlayResolver(reg_map, disk_res) if reg_map else disk_res)
        wf, ediags = wic.elaborate_workflow(doc, resolver, policy=policy)
        errors = [d for d in ediags if d.severity is diagnostics.Severity.ERROR]
        if errors or wf is None:
            _raise_diags(errors or ediags)
        notes = tuple(d for d in ediags if d.severity is diagnostics.Severity.NOTE)
        return cls._from_kernel(
            wf.name,
            wf,
            doc=doc,
            run_ref=run_ref,
            base_dir=run_base_dir or eff_dir,
            loaded=resolver.resolved,
            notes=notes,
            search_dirs=search_dirs,
            namespace_dirs=namespace_dirs,
        )

    @classmethod
    def load(
        cls,
        ref: str | Path | None = None,
        *,
        text: str | None = None,
        base_dir: Path | None = None,
        search_dirs: Sequence[Path] = (),
        namespace_dirs: Mapping[str, Sequence[Path]] | None = None,
        tool_registry: Mapping[str, _CallTarget] | None = None,
        infer: bool = True,
        strict_inference: bool = False,
        converters: Sequence[_CallTarget] = (),
    ) -> Self:
        """Load a workflow from 0.2.0 `.wic`, `.cwl`, `.nf`, or raw `.wic` text.

        Args:
            ref: File path or relative stem of the workflow document.
            text: Raw 0.2.0 `workflow:` `.wic` YAML text (mutually exclusive with `ref`).
            base_dir: Base directory for resolving relative references (defaults to CWD).
            search_dirs: Extra directories searched in order for subworkflows and tools.
            namespace_dirs: Optional namespace-keyed search directories (from `sophios.toml`).
            tool_registry: In-memory `Tool`/`Workflow` objects resolved before disk lookup.
            infer: Enable Stage-2a edge inference for unbound required step ports.
            strict_inference: Promote ambiguous or fallback `E208` notes to hard errors.
            converters: Optional `Tool`/`Workflow` pool for depth-1 converter synthesis.

        Returns:
            An immutable `Workflow` ready to compile, draw, run, or nest as a `Step`.

        Raises:
            TypeError: If neither or both of `ref` and `text` are given.
            SophiosError: With `E104` if not found, `E101`–`E103` on parse errors, or
                `E203` if `ref` resolves to a `Tool` rather than a `Workflow`.
        """
        if text is not None:
            if ref is not None:
                raise TypeError("Pass either `ref` or `text=`, not both")
            return cls._load_wic_workflow(
                text,
                "<string>",
                base_dir or Path.cwd(),
                None,
                search_dirs=search_dirs,
                namespace_dirs=namespace_dirs,
                tool_registry=tool_registry,
                infer=infer,
                strict_inference=strict_inference,
                converters=converters,
            )
        if ref is None:
            raise TypeError("`Workflow.load` requires a path/reference or `text=`")
        search_dirs, namespace_dirs = _default_search_paths(ref, base_dir, search_dirs, namespace_dirs)
        found = _find_v02_wic_file(ref, base_dir=base_dir, search_dirs=search_dirs, namespace_dirs=namespace_dirs)
        if found is not None:
            wic_file, raw_wic = found
            eff_search = (
                (base_dir, *search_dirs)
                if base_dir is not None and base_dir.resolve() != wic_file.parent
                else search_dirs
            )
            return cls._load_wic_workflow(
                raw_wic,
                str(wic_file),
                wic_file.parent,
                str(ref),
                run_base_dir=base_dir or wic_file.parent,
                search_dirs=eff_search,
                namespace_dirs=namespace_dirs,
                tool_registry=tool_registry,
                infer=infer,
                strict_inference=strict_inference,
                converters=converters,
            )
        policy = _inference_policy_from_kwargs(
            infer=infer, strict_inference=strict_inference, converters=converters
        )
        loaded = driver.load(
            ref,
            base_dir=base_dir,
            search_dirs=search_dirs,
            namespace_dirs=namespace_dirs,
            inference_policy=policy,
        )
        obj = loaded.kernel
        eff_dir = base_dir or (Path(ref).resolve().parent if Path(ref).exists() else Path.cwd())
        if isinstance(obj, abt.Workflow):
            return cls._from_kernel(
                loaded.name,
                obj,
                run_ref=str(ref),
                base_dir=eff_dir,
                notes=loaded.notes,
                search_dirs=search_dirs,
                namespace_dirs=namespace_dirs,
            )
        if (
            isinstance(obj, abt.OpaqueTask)
            and obj.dialect == "cwl"
            and isinstance(obj.payload, Mapping)
            and bool(obj.payload.get("is_workflow"))
        ):
            call_args = tuple((p.name, abt.Var(p.name)) for p in obj.inputs)
            step_b = abt.Binding("_step_cwl_wf", abt.CallExpr(obj, call_args), abt.StepMeta(loaded.name))
            outs = tuple((o.name, abt.FieldExpr(abt.Var("_step_cwl_wf"), o.name)) for o in obj.outputs)
            wrapped = abt.Workflow(loaded.name, obj.inputs, (step_b,), outs)
            return cls._from_kernel(loaded.name, wrapped, run_ref=str(ref), base_dir=base_dir)
        _fail(
            diagnostics.Code.E203,
            f"Target {str(ref)!r} is a Tool, not a Workflow",
            "Use `Tool.load(...)` instead of `Workflow.load(...)`.",
        )

    def to_kernel(self) -> abt.Workflow:
        """Return the statically checked Kernel `abt.Workflow`.

        Returns:
            The underlying immutable Kernel workflow representation.
        """
        return self._compiled

    def write(
        self,
        path: Path | str | None = None,
        *,
        convert: bool = False,
        scaffold: bool = False,
        explicit: bool = False,
    ) -> str:
        """Serialize this `Workflow` to canonical 0.2.0 `.wic` YAML text, optionally writing `path`.

        Tools/subworkflows built in Python are written in place; those loaded from files
        are kept as `run:` references unless `convert=True` lifts them in place.

        Args:
            path: Optional file path to write the UTF-8 `.wic` text to.
            convert: Convert loaded tools/workflows and inline them into the output `.wic`.
                Required for workflows loaded from `.cwl` or `.nf`.
            scaffold: Emit editable `.wic` stubs where an opaque foreign tool cannot be
                converted losslessly.
            explicit: Materialize every inferred edge and synthesized converter step
                explicitly from the compiled workflow.

        Returns:
            Canonical UTF-8 `.wic` YAML text.

        Raises:
            SophiosError: With `E301` if a foreign target cannot be written without
                `convert=True` or `scaffold=True`.
        """
        if scaffold:
            rendered = wic.write_wic(_to_wic_doc(self._compiled, scaffold=True))
        elif explicit:
            rendered = wic.write_wic(_convert(self._compiled))
        elif self._doc is None:
            if not convert:
                _refuse_unconverted("Workflow", self.name, self._run_ref)
            rendered = wic.write_wic(_convert(self._compiled))
        elif convert:
            rendered = wic.write_wic(_with_steps_in_place(self._doc.data, self._loaded))
        else:
            for ref, target in self._loaded.items():
                if isinstance(target, abt.OpaqueTask) and (
                    not isinstance(target.payload, Mapping) or "path" not in target.payload
                ):
                    _fail(
                        diagnostics.Code.E301,
                        f"Tool {ref!r} has no `.wic` text and no file, so the text cannot name it",
                        "Save the tool to a file and load it from there, or write with `scaffold=True`.",
                    )
            rendered = wic.write_wic(self._doc)
        if path is not None:
            dest = Path(path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(rendered, encoding="utf-8")
        return rendered

    def compile(
        self,
        *,
        target: str = "cwl",
        out: Path | str | None = None,
        inline: bool = False,
    ) -> driver.CompileResult:
        """Compile this `Workflow` to standalone CWL v1.2 or Nextflow DSL2 artifacts.

        Args:
            target: Backend target name: `'cwl'` (default) or `'nextflow'`.
            out: Directory where generated target files are written. When `None`,
                files are returned in memory on `CompileResult.artifact` without disk I/O.
            inline: When `True` and `target == 'cwl'`, inline child tools and subworkflows
                into a single self-contained `.cwl` file.

        Returns:
            A `CompileResult` containing the compiled `Artifact`, any informational notes,
            and `root_path` if `out` was given.

        Raises:
            ValueError: If `target` is not `'cwl'` or `'nextflow'`.
            SophiosError: With `E301`–`E303` if the target refuses an unsupported or
                opaque construct.
        """
        if target not in ("cwl", "nextflow"):
            raise ValueError(f"unknown target {target!r}; the targets are cwl, nextflow")
        dest = Path(out) if out is not None else None
        res = driver.compile_workflow(self._compiled, target=target, out=dest, inline=inline)
        if not res.ok:
            _raise_diags(res.diagnostics)
        if self._notes:
            return driver.CompileResult(
                res.workflow, res.artifact, (*self._notes, *res.diagnostics), res.root_path
            )
        return res

    def draw(
        self,
        path: Path | str | None = None,
        *,
        dark: bool = False,
        label_edges: bool = False,
        label_steps: bool = False,
        depth: int = sys.maxsize,
        background: str | None = None,
        dpi: int = 220,
    ) -> graphviz.Digraph:
        """Render this `Workflow` as a Graphviz `Digraph`, optionally saving directly to `path`.

        Args:
            path: Optional destination file (`.png`, `.svg`, `.pdf`, `.gv`, or `.dot`).
                When set, renders and writes a copy at `dpi` without mutating the returned
                `Digraph`, so Jupyter inline display stays crisp.
            dark: Render white foreground lines/text for dark backgrounds.
            label_edges: Annotate edges with output port names.
            label_steps: Label nodes with qualified step identifiers instead of titles.
            depth: Maximum subworkflow nesting depth expanded as subgraphs.
            background: Explicit Graphviz background color (defaults to transparent).
            dpi: Resolution used when rendering `path` to a Graphviz output format.

        Returns:
            A `graphviz.Digraph` that displays inline in Jupyter notebooks and supports
            `.render(...)` and `.pipe(format='png')`.
        """
        opts = driver.GraphOptions(
            dark=dark,
            label_edges=label_edges,
            label_steps=label_steps,
            depth=depth,
            background=background,
        )
        graph = driver.draw_workflow(self._compiled, options=opts, name=self.name)
        if path is not None:
            dest = Path(path)
            fmt = dest.suffix.lower().lstrip(".")
            if not fmt:
                raise ValueError("draw path needs a file extension such as .png, .svg, .pdf, or .gv")
            dest.parent.mkdir(parents=True, exist_ok=True)
            if fmt in ("gv", "dot"):
                dest.write_text(graph.source, encoding="utf-8")
            else:
                saved = graph.copy()
                saved.graph_attr["dpi"] = str(dpi)
                dest.write_bytes(saved.pipe(format=fmt))
        return graph

    def _prepare_local_request(
        self,
        *,
        inputs: runners.InputValues | None,
        runner: runners.Runner | None,
        target: str | None,
        config: runners.RunConfig | None,
        basepath: Path | str,
        script_only: bool,
        env: Mapping[str, str] | None,
        check: bool = False,
    ) -> backends.RunRequest:
        raw_inputs, source_file = runners.unwrap_inputs(inputs)
        return local.prepare_request(
            self._compiled,
            inputs=raw_inputs,
            inputs_source=source_file,
            runner=runner,
            target=target,
            config=config,
            basepath=basepath,
            script_only=script_only,
            env=env,
            check=check,
            base_dir=self._base_dir,
            search_dirs=self._search_dirs,
            namespace_dirs=self._namespace_dirs,
        )

    def check(
        self,
        *,
        inputs: runners.InputValues | None = None,
        runner: runners.Runner | None = None,
        target: str | None = None,
        config: runners.RunConfig | None = None,
        basepath: Path | str = "autogenerated",
        env: Mapping[str, str] | None = None,
    ) -> tuple[diagnostics.Diagnostic, ...]:
        """Compile and run local machine pre-flight checks without writing files or executing.

        Args:
            inputs: Runtime workflow inputs built with `Inputs.of(...)` or `Inputs.load(path)`.
            runner: Explicit runner configuration (`Cwltool`, `Toil`, or `Nextflow`).
            target: Target name (`'cwl'` or `'nextflow'`), inferred from `runner` if given.
            config: Output directory, `RunPolicy`, and watch configuration (`runners.RunConfig`).
            basepath: Working directory where compiled files would be written.
            env: Extra environment variables passed to the runner process.

        Returns:
            Tuple of `Diagnostic` findings (empty when clean).
        """
        try:
            request = self._prepare_local_request(
                inputs=inputs, runner=runner, target=target, config=config,
                basepath=basepath, script_only=False, env=env, check=True,
            )
        except diagnostics.SophiosError as exc:
            return exc.diagnostics
        return request.diagnostics

    def start(
        self,
        *,
        inputs: runners.InputValues | None = None,
        runner: runners.Runner | None = None,
        target: str | None = None,
        config: runners.RunConfig | None = None,
        basepath: Path | str = "autogenerated",
        env: Mapping[str, str] | None = None,
    ) -> RunHandle:
        """Compile, pre-flight, pull images, and start this `Workflow` in a child process.

        Args:
            inputs: Runtime workflow inputs built with `Inputs.of(...)` or `Inputs.load(path)`.
            runner: Explicit runner (`Cwltool`, `Toil`, or `Nextflow`).
            target: Compilation target (`'cwl'` or `'nextflow'`).
            config: Output folder, `RunPolicy`, and watch settings (`runners.RunConfig`).
            basepath: Directory where compiled artifacts, logs, and default outdirs land.
            env: Additional environment variables for the runner subprocess.

        Returns:
            A live `RunHandle` supervising the running workflow.

        Raises:
            SophiosError: With `E3xx`/`E4xx` if compilation, pre-flight, or image pull fails.
        """
        request = self._prepare_local_request(
            inputs=inputs, runner=runner, target=target, config=config,
            basepath=basepath, script_only=False, env=env,
        )
        return local.start(request)

    def run(
        self,
        *,
        inputs: runners.InputValues | None = None,
        runner: runners.Runner | None = None,
        target: str | None = None,
        config: runners.RunConfig | None = None,
        basepath: Path | str = "autogenerated",
        script_only: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> RunResult:
        """Compile, pre-flight, and run this `Workflow` locally to completion.

        Args:
            inputs: Runtime workflow inputs built with `Inputs.of(...)` or `Inputs.load(path)`.
            runner: Explicit runner (`Cwltool`, `Toil`, or `Nextflow`).
            target: Compilation target (`'cwl'` or `'nextflow'`).
            config: Output folder, `RunPolicy`, and watch settings (`runners.RunConfig`).
            basepath: Directory where compiled artifacts, logs, and default outdirs land.
            script_only: If `True`, write `<basepath>/run.sh` instead of executing the runner.
            env: Additional environment variables for the runner subprocess.

        Returns:
            A `RunResult` containing parsed `outputs`, `outdir`, and run metadata.

        Raises:
            SophiosError: With `E3xx`/`E4xx` if compilation or pre-flight fails.
            WorkflowRunError: If the runner exits non-zero or a step fails (`E501`/`E502`).
        """
        request = self._prepare_local_request(
            inputs=inputs, runner=runner, target=target, config=config,
            basepath=basepath, script_only=script_only, env=env,
        )
        if script_only:
            return local.run_script_result(request)
        return local.start(request).collect()

    async def run_async(
        self,
        *,
        inputs: runners.InputValues | None = None,
        runner: runners.Runner | None = None,
        target: str | None = None,
        config: runners.RunConfig | None = None,
        basepath: Path | str = "autogenerated",
        env: Mapping[str, str] | None = None,
    ) -> RunResult:
        """Execute this `Workflow` asynchronously, cancelling the runner if the task is cancelled.

        Args:
            inputs: Runtime workflow inputs built with `Inputs.of(...)` or `Inputs.load(path)`.
            runner: Explicit runner (`Cwltool`, `Toil`, or `Nextflow`).
            target: Compilation target (`'cwl'` or `'nextflow'`).
            config: Output folder, `RunPolicy`, and watch settings (`runners.RunConfig`).
            basepath: Directory where compiled artifacts, logs, and default outdirs land.
            env: Additional environment variables for the runner subprocess.

        Returns:
            A `RunResult` containing parsed `outputs` and `outdir`.

        Raises:
            SophiosError: With `E3xx`/`E4xx` on compile/pre-flight errors.
            WorkflowRunError: If execution fails (`E501`/`E502`).
        """
        handle = self.start(
            inputs=inputs, runner=runner, target=target, config=config,
            basepath=basepath, env=env,
        )
        try:
            return await asyncio.to_thread(handle.collect)
        except asyncio.CancelledError:
            handle.cancel()
            raise


def _refuse_unconverted(kind: str, name: str, run_ref: str | None) -> NoReturn:
    origin = f"was loaded from {run_ref!r}" if run_ref is not None else "was not written in `.wic`"
    _fail(
        diagnostics.Code.E301,
        f"{kind} {name!r} {origin} and has no `.wic` text of its own",
        "Pass `convert=True` to `write` to convert it to `.wic`.",
    )


def _to_wic_doc(target: abt.Task | abt.Workflow, *, scaffold: bool = False) -> wic.WicDoc:
    """Convert a compiled tool or workflow to a `.wic` document, or raise the converter's own error."""
    converted, diags = wic.to_wic_doc(target, scaffold=scaffold)
    if diags or converted is None:
        _raise_diags(diags)
    return converted


def _convert(target: abt.Task | abt.Workflow) -> Any:
    """The `.wic` document of a loaded tool or workflow, with nothing in it left as a reference."""
    return _with_steps_in_place(_to_wic_doc(target).data, {})


def _with_steps_in_place(doc: Any, loaded: Mapping[str, abt.Task | abt.Workflow]) -> Any:
    """A copy of a workflow document whose steps hold in place every loaded target they name."""
    if not isinstance(doc.get("steps"), dict):
        return doc
    steps = {name: _in_place(step, loaded) for name, step in doc["steps"].items()}
    return {**doc, "steps": steps}


def _in_place(node: Any, loaded: Mapping[str, abt.Task | abt.Workflow]) -> Any:
    """A copy of a step or a branch in which each loaded target it runs is converted and written in place."""
    if not isinstance(node, dict):
        return node
    out = dict(node)
    run = node.get("run")
    if isinstance(run, str):
        if run not in loaded:
            _fail(diagnostics.Code.E301, f"{run!r} does not convert to `.wic`", "Rewrite it as a `.wic` tool.")
        out["run"] = _convert(loaded[run])
    elif isinstance(run, dict):
        out["run"] = _with_steps_in_place(run, loaded)
    if "else" in node:
        out["else"] = _in_place(node["else"], loaded)
    match = node.get("match")
    if isinstance(match, dict) and isinstance(match.get("cases"), dict):
        cases = {label: _in_place(arm, loaded) for label, arm in match["cases"].items()}
        out["match"] = {**match, "cases": cases}
    if isinstance(node.get("choose"), list):
        out["choose"] = [_in_place(arm, loaded) for arm in node["choose"]]
    return out


class _RecordingResolver:
    """A resolver that remembers what it resolved, so a workflow knows every reference its text names."""

    def __init__(self, inner: syntax.ToolResolver) -> None:
        self._inner = inner
        self.resolved: dict[str, abt.Task | abt.Workflow] = {}

    def resolve(
        self, ref: str, span: diagnostics.SourceSpan
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        """Resolve through the wrapped resolver and keep the target under its reference."""
        target, diags = self._inner.resolve(ref, span)
        if target is not None:
            self.resolved[ref] = target
        return target, diags


class _OverlayResolver:
    """Resolve in-memory `tool_registry` entries first, falling back to `driver.CompositeResolver`."""

    def __init__(
        self,
        in_memory: Mapping[str, abt.Task | abt.Workflow],
        fallback: syntax.ToolResolver,
    ) -> None:
        self._in_memory = in_memory
        self._fallback = fallback

    def resolve(
        self, ref: str, span: diagnostics.SourceSpan
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        if (hit := self._in_memory.get(ref)) is not None:
            return hit, ()
        return self._fallback.resolve(ref, span)
