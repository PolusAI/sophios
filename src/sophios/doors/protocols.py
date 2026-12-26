"""Door protocols, target result types, disk hashing, and shared Stage-3 capability auditing."""
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, Protocol, assert_never
from urllib.parse import urlparse
from urllib.request import url2pathname

from sophios import diagnostics
from sophios.kernel import abt, dynamics, statics, types
from ._tolerate import audit_tolerate_workflow, lower_tolerate_workflows as _lower_tolerate_workflows

__all__ = [
    "Artifact",
    "Backdoor",
    "Importer",
    "IntDomain",
    "LoadedTarget",
    "Lowered",
    "Refused",
    "TargetReport",
    "audit_workflow_common",
    "child_exprs",
    "code_task_refusal",
    "encode_data_val",
    "file_uri_to_path",
    "lower_code_task",
    "lower_tolerate_workflows",
    "sanitize_ident",
    "scan_dir_entries",
    "sha256_file",
    "target_diag",
    "validate_read_capture",
]

type TypeAuditHook = Callable[[types.Type, object | None], tuple[diagnostics.Diagnostic, ...]]
type OpaqueAuditHook = Callable[[abt.OpaqueTask, bool, bool, object | None, list[diagnostics.Diagnostic]], None]
type AfterAuditHook = Callable[[tuple[str, ...], frozenset[str], object | None, list[diagnostics.Diagnostic]], None]


@dataclass(frozen=True, slots=True)
class IntDomain:
    """The integers a target holds exactly, and what to tell a user whose literal falls outside them."""

    target: str
    label: str
    max_int: int
    fix: str


def target_diag(
    target: str,
    code: diagnostics.Code,
    msg: str,
    fix: str,
    origin: object | None = None,
    *,
    upstream: str | None = None,
) -> diagnostics.Diagnostic:
    """Build an ERROR Diagnostic tagged with `target` and optional `SourceSpan` origin."""
    if isinstance(origin, diagnostics.SourceSpan):
        span: diagnostics.SourceSpan | None = origin
    else:
        cand = getattr(origin, "span", None)
        span = cand if isinstance(cand, diagnostics.SourceSpan) else None
    return diagnostics.Diagnostic(
        diagnostics.Severity.ERROR, code, msg, fix=fix, span=span, upstream=upstream, target=target
    )


def file_uri_to_path(raw: str) -> str:
    """Convert a `file://` URI into a local OS path (handling Windows drive letters and `%XX`); pass non-URIs through."""
    if raw.startswith("file://"):
        return url2pathname(urlparse(raw).path)
    return raw


def child_exprs(expr: abt.Expr) -> tuple[abt.Expr, ...]:
    """Return immediate child expressions of `expr` (shared by door static walkers)."""
    match expr:
        case abt.CallExpr(_, args):
            return tuple(ae for _, ae in args)
        case abt.RecordExpr(fields):
            return tuple(fe for _, fe in fields)
        case abt.ListExpr(items, _) | abt.ZipExpr(items) | abt.ProductExpr(items):
            return items
        case (
            abt.FieldExpr(t, _)
            | abt.WidenExpr(t, _)
            | abt.BoxExpr(t)
            | abt.UnboxExpr(t, _)
            | abt.InjExpr(_, t, _)
            | abt.GuardExpr(_, t)
            | abt.TolerateExpr(_, t)
            | abt.AfterExpr(_, t)
            | abt.FlattenExpr(t)
            | abt.GroupByExpr(t, _)
        ):
            return (t,)
        case abt.CaseExpr(s, arms):
            return (s, *(a.body for a in arms))
        case abt.ChooseExpr(brs, d):
            return (*(b.body for b in brs), d)
        case abt.MapExpr(_, b, o) | abt.JoinExpr(b, o, _, _) | abt.LoopExpr(b, _, _, _, o):
            return (b, o)
        case _:
            return ()


def sanitize_ident(raw: str) -> str:
    """Convert an arbitrary file stem into a valid 0.2.0 identifier (`[A-Za-z_][A-Za-z0-9_]*`)."""
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", raw)
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"_{cleaned}"
    if cleaned in {"true", "false", "null", "and", "or", "not"}:
        cleaned = f"{cleaned}_step"
    return cleaned


def sha256_file(path: Path) -> str:
    """Return hex SHA-256 of `path` if it is a regular file, else `""`."""
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""


def scan_dir_entries(root: Path) -> tuple[tuple[str, str | None], ...]:
    """Scan `root` recursively into relative POSIX `(relpath, sha256_or_None)` pairs sorted in code-point order."""
    if not root.is_dir():
        return ()
    entries: list[tuple[str, str | None]] = []
    for child in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        rel = child.relative_to(root).as_posix()
        if child.is_dir():
            entries.append((rel, None))
        elif child.is_file():
            entries.append((rel, sha256_file(child)))
    return tuple(entries)


def audit_val_ints(
    val: abt.Val, domain: IntDomain, origin: object | None, out: list[diagnostics.Diagnostic]
) -> None:
    """Append `E303` diagnostics for any `IntVal` inside `val` outside `domain`."""
    match val:
        case abt.IntVal(n):
            if not (-domain.max_int <= n <= domain.max_int):
                out.append(
                    target_diag(
                        domain.target,
                        diagnostics.Code.E303,
                        f"Integer literal {n} exceeds {domain.label} (±{domain.max_int})",
                        domain.fix,
                        origin,
                    )
                )
        case abt.ListVal(items):
            for it in items:
                audit_val_ints(it, domain, origin, out)
        case abt.MapVal(items) | abt.RecordVal(items):
            for _, v in items:
                audit_val_ints(v, domain, origin, out)
        case abt.InjVal(_, p) | abt.DynVal(p):
            audit_val_ints(p, domain, origin, out)
        case _:
            return


def audit_pred_ints(
    pred: abt.Pred, domain: IntDomain, origin: object | None, out: list[diagnostics.Diagnostic]
) -> None:
    """Append `E303` diagnostics for any out-of-range integer literals inside `pred`."""
    match pred:
        case abt.PLit(val):
            audit_val_ints(val, domain, origin, out)
        case abt.PVar():
            return
        case abt.PField(t, _) | abt.PIsTag(t, _) | abt.PNot(t):
            audit_pred_ints(t, domain, origin, out)
        case abt.PIndex(a, b) | abt.PAnd(a, b) | abt.POr(a, b) | abt.PCmp(_, a, b):
            audit_pred_ints(a, domain, origin, out)
            audit_pred_ints(b, domain, origin, out)
        case _:
            assert_never(pred)


def _is_zero_out_opaque(expr: abt.Expr) -> bool:
    while isinstance(expr, (abt.AfterExpr, abt.WidenExpr, abt.BoxExpr)):
        expr = expr.body if isinstance(expr, abt.AfterExpr) else expr.expr
    return isinstance(expr, abt.CallExpr) and isinstance(expr.target, abt.OpaqueTask) and not expr.target.outputs


def audit_workflow_common(
    wf: abt.Workflow,
    *,
    domain: IntDomain,
    check_type: TypeAuditHook,
    on_opaque: OpaqueAuditHook,
    out: list[diagnostics.Diagnostic],
    in_map: bool = False,
    in_gated: bool = False,
    check_expr_types: bool = False,
    on_after: AfterAuditHook | None = None,
    on_workflow_inputs: Callable[[abt.Workflow, list[diagnostics.Diagnostic]], None] | None = None,
    on_portable: (
        Callable[[abt.ExecTask | abt.ScriptTask, object | None, list[diagnostics.Diagnostic]], None] | None
    ) = None,
) -> None:
    """Shared Stage-3 capability, integer-bound, and type-injectivity walker across target back doors.

    `check_type` always sees workflow inputs and outputs, task ports and written annotations. A target where
    every intermediate value crosses a step boundary sets `check_expr_types` to check each sub-expression too.
    """
    target = domain.target
    if on_workflow_inputs is not None:
        on_workflow_inputs(wf, out)

    def audit_task(task: abt.Task, map_ctx: bool, gated_ctx: bool, origin: object | None) -> None:
        for inp in task.inputs:
            out.extend(check_type(inp.typ, origin))
            if inp.default is not None:
                audit_val_ints(inp.default, domain, origin, out)
        for o in task.outputs:
            out.extend(check_type(o.typ, origin))
        match task:
            case abt.ExecTask() | abt.ScriptTask():
                for o in task.outputs:
                    if o.capture is None:
                        out.append(
                            target_diag(
                                target,
                                diagnostics.Code.E303,
                                f"Task {task.name!r} output {o.name!r} has no capture specification",
                                "Declare a capture on every ExecTask/ScriptTask output.",
                                origin,
                            )
                        )
                if on_portable is not None:
                    on_portable(task, origin, out)
            case abt.CodeTask(name):
                reason = code_task_refusal(task)
                if reason is not None:
                    out.append(
                        target_diag(
                            target,
                            diagnostics.Code.E302,
                            f"CodeTask {name!r} cannot be lowered on {target} target: {reason}",
                            "Use `python` runtime with pure-data or flat File/Dir/Opt/List ports.",
                            origin,
                        )
                    )
                elif on_portable is not None:
                    on_portable(lower_code_task(task), origin, out)
            case abt.OpaqueTask(name, dialect):
                if dialect != target:
                    out.append(
                        target_diag(
                            target,
                            diagnostics.Code.E301,
                            f"Opaque task {name!r} has foreign dialect {dialect!r} (target is {target!r})",
                            f"Run with `--target {dialect}` or rewrite the task as a portable ExecTask/ScriptTask.",
                            origin,
                        )
                    )
                else:
                    on_opaque(task, map_ctx, gated_ctx, origin, out)
            case _:
                assert_never(task)

    def audit_expr(
        expr: abt.Expr,
        env: Mapping[str, types.Type],
        map_ctx: bool,
        gated_ctx: bool,
        zero_opaque: frozenset[str],
        origin: object | None,
    ) -> None:
        if check_expr_types:
            et, _ = statics.check_expr(env, expr, origin)
            if et is not None:
                out.extend(check_type(et, origin))
        match expr:
            case abt.Var():
                return
            case abt.Lit(val, of):
                audit_val_ints(val, domain, origin, out)
                if of is not None:
                    out.extend(check_type(of, origin))
            case abt.RecordExpr(fields):
                for _, fe in fields:
                    audit_expr(fe, env, map_ctx, gated_ctx, zero_opaque, origin)
            case abt.FieldExpr(t, _) | abt.BoxExpr(t) | abt.FlattenExpr(t) | abt.GroupByExpr(t, _):
                audit_expr(t, env, map_ctx, gated_ctx, zero_opaque, origin)
            case abt.WidenExpr(t, to_t) | abt.UnboxExpr(t, to_t):
                out.extend(check_type(to_t, origin))
                audit_expr(t, env, map_ctx, gated_ctx, zero_opaque, origin)
            case abt.ListExpr(items, elem_t):
                out.extend(check_type(elem_t, origin))
                for it in items:
                    audit_expr(it, env, map_ctx, gated_ctx, zero_opaque, origin)
            case abt.InjExpr(_, p, as_t):
                out.extend(check_type(as_t, origin))
                audit_expr(p, env, map_ctx, gated_ctx, zero_opaque, origin)
            case abt.CallExpr(callee, args):
                for _, ae in args:
                    audit_expr(ae, env, map_ctx, gated_ctx, zero_opaque, origin)
                if isinstance(callee, abt.Workflow):
                    audit_workflow_common(
                        callee,
                        domain=domain,
                        check_type=check_type,
                        on_opaque=on_opaque,
                        out=out,
                        in_map=map_ctx,
                        in_gated=gated_ctx,
                        check_expr_types=check_expr_types,
                        on_after=on_after,
                        on_workflow_inputs=on_workflow_inputs,
                    )
                else:
                    audit_task(callee, map_ctx, gated_ctx, origin)
            case abt.CaseExpr(scrut, arms):
                audit_expr(scrut, env, map_ctx, gated_ctx, zero_opaque, origin)
                st, _ = statics.check_expr(env, scrut, origin)
                arm_types = st.arms if isinstance(st, types.SumT) else {}
                for arm in arms:
                    sub_env = dict(env) | ({arm.binder: arm_types[arm.label]} if arm.label in arm_types else {})
                    audit_expr(arm.body, sub_env, map_ctx, True, zero_opaque, origin)
            case abt.GuardExpr(pred, body):
                audit_pred_ints(pred, domain, origin, out)
                audit_expr(body, env, map_ctx, True, zero_opaque, origin)
            case abt.ChooseExpr(branches, default):
                for br in branches:
                    audit_pred_ints(br.pred, domain, origin, out)
                    audit_expr(br.body, env, map_ctx, True, zero_opaque, origin)
                audit_expr(default, env, map_ctx, True, zero_opaque, origin)
            case abt.TolerateExpr(codes, body):
                match body:
                    case abt.CallExpr(abt.ExecTask() | abt.ScriptTask() | abt.CodeTask()):
                        audit_expr(body, env, map_ctx, gated_ctx, zero_opaque, origin)
                    case abt.CallExpr(abt.Workflow() as sub_wf, _):
                        audit_tolerate_workflow(sub_wf, codes, target, origin, out, target_diag)
                        audit_expr(body, env, map_ctx, True, zero_opaque, origin)
                    case _:
                        out.append(
                            target_diag(
                                target,
                                diagnostics.Code.E303,
                                f"{target} target supports Tolerate only on portable task or sub-workflow calls",
                                "Apply tolerate(...) to a portable task or sub-workflow call.",
                                origin,
                            )
                        )
                        audit_expr(body, env, map_ctx, gated_ctx, zero_opaque, origin)
            case abt.AfterExpr(deps, body):
                if on_after is not None:
                    on_after(deps, zero_opaque, origin, out)
                audit_expr(body, env, map_ctx, True, zero_opaque, origin)
            case abt.MapExpr(binder, body, over):
                audit_expr(over, env, map_ctx, gated_ctx, zero_opaque, origin)
                ot, _ = statics.check_expr(env, over, origin)
                sub_env = dict(env) | ({binder: ot.elem} if isinstance(ot, types.ListT) else {})
                audit_expr(body, sub_env, True, gated_ctx, zero_opaque, origin)
            case abt.ZipExpr(lists) | abt.ProductExpr(lists):
                for le in lists:
                    audit_expr(le, env, map_ctx, gated_ctx, zero_opaque, origin)
            case abt.JoinExpr(l, r, _, _):
                audit_expr(l, env, map_ctx, gated_ctx, zero_opaque, origin)
                audit_expr(r, env, map_ctx, gated_ctx, zero_opaque, origin)
            case abt.LoopExpr():
                out.append(
                    target_diag(
                        target,
                        diagnostics.Code.E302,
                        f"LoopExpr is not supported on {target} target in 0.8.0",
                        "Unroll bounded iterations or use Map.",
                        origin,
                    )
                )
            case _:
                assert_never(expr)

    cur_env: dict[str, types.Type] = {}
    zero_out_opaque: set[str] = set()
    for p in wf.inputs:
        cur_env[p.name] = p.typ
        out.extend(check_type(p.typ, None))
        if p.default is not None:
            audit_val_ints(p.default, domain, None, out)
    for b in wf.bindings:
        audit_expr(b.expr, cur_env, in_map, in_gated, frozenset(zero_out_opaque), b.meta.origin)
        bt, _ = statics.check_expr(cur_env, b.expr, b.meta.origin)
        if bt is not None:
            cur_env[b.var] = bt
        if _is_zero_out_opaque(b.expr):
            zero_out_opaque.add(b.var)
    for _, oe in wf.outputs:
        audit_expr(oe, cur_env, in_map, in_gated, frozenset(zero_out_opaque), None)
        output_type, _ = statics.check_expr(cur_env, oe, None)
        if output_type is not None and not check_expr_types:
            out.extend(check_type(output_type, None))


@dataclass(frozen=True, slots=True)
class LoadedTarget:
    """Imported tool or workflow handle wrapping a Kernel `Task` or `Workflow`.

    Attributes:
        name: Sanitized identifier derived from the target filename or fragment.
        ref: Original reference string passed to the loader.
        kernel: Elaborated Kernel `abt.Task` or `abt.Workflow`.
    """

    name: str
    ref: str
    kernel: abt.Task | abt.Workflow
    notes: tuple[diagnostics.Diagnostic, ...] = ()

    def to_kernel(self) -> abt.Task | abt.Workflow:
        """Return the underlying Kernel Task or Workflow."""
        return self.kernel


@dataclass(frozen=True, slots=True)
class Artifact:
    """Target output bundle mapping relative filenames to UTF-8 text contents.

    Attributes:
        target: Target backend name (`'cwl'` or `'nextflow'`).
        root_file: Relative path of the entrypoint file inside `files`.
        files: Mapping from relative POSIX paths to file text contents.
    """

    target: str
    root_file: str
    files: Mapping[str, str]

    def write(self, out: Path | str) -> Path:
        """Write all files in this artifact under `out`, returning the root path.

        Executable bits are preserved on Nextflow `bin/` helper scripts.

        Args:
            out: Destination directory (created if missing).

        Returns:
            Path to the written root artifact file inside `out`.
        """
        dest_root = Path(out)
        dest_root.mkdir(parents=True, exist_ok=True)
        for rel, text in self.files.items():
            dest = dest_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text, encoding="utf-8")
            if self.target == "nextflow" and rel.startswith("bin/"):
                dest.chmod(0o755)
        return dest_root / self.root_file


@dataclass(frozen=True, slots=True)
class Lowered:
    """Successful Stage-3 back-door lowering result.

    Attributes:
        artifact: Generated target `Artifact` bundle.
        notes: Non-fatal informational diagnostics reported alongside the artifact.
    """

    artifact: Artifact
    notes: tuple[diagnostics.Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class Refused:
    """Failed Stage-3 back-door capability or lowering check.

    Attributes:
        diagnostics: Error diagnostics (`E301`–`E303`) explaining why lowering refused.
    """

    diagnostics: tuple[diagnostics.Diagnostic, ...]


type TargetReport = Lowered | Refused


class Importer(Protocol):
    """Foreign-language front door importing a file into a Kernel `Task` or `Workflow`.

    Attributes:
        dialect: Dialect identifier (for example `'cwl'` or `'nextflow'`).
    """

    dialect: str

    def load(
        self, path: Path, ref: str, span: diagnostics.SourceSpan | None = None
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        """Import `path` into a Kernel `Task` or `Workflow`.

        Args:
            path: Resolved path to the foreign source file.
            ref: Original reference string (including optional `#FRAGMENT`).
            span: Optional caller source span for diagnostics.

        Returns:
            A `(target_or_none, diagnostics)` tuple.
        """


class Backdoor(Protocol):
    """Target back door checking type injectivity and lowering Kernel workflows.

    Attributes:
        target: Target backend name (for example `'cwl'` or `'nextflow'`).
    """

    target: str

    def check_type(self, typ: types.Type) -> tuple[diagnostics.Diagnostic, ...]:
        """Verify representation injectivity for `typ` on this target.

        Args:
            typ: Kernel type to validate.

        Returns:
            Tuple of `E303` diagnostics (empty when representable).
        """

    def compile(self, workflow: abt.Workflow) -> TargetReport:
        """Lower a statically checked Kernel `Workflow` into target files.

        Args:
            workflow: Statically checked Kernel `abt.Workflow`.

        Returns:
            Either `Lowered(artifact, notes)` or `Refused(diagnostics)`.
        """


def _decode_json_val(raw: Any, typ: types.Type) -> abt.Val:
    """Strictly decode a parsed JSON value into a Kernel `Val`, raising `ValueError` on mismatch."""
    match typ:
        case types.BoolT() if isinstance(raw, bool):
            return abt.BoolVal(raw)
        case types.IntT() if isinstance(raw, int) and not isinstance(raw, bool):
            return abt.IntVal(raw)
        case types.FloatT() if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = float(raw)
            if math.isfinite(val):
                return abt.FloatVal(val)
        case types.StringT() if isinstance(raw, str):
            return abt.StringVal(raw)
        case types.ListT(elem) if isinstance(raw, list):
            return abt.ListVal(tuple(_decode_json_val(it, elem) for it in raw))
        case types.MapT(val_t) if isinstance(raw, dict) and all(isinstance(k, str) for k in raw):
            return abt.MapVal(tuple((k, _decode_json_val(v, val_t)) for k, v in raw.items()))
        case types.RecordT(()) if raw is None or raw == {}:
            return abt.UNIT_VAL
        case types.RecordT(fields) if isinstance(raw, dict) and set(raw) == {fn for fn, _ in fields}:
            return abt.RecordVal(tuple((fn, _decode_json_val(raw[fn], ft)) for fn, ft in fields))
        case types.SumT() as st if types.is_opt(st):
            if raw is None:
                return abt.InjVal("Null", abt.UNIT_VAL)
            return abt.InjVal("Some", _decode_json_val(raw, st.arms["Some"]))
        case types.SumT() as st if types.is_enum(st) and isinstance(raw, str) and raw in st.arms:
            return abt.InjVal(raw, abt.UNIT_VAL)
        case types.SumT() as st if isinstance(raw, dict) and len(raw) == 1:
            lbl, payload = next(iter(raw.items()))
            if isinstance(lbl, str) and lbl in st.arms:
                return abt.InjVal(lbl, _decode_json_val(payload, st.arms[lbl]))
        case types.AnyT():
            return _decode_any_json(raw)
    raise ValueError(f"JSON value {raw!r} does not match {typ}")


def _decode_any_json(raw: Any) -> abt.Val:
    match raw:
        case None:
            return abt.DynVal(abt.UNIT_VAL)
        case bool():
            return abt.DynVal(abt.BoolVal(raw))
        case int():
            return abt.DynVal(abt.IntVal(raw))
        case float() if math.isfinite(raw):
            return abt.DynVal(abt.FloatVal(raw))
        case str():
            return abt.DynVal(abt.StringVal(raw))
        case list():
            return abt.DynVal(abt.ListVal(tuple(_decode_any_json(it) for it in raw)))
        case dict() if all(isinstance(k, str) for k in raw):
            return abt.DynVal(abt.MapVal(tuple((k, _decode_any_json(v)) for k, v in raw.items())))
    raise ValueError(f"Unsupported JSON value for Any: {raw!r}")


def validate_read_capture(
    raw: bytes,
    step_id: str,
    output_name: str,
    typ: types.Type = types.STRING,
) -> dynamics.EvalResult:
    """Validate `read(...)` capture (<= 64 KiB UTF-8, raw for `String`, strict JSON for other types)."""
    if len(raw) > dynamics.MAX_TEXT_OF_BYTES:
        return dynamics.Fail(dynamics.CaptureFailed(step_id, output_name, "TEXT_OVER_64KIB"))
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        return dynamics.Fail(dynamics.CaptureFailed(step_id, output_name, "INVALID_UTF8"))
    if typ == types.STRING:
        return dynamics.Ok(abt.StringVal(decoded))
    try:
        parsed = json.loads(decoded.strip())
    except ValueError:
        return dynamics.Fail(dynamics.CaptureFailed(step_id, output_name, "INVALID_JSON"))
    try:
        return dynamics.Ok(_decode_json_val(parsed, typ))
    except ValueError:
        return dynamics.Fail(dynamics.CaptureFailed(step_id, output_name, "TYPE_MISMATCH"))


def _encode_json_val(val: abt.Val, typ: types.Type) -> Any:
    """Encode a pure-data Kernel `Val` into a JSON-ready Python object (exact inverse of `_decode_json_val`)."""
    match (typ, val):
        case (types.BoolT(), abt.BoolVal(b)):
            return b
        case (types.IntT(), abt.IntVal(n)):
            return n
        case (types.FloatT(), abt.FloatVal(f)):
            return f
        case (types.StringT(), abt.StringVal(s)):
            return s
        case (types.ListT(elem), abt.ListVal(items)):
            return [_encode_json_val(it, elem) for it in items]
        case (types.MapT(val_t), abt.MapVal(items)):
            return {k: _encode_json_val(v, val_t) for k, v in items}
        case (types.RecordT(()), abt.RecordVal(())):
            return None
        case (types.RecordT(fields), abt.RecordVal(items)):
            fmap = dict(items)
            return {fn: _encode_json_val(fmap[fn], ft) for fn, ft in fields}
        case (types.SumT() as st, abt.InjVal(lbl, payload)) if types.is_opt(st):
            return None if lbl == "Null" else _encode_json_val(payload, st.arms["Some"])
        case (types.SumT() as st, abt.InjVal(lbl, _)) if types.is_enum(st):
            return lbl
        case (types.SumT() as st, abt.InjVal(lbl, payload)):
            return {lbl: _encode_json_val(payload, st.arms[lbl])}
        case (types.AnyT(), abt.DynVal(inner)):
            return _encode_json_val(inner, abt.runtime_val_type(inner))
        case _:
            raise ValueError(f"Cannot encode {val!r} as {typ}")


def tolerate_codes_tag(codes: frozenset[int]) -> str:
    """Compact filename-safe tag identifying a `TolerateExpr` exit-code set."""
    if codes == abt.TOLERATE_ANY_CODES:
        return "any"
    parts = [str(lo) if lo == hi else f"{lo}-{hi}" for lo, hi in abt.tolerate_code_runs(codes)]
    tag = "_".join(parts)
    if len(tag) <= 32:
        return tag
    return hashlib.sha256(tag.encode("utf-8")).hexdigest()[:12]


def lower_tolerate_workflows(wf: abt.Workflow) -> abt.Workflow:
    """Lower `TolerateExpr` on sub-`Workflow` calls into portable Option-monad sub-workflows."""
    return _lower_tolerate_workflows(wf, tolerate_codes_tag)


def encode_data_val(val: abt.Val, typ: types.Type) -> str:
    """Serialize a pure-data `Val` for `StageData` (raw UTF-8 for `String`, canonical JSON otherwise)."""
    match (typ, val):
        case (types.StringT(), abt.StringVal(s)):
            return s
        case _:
            return json.dumps(_encode_json_val(val, typ), allow_nan=False)


def _code_port_kind(typ: types.Type, *, is_output: bool = False) -> str | None:
    """Classify a `CodeTask` port for lowering: `'data'`, `'path'`, `'opt_path'`, `'list_path'`, or `'opt_list_path'`."""
    if not types.contains_path(typ):
        return "data"
    match typ:
        case types.FileT() | types.DirT():
            return "path"
        case types.SumT() as st if types.is_opt(st):
            match st.arms["Some"]:
                case types.FileT() | types.DirT():
                    return "opt_path"
                case types.ListT(types.FileT() | types.DirT()) if not is_output:
                    return "opt_list_path"
                case _:
                    return None
        case types.ListT(types.FileT() | types.DirT()):
            return "list_path"
        case _:
            return None


def code_task_refusal(task: abt.CodeTask) -> str | None:
    """Return a short reason if `task` cannot be lowered to a portable `ScriptTask`, else `None`."""
    if task.runtime != "python":
        return f"unsupported runtime {task.runtime!r}"
    for p in task.inputs:
        if _code_port_kind(p.typ, is_output=False) is None:
            return f"unsupported path-bearing input {p.name!r} ({p.typ})"
    for o in task.outputs:
        if _code_port_kind(o.typ, is_output=True) is None:
            return f"unsupported path-bearing output {o.name!r} ({o.typ})"
    return None


_PYTHON_SHIM_TEMPLATE = """import dataclasses, enum, importlib, json, os, shutil, sys, types, typing
from pathlib import Path

_FN_REF = __FN_REF__
_IN_SPEC = __IN_SPEC__
_OUT_SPEC = __OUT_SPEC__


def _from_data(val, ann):
    if ann is None or ann is typing.Any:
        return val
    if hasattr(typing, "TypeAliasType") and isinstance(ann, typing.TypeAliasType):
        return _from_data(val, ann.__value__)
    origin = typing.get_origin(ann)
    args = typing.get_args(ann)
    if origin is typing.Annotated and args:
        return _from_data(val, args[0])
    if origin in (typing.Union, types.UnionType):
        if val is None and type(None) in args:
            return None
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            return _from_data(val, non_none[0])
        return val
    if origin is list and args and isinstance(val, list):
        return [_from_data(x, args[0]) for x in val]
    if origin is dict and len(args) == 2 and isinstance(val, dict):
        return {k: _from_data(v, args[1]) for k, v in val.items()}
    if isinstance(ann, type):
        if issubclass(ann, enum.Enum) and isinstance(val, str):
            return ann[val]
        if hasattr(ann, "_typ") and isinstance(val, str) and hasattr(ann, val):
            return getattr(ann, val)
        if dataclasses.is_dataclass(ann) and isinstance(val, dict):
            hints = typing.get_type_hints(ann, include_extras=True)
            return ann(**{f.name: _from_data(val[f.name], hints.get(f.name)) for f in dataclasses.fields(ann)})
        if hasattr(ann, "_fields") and issubclass(ann, tuple) and isinstance(val, dict):
            hints = typing.get_type_hints(ann, include_extras=True)
            return ann(**{fn: _from_data(val[fn], hints.get(fn)) for fn in ann._fields})
    return val


def _to_data(val):
    if dataclasses.is_dataclass(val) and not isinstance(val, type):
        return {f.name: _to_data(getattr(val, f.name)) for f in dataclasses.fields(val)}
    if hasattr(val, "_fields") and isinstance(val, tuple):
        return {fn: _to_data(getattr(val, fn)) for fn in val._fields}
    if isinstance(val, enum.Enum):
        return val.name
    if hasattr(val, "_enum_label"):
        return val._enum_label
    if isinstance(val, dict):
        return {k: _to_data(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_to_data(v) for v in val]
    return val


def _place_path(val, out_dir):
    src = Path(val).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Task output path does not exist: {src}")
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / src.name
    if dst.exists() or dst.is_symlink():
        if dst.resolve() == src:
            return
        raise ValueError(f"Duplicate output basename in {out_dir}: {src.name}")
    if src.is_dir():
        shutil.copytree(src, dst, symlinks=True)
    else:
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy2(src, dst)


def _main():
    path_args = {}
    list_args = {}
    present_opt_lists = set()
    it = iter(sys.argv[1:])
    for flag in it:
        if flag == "--p":
            k = next(it)
            path_args[k] = Path(next(it))
        elif flag == "--l":
            k = next(it)
            list_args.setdefault(k, []).append(Path(next(it)))
        elif flag == "--op":
            present_opt_lists.add(next(it))

    mod_name, _, attr = _FN_REF.rpartition(".")
    obj = getattr(importlib.import_module(mod_name), attr)
    fn = getattr(obj, "_fn", obj)
    hints = typing.get_type_hints(fn, include_extras=True)

    kwargs = {}
    for name, kind, is_str in _IN_SPEC:
        if kind == "data":
            raw = Path("_sophios_in", name).read_text(encoding="utf-8")
            val = raw if is_str else json.loads(raw)
            kwargs[name] = _from_data(val, hints.get(name))
        elif kind == "path":
            kwargs[name] = path_args[name]
        elif kind == "opt_path":
            kwargs[name] = path_args.get(name)
        elif kind == "list_path":
            kwargs[name] = list_args.get(name, [])
        elif kind == "opt_list_path":
            kwargs[name] = list_args.get(name, []) if name in present_opt_lists else None

    ret = fn(**kwargs)
    if not _OUT_SPEC:
        return

    out_names = [name for name, _, _ in _OUT_SPEC]
    if dataclasses.is_dataclass(ret) and not isinstance(ret, type) and [f.name for f in dataclasses.fields(ret)] == out_names:
        out_vals = {name: getattr(ret, name) for name in out_names}
    elif hasattr(ret, "_fields") and isinstance(ret, tuple) and list(ret._fields) == out_names:
        out_vals = {name: getattr(ret, name) for name in out_names}
    elif len(_OUT_SPEC) == 1:
        out_vals = {out_names[0]: ret}
    else:
        raise TypeError(f"Expected dataclass/NamedTuple with fields {out_names}, got {type(ret).__name__}")

    out_root = Path("_sophios_out")
    out_root.mkdir(parents=True, exist_ok=True)
    for name, kind, is_str in _OUT_SPEC:
        val = out_vals[name]
        if kind == "data":
            text = val if is_str else json.dumps(_to_data(val), allow_nan=False)
            (out_root / name).write_text(text, encoding="utf-8")
        elif kind == "path":
            _place_path(val, out_root / name)
        elif kind == "opt_path":
            if val is not None:
                _place_path(val, out_root / name)
        elif kind == "list_path":
            for item in val:
                _place_path(item, out_root / name)


if __name__ == "__main__":
    _main()
"""


def lower_code_task(task: abt.CodeTask) -> abt.ScriptTask:
    """Lower a Python `CodeTask` into a portable `ScriptTask` using `StageData`, `ReadCapture`, and `GlobCapture`."""
    stages: list[abt.Stage] = []
    args: list[abt.Word] = []
    in_spec: list[tuple[str, str, bool]] = []
    for p in task.inputs:
        kind = _code_port_kind(p.typ, is_output=False)
        assert kind is not None
        in_spec.append((p.name, kind, p.typ == types.STRING))
        match kind:
            case "data":
                stages.append(abt.StageData(p.name, (f"_sophios_in/{p.name}",)))
            case "path":
                args.extend((abt.LitWord("--p"), abt.LitWord(p.name), abt.HoleWord(abt.PortRef(p.name))))
            case "opt_path":
                b = f"_v_{p.name}"
                args.append(
                    abt.OptWord(
                        abt.PortRef(p.name),
                        b,
                        (abt.LitWord("--p"), abt.LitWord(p.name), abt.HoleWord(abt.PortRef(b))),
                    )
                )
            case "list_path":
                b = f"_v_{p.name}"
                args.append(
                    abt.RepeatWord(
                        abt.PortRef(p.name),
                        b,
                        (abt.LitWord("--l"), abt.LitWord(p.name), abt.HoleWord(abt.PortRef(b))),
                    )
                )
            case "opt_list_path":
                ob = f"_o_{p.name}"
                vb = f"_v_{p.name}"
                args.append(
                    abt.OptWord(
                        abt.PortRef(p.name),
                        ob,
                        (
                            abt.LitWord("--op"),
                            abt.LitWord(p.name),
                            abt.RepeatWord(
                                abt.PortRef(ob),
                                vb,
                                (abt.LitWord("--l"), abt.LitWord(p.name), abt.HoleWord(abt.PortRef(vb))),
                            ),
                        ),
                    )
                )

    outputs: list[abt.OutputDecl] = []
    out_spec: list[tuple[str, str, bool]] = []
    for o in task.outputs:
        kind = _code_port_kind(o.typ, is_output=True)
        assert kind is not None
        out_spec.append((o.name, kind, o.typ == types.STRING))
        cap: abt.Capture = (
            abt.ReadCapture((f"_sophios_out/{o.name}",))
            if kind == "data"
            else abt.GlobCapture((f"_sophios_out/{o.name}/*",))
        )
        outputs.append(abt.OutputDecl(o.name, o.typ, cap))

    body = (
        _PYTHON_SHIM_TEMPLATE
        .replace("__FN_REF__", repr(task.fn_ref))
        .replace("__IN_SPEC__", repr(in_spec))
        .replace("__OUT_SPEC__", repr(out_spec))
    )
    return abt.ScriptTask(
        name=task.name,
        inputs=task.inputs,
        outputs=tuple(outputs),
        body=body,
        interp=("python3",),
        container=task.container,
        stage=tuple(stages),
        needs=task.needs,
        labels=task.labels,
        args=tuple(args),
    )
