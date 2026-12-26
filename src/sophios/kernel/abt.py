"""Closed Abstract Binding Tree (ABT), values, tasks, and predicates (PFPL style).

Pure Python standard library: zero YAML, zero I/O, zero filenames or diagnostics.
"""
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
import math
from types import MappingProxyType
from typing import Any, Literal, Self, assert_never

from .types import (
    ANY,
    BOOL,
    FLOAT,
    INT,
    STRING,
    AnyT,
    BoolT,
    DirT,
    Encoding,
    FileT,
    FloatT,
    IntT,
    ListT,
    MapT,
    RecordT,
    StringT,
    SumT,
    Type,
    VALID_ENCODINGS,
    canonical_pairs,
    subformat,
    subformats,
)


# ---------------------------------------------------------------------------
# Canonical values
# ---------------------------------------------------------------------------


type Val = (
    BoolVal | IntVal | FloatVal | StringVal | FileVal | DirVal
    | ListVal | MapVal | RecordVal | InjVal | DynVal
)
type Pred = PLit | PVar | PField | PIndex | PIsTag | PNot | PAnd | POr | PCmp
type Word = LitWord | HoleWord | JoinWord | FlagWord | OptWord | RepeatWord
type Task = ExecTask | ScriptTask | OpaqueTask | CodeTask
type Expr = (
    Var | Lit | RecordExpr | FieldExpr | ListExpr | InjExpr | WidenExpr | BoxExpr | UnboxExpr
    | CallExpr | CaseExpr | GuardExpr | ChooseExpr | TolerateExpr | AfterExpr
    | MapExpr | ZipExpr | ProductExpr | FlattenExpr | GroupByExpr | JoinExpr | LoopExpr
)
type CallTarget = Task | Workflow


@dataclass(frozen=True, slots=True)
class BoolVal:
    """Boolean canonical value."""

    value: bool


@dataclass(frozen=True, slots=True)
class IntVal:
    """Exact mathematical integer value (Z); rejects Python bool instances."""

    value: int

    def __post_init__(self) -> None:
        if isinstance(self.value, bool):
            raise TypeError("IntVal cannot wrap a bool; use BoolVal")


@dataclass(frozen=True, slots=True)
class FloatVal:
    """Finite IEEE-754 binary64 floating-point value (rejects NaN and infinities)."""

    value: float

    def __post_init__(self) -> None:
        if isinstance(self.value, bool) or not math.isfinite(self.value):
            raise ValueError(f"FloatVal requires a finite float, got {self.value!r}")


@dataclass(frozen=True, slots=True)
class StringVal:
    """Unicode string value."""

    value: str


@dataclass(frozen=True, slots=True)
class FileVal:
    """Immutable file value carrying observable content metadata (basename, sha256, companions)."""

    loc: str
    basename: str
    sha256: str = ""
    fmt: str | None = None
    enc: Encoding | None = None
    companions: tuple[tuple[str, Self], ...] = ()

    def __post_init__(self) -> None:
        if self.enc is not None and self.enc not in VALID_ENCODINGS:
            raise ValueError(f"Unsupported FileVal.enc: {self.enc!r}")
        object.__setattr__(self, "companions", tuple(sorted(self.companions, key=lambda pair: pair[0])))

    @property
    def companion_map(self) -> Mapping[str, Self]:
        """Read-only mapping from companion suffix to companion FileVal."""
        return MappingProxyType(dict(self.companions))


@dataclass(frozen=True, slots=True)
class DirVal:
    """Immutable directory value carrying a sorted relative POSIX tree (`None` marks a directory)."""

    loc: str
    entries: tuple[tuple[str, str | None], ...] = ()
    fmt: str | None = None

    def __post_init__(self) -> None:
        if len(self.entries) != len({path for path, _ in self.entries}):
            raise ValueError("DirVal entry paths must be distinct")
        object.__setattr__(self, "entries", tuple(sorted(self.entries, key=lambda pair: pair[0])))


@dataclass(frozen=True, slots=True)
class ListVal:
    """Ordered homogeneous list value."""

    items: tuple[Val, ...]


@dataclass(frozen=True, slots=True)
class MapVal:
    """String-keyed immutable map value (canonicalized by sorted keys)."""

    items: tuple[tuple[str, Val], ...] = ()

    def __init__(self, entries: Mapping[str, Val] | tuple[tuple[str, Val], ...] = ()) -> None:
        object.__setattr__(self, "items", canonical_pairs(entries, "MapVal"))

    @property
    def entries(self) -> Mapping[str, Val]:
        """Read-only mapping view of map entries."""
        return MappingProxyType(dict(self.items))


@dataclass(frozen=True, slots=True)
class RecordVal:
    """Closed labeled product value (canonicalized by sorted field names)."""

    items: tuple[tuple[str, Val], ...] = ()

    def __init__(self, fields: Mapping[str, Val] | tuple[tuple[str, Val], ...] = ()) -> None:
        object.__setattr__(self, "items", canonical_pairs(fields, "RecordVal"))

    @property
    def fields(self) -> Mapping[str, Val]:
        """Read-only mapping view of record fields."""
        return MappingProxyType(dict(self.items))


@dataclass(frozen=True, slots=True)
class InjVal:
    """Canonical labeled sum value carrying exact tag and payload."""

    label: str
    payload: Val


@dataclass(frozen=True, slots=True)
class DynVal:
    """Dynamic boundary value for Any."""

    payload: Val


UNIT_VAL = RecordVal(())


def val_has_type(val: Val, typ: Type) -> bool:
    """Return True iff canonical value val inhabits type typ."""
    match (val, typ):
        case (
            (BoolVal(), BoolT())
            | (IntVal(), IntT())
            | (FloatVal(), FloatT())
            | (StringVal(), StringT())
            | (DynVal(), AnyT())
        ):
            return True
        case (FileVal(fmt=vf, enc=ve, companions=vc), FileT(tf, te, tc)):
            vf_set = frozenset({vf}) if vf is not None else frozenset()
            return subformats(vf_set, tf) and (te is None or ve == te) and tc <= {s for s, _ in vc}
        case (DirVal(fmt=vf), DirT(fmt=tf)):
            return subformat(vf, tf)
        case (ListVal(items), ListT(elem_t)):
            return all(val_has_type(item, elem_t) for item in items)
        case (MapVal(items), MapT(val_t)):
            return all(val_has_type(item, val_t) for _, item in items)
        case (RecordVal(v_items), RecordT(t_items)):
            return len(v_items) == len(t_items) and all(
                k1 == k2 and val_has_type(v, t) for (k1, v), (k2, t) in zip(v_items, t_items)
            )
        case (InjVal(label, payload), SumT() as sum_t):
            arm_t = sum_t.arms.get(label)
            return arm_t is not None and val_has_type(payload, arm_t)
        case _:
            return False


def infer_val_type(val: Val, of_type: Type | None = None) -> Type | None:
    """Infer exact literal type, or check val against full explicit type of_type when given."""
    if of_type is not None:
        return of_type if val_has_type(val, of_type) else None
    match val:
        case BoolVal():
            return BOOL
        case IntVal():
            return INT
        case FloatVal():
            return FLOAT
        case StringVal():
            return STRING
        case FileVal(fmt=fmt, enc=enc, companions=comps):
            return FileT(
                fmts=frozenset({fmt}) if fmt is not None else frozenset(),
                enc=enc,
                companions=frozenset(s for s, _ in comps),
            )
        case DirVal(fmt=fmt):
            return DirT(fmt=fmt)
        case ListVal(items):
            if not items:
                return None
            elem_ts = [infer_val_type(i) for i in items]
            first_t = elem_ts[0]
            return ListT(first_t) if first_t is not None and all(t == first_t for t in elem_ts[1:]) else None
        case MapVal(items):
            if not items:
                return None
            val_ts = [infer_val_type(v) for _, v in items]
            first_t = val_ts[0]
            return MapT(first_t) if first_t is not None and all(t == first_t for t in val_ts[1:]) else None
        case RecordVal(items):
            inferred = [(k, infer_val_type(v)) for k, v in items]
            if any(t is None for _, t in inferred):
                return None
            return RecordT(tuple((k, t) for k, t in inferred if t is not None))
        case InjVal():
            return None
        case DynVal():
            return ANY
        case _:
            assert_never(val)


def _file_or_dir_type(exact: Sequence[Type], plain: Type) -> Type:
    """The type Files (or Dirs) share: their exact type when it is one, else the plain File (or Dir)."""
    return exact[0] if all(typ == exact[0] for typ in exact[1:]) else plain


def _common_type(members: Sequence[Val]) -> Type:
    """One type that every one of `members` fits, or Any when they share none (and when there are none).

    Members are typed together, part by part: Files that differ in format, encoding or companions are plain
    Files (Dirs likewise), Lists and Maps pool their members, Records with the same fields go field by field,
    and Sums pool the payloads of each arm. An empty List adds no member, so it never widens the others.
    """
    if not members:
        return ANY
    first = members[0]
    if not all(type(member) is type(first) for member in members[1:]):
        return ANY
    match first:
        case BoolVal():
            return BOOL
        case IntVal():
            return INT
        case FloatVal():
            return FLOAT
        case StringVal():
            return STRING
        case FileVal():
            return _file_or_dir_type([typ for m in members if (typ := infer_val_type(m)) is not None], FileT())
        case DirVal():
            return _file_or_dir_type([typ for m in members if (typ := infer_val_type(m)) is not None], DirT())
        case ListVal():
            return ListT(_common_type([item for m in members if isinstance(m, ListVal) for item in m.items]))
        case MapVal():
            return MapT(_common_type([value for m in members if isinstance(m, MapVal) for _, value in m.items]))
        case RecordVal():
            records = [m for m in members if isinstance(m, RecordVal)]
            names = [name for name, _ in first.items]
            if any([name for name, _ in record.items] != names for record in records):
                return ANY
            return RecordT({name: _common_type([record.fields[name] for record in records]) for name in names})
        case InjVal():
            payloads: dict[str, list[Val]] = {}
            for member in members:
                if isinstance(member, InjVal):
                    payloads.setdefault(member.label, []).append(member.payload)
            return SumT({label: _common_type(arm_payloads) for label, arm_payloads in payloads.items()})
        case _:
            return ANY


def runtime_val_type(val: Val) -> Type:
    """Synthesize a total self-describing Type for any runtime Val (including empty collections and sums)."""
    return _common_type((val,))


# ---------------------------------------------------------------------------
# Pure terminating predicates
# ---------------------------------------------------------------------------

type CmpOp = Literal["==", "!=", "<", "<=", ">", ">="]


@dataclass(frozen=True, slots=True)
class PLit:
    """Literal value inside a predicate."""

    value: Val
    of: Type | None = None


@dataclass(frozen=True, slots=True)
class PVar:
    """Lexically bound variable reference inside a predicate."""

    name: str


@dataclass(frozen=True, slots=True)
class PField:
    """Record field projection inside a predicate."""

    target: Pred
    field: str


@dataclass(frozen=True, slots=True)
class PIndex:
    """List (Int) or Map (String) indexing inside a predicate."""

    target: Pred
    index: Pred


@dataclass(frozen=True, slots=True)
class PIsTag:
    """Exact Sum arm label test inside a predicate."""

    target: Pred
    label: str


@dataclass(frozen=True, slots=True)
class PNot:
    """Boolean negation."""

    operand: Pred


@dataclass(frozen=True, slots=True)
class PAnd:
    """Short-circuiting boolean conjunction."""

    left: Pred
    right: Pred


@dataclass(frozen=True, slots=True)
class POr:
    """Short-circuiting boolean disjunction."""

    left: Pred
    right: Pred


@dataclass(frozen=True, slots=True)
class PCmp:
    """Strict comparison operator."""

    op: CmpOp
    left: Pred
    right: Pred


# ---------------------------------------------------------------------------
# Tasks, command words, staging, capture, and hardware needs
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PortRef:
    """Reference to a task input port (or a field of a Record port)."""

    port: str
    field: str | None = None


type Template = tuple[str | PortRef, ...]


@dataclass(frozen=True, slots=True)
class Needs:
    """Task hardware and scheduler resource requirements (stored in Bytes and Seconds).

    `gpu_runtime` and `gpu_capability` are uninterpreted scheduler strings.
    """

    cores: int | None = None
    memory_bytes: int | None = None
    disk_bytes: int | None = None
    gpus: int | None = None
    time_seconds: int | None = None
    network: bool | None = None
    gpu_runtime: str | None = None
    gpu_capability: str | None = None

    def __post_init__(self) -> None:
        for name in ("gpu_runtime", "gpu_capability"):
            value = getattr(self, name)
            if value is None:
                continue
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Needs.{name} must be a non-blank string")


@dataclass(frozen=True, slots=True)
class LitWord:
    """Literal argv word."""

    text: str


@dataclass(frozen=True, slots=True)
class HoleWord:
    """Single argv hole referencing a task input port."""

    ref: PortRef


@dataclass(frozen=True, slots=True)
class JoinWord:
    """Concatenation of adjacent literal and hole parts into one argv word."""

    parts: tuple[LitWord | HoleWord, ...]


@dataclass(frozen=True, slots=True)
class FlagWord:
    """Conditional argv words emitted iff a Bool or Opt(Bool) source is true / Some(true)."""

    src: PortRef
    words: tuple[Word, ...]


@dataclass(frozen=True, slots=True)
class OptWord:
    """Eliminate an Opt(tau) source with a fresh lexical binder `binder : tau`."""

    src: PortRef
    binder: str
    words: tuple[Word, ...]


@dataclass(frozen=True, slots=True)
class RepeatWord:
    """Iterate over a List(tau) source with a fresh lexical binder `binder : tau`."""

    src: PortRef
    binder: str
    words: tuple[Word, ...]


@dataclass(frozen=True, slots=True)
class StageInput:
    """Stage an input file or directory into the task workdir."""

    port: str
    as_name: Template
    writable: bool = False


@dataclass(frozen=True, slots=True)
class StageText:
    """Materialize templated text into a file in the task workdir."""

    name: Template
    content: Template


@dataclass(frozen=True, slots=True)
class StageData:
    """Materialize a pure-data input port into a file in the task workdir."""

    port: str
    as_name: Template


type Stage = StageInput | StageText | StageData


@dataclass(frozen=True, slots=True)
class GlobCapture:
    """Capture files/directories matching a glob pattern (sorted in code-point order)."""

    pattern: Template


@dataclass(frozen=True, slots=True)
class PathCapture:
    """Capture a file/directory at an exact relative path."""

    path: Template


@dataclass(frozen=True, slots=True)
class StdoutCapture:
    """Capture task stdout as a File."""


@dataclass(frozen=True, slots=True)
class StderrCapture:
    """Capture task stderr as a File."""


@dataclass(frozen=True, slots=True)
class ReadCapture:
    """Capture UTF-8 value (<= 64 KiB) from a path, stdout, or stderr into any non-path type."""

    source: Template | StdoutCapture | StderrCapture


type Capture = GlobCapture | PathCapture | StdoutCapture | StderrCapture | ReadCapture


@dataclass(frozen=True, slots=True)
class Command:
    """Direct OS execve of a named program with optional container."""

    program: Word
    args: tuple[Word, ...] = ()
    container: str | None = None


@dataclass(frozen=True, slots=True)
class Entrypoint:
    """Container OCI ENTRYPOINT invocation (container required by construction)."""

    container: str
    args: tuple[Word, ...] = ()

    def __post_init__(self) -> None:
        if not self.container.strip():
            raise ValueError("Entrypoint requires a non-empty container reference")


type ExecCmd = Command | Entrypoint


@dataclass(frozen=True, slots=True)
class PortDecl:
    """Input port declaration with exact type and optional surface default."""

    name: str
    typ: Type
    default: Val | None = None


@dataclass(frozen=True, slots=True)
class OutputDecl:
    """Task output port declaration with exact type and optional capture spec."""

    name: str
    typ: Type
    capture: Capture | None = None


@dataclass(frozen=True, slots=True)
class ExecTask:
    """Pure OS execve task (named Command or container Entrypoint)."""

    name: str
    inputs: tuple[PortDecl, ...]
    outputs: tuple[OutputDecl, ...]
    cmd: ExecCmd
    stdin: PortRef | None = None
    stdout: Template | None = None
    stderr: Template | None = None
    env: tuple[tuple[str, Template], ...] = ()
    stage: tuple[Stage, ...] = ()
    needs: Needs = Needs()
    labels: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class ScriptTask:
    """Interpreter script task with raw script body (default bash -euo pipefail)."""

    name: str
    inputs: tuple[PortDecl, ...]
    outputs: tuple[OutputDecl, ...]
    body: str
    interp: tuple[str, ...] = ("bash", "-euo", "pipefail")
    container: str | None = None
    env: tuple[tuple[str, Template], ...] = ()
    stage: tuple[Stage, ...] = ()
    needs: Needs = Needs()
    labels: frozenset[str] = frozenset()
    args: tuple[Word, ...] = ()
    stdin: PortRef | None = None
    stdout: Template | None = None
    stderr: Template | None = None


def writable_output_dir_ports(task: "Task | Workflow") -> set[str]:
    """Return input port names staged writable (`StageInput.writable`) and captured as `DirT` outputs.

    These are the folders a tool writes into; a folder written in place on one keeps its name as written.
    """
    if not isinstance(task, (ExecTask, ScriptTask)):
        return set()
    writable = {st.port for st in task.stage if isinstance(st, StageInput) and st.writable}
    returned_dirs: set[str] = set()
    for out in task.outputs:
        if isinstance(out.typ, DirT):
            tmpl: Template = ()
            if isinstance(out.capture, GlobCapture):
                tmpl = out.capture.pattern
            elif isinstance(out.capture, PathCapture):
                tmpl = out.capture.path
            for part in tmpl:
                if isinstance(part, PortRef):
                    returned_dirs.add(part.port)
    return writable & returned_dirs


@dataclass(frozen=True, slots=True)
class OpaqueTask:
    """Foreign-dialect task kept verbatim with typed port boundary."""

    name: str
    dialect: str
    payload: object
    inputs: tuple[PortDecl, ...]
    outputs: tuple[OutputDecl, ...]
    container: str | None = None
    needs: Needs = Needs()
    labels: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class CodeTask:
    """Reserved Python @task / Flyte 2 task slot (rejected by Stage 3 E302 in 0.8.0)."""

    name: str
    runtime: str
    fn_ref: str
    inputs: tuple[PortDecl, ...]
    outputs: tuple[OutputDecl, ...]
    container: str | None = None
    needs: Needs = Needs()
    labels: frozenset[str] = frozenset()


# ---------------------------------------------------------------------------
# Pure erasable metadata, expressions, bindings, and workflows
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StepMeta:
    """100% pure erasable step metadata (zero effect on Statics or Dynamics)."""

    step_id: str
    labels: frozenset[str] = frozenset()
    origin: object | None = None
    title: str | None = None


@dataclass(frozen=True, slots=True)
class Var:
    """Lexically bound variable reference."""

    name: str


@dataclass(frozen=True, slots=True)
class Lit:
    """Literal value expression (`of` optionally supplies the full expected Type)."""

    value: Val
    of: Type | None = None


@dataclass(frozen=True, slots=True)
class RecordExpr:
    """Labeled record construction."""

    fields: tuple[tuple[str, Expr], ...]


@dataclass(frozen=True, slots=True)
class FieldExpr:
    """Record field projection."""

    target: Expr
    field: str


@dataclass(frozen=True, slots=True)
class ListExpr:
    """Explicitly typed list construction (handles empty lists)."""

    items: tuple[Expr, ...]
    of: Type


@dataclass(frozen=True, slots=True)
class InjExpr:
    """Labeled Sum introduction."""

    label: str
    payload: Expr
    as_type: SumT


@dataclass(frozen=True, slots=True)
class WidenExpr:
    """Erasable File/Dir metadata refinement coercion."""

    expr: Expr
    to_type: Type


@dataclass(frozen=True, slots=True)
class BoxExpr:
    """Dynamic introduction (tau -> Any)."""

    expr: Expr


@dataclass(frozen=True, slots=True)
class UnboxExpr:
    """Dynamic elimination (Any -> tau; checked in dynamics)."""

    expr: Expr
    to_type: Type


@dataclass(frozen=True, slots=True)
class CallExpr:
    """Task or subworkflow invocation with complete explicit argument bindings."""

    target: CallTarget
    args: tuple[tuple[str, Expr], ...]


@dataclass(frozen=True, slots=True)
class CaseArm:
    """Single exhaustive Sum elimination arm with explicit binder."""

    label: str
    binder: str
    body: Expr


@dataclass(frozen=True, slots=True)
class CaseExpr:
    """Exhaustive labeled Sum elimination."""

    scrutinee: Expr
    arms: tuple[CaseArm, ...]


@dataclass(frozen=True, slots=True)
class GuardExpr:
    """Predicate-guarded evaluation returning Opt(tau)."""

    pred: Pred
    body: Expr


@dataclass(frozen=True, slots=True)
class ChooseBranch:
    """Single predicate-to-expression branch in ChooseExpr."""

    pred: Pred
    body: Expr


@dataclass(frozen=True, slots=True)
class ChooseExpr:
    """Ordered predicate branch with mandatory default (all arms share exact type)."""

    branches: tuple[ChooseBranch, ...]
    default: Expr


TOLERATE_ANY_CODES: frozenset[int] = frozenset(range(1, 256))


def tolerate_code_runs(codes: frozenset[int]) -> tuple[tuple[int, int], ...]:
    """Group sorted exit codes into maximal inclusive `(lo, hi)` contiguous runs."""
    ordered = sorted(codes)
    if not ordered:
        return ()
    runs: list[tuple[int, int]] = []
    lo = ordered[0]
    hi = ordered[0]
    for code in ordered[1:]:
        if code == hi + 1:
            hi = code
        else:
            runs.append((lo, hi))
            lo = code
            hi = code
    runs.append((lo, hi))
    return tuple(runs)


@dataclass(frozen=True, slots=True)
class TolerateExpr:
    """Catch TaskFailed(exit in codes) -> Inj(Null, unit); explicit non-zero codes only."""

    codes: frozenset[int]
    body: Expr


@dataclass(frozen=True, slots=True)
class AfterExpr:
    """Lexically bound order-only dependency edge."""

    deps: tuple[str, ...]
    body: Expr


@dataclass(frozen=True, slots=True)
class MapExpr:
    """Order-preserving parallel map with explicit lexical binder."""

    binder: str
    body: Expr
    over: Expr


@dataclass(frozen=True, slots=True)
class ZipExpr:
    """Lockstep zip of equal-length lists into List(Record{_0, _1, ...})."""

    lists: tuple[Expr, ...]


@dataclass(frozen=True, slots=True)
class ProductExpr:
    """Lexicographic Cartesian product into List(Record{_0, _1, ...})."""

    lists: tuple[Expr, ...]


@dataclass(frozen=True, slots=True)
class FlattenExpr:
    """Flatten List(List(tau)) -> List(tau)."""

    expr: Expr


@dataclass(frozen=True, slots=True)
class GroupByExpr:
    """Order-preserving grouping of List(Record) by an Int or String key field."""

    expr: Expr
    key: str


@dataclass(frozen=True, slots=True)
class JoinExpr:
    """Inner join of two List(Record) values on matching Int or String key fields."""

    left: Expr
    right: Expr
    left_key: str
    right_key: str


@dataclass(frozen=True, slots=True)
class LoopExpr:
    """Reserved bounded local loop (rejected by Stage 3 E302 in 0.8.0)."""

    init: Expr
    max_iters: int
    binder: str
    until: Pred
    body: Expr


@dataclass(frozen=True, slots=True)
class Binding:
    """Single let-telescope binding: `let var = [meta] expr`."""

    var: str
    expr: Expr
    meta: StepMeta


@dataclass(frozen=True, slots=True)
class Workflow:
    """Closed lexically scoped workflow ABT."""

    name: str
    inputs: tuple[PortDecl, ...]
    bindings: tuple[Binding, ...]
    outputs: tuple[tuple[str, Expr], ...]
    title: str | None = None


# ---------------------------------------------------------------------------
# Pure ABT structural utilities: metadata erasure & alpha-equivalence
# ---------------------------------------------------------------------------


def erase_meta(wf: Workflow) -> Workflow:
    """Erase StepMeta labels and origin while preserving step_id, order, and semantics."""
    erased_bindings = tuple(
        Binding(b.var, _erase_expr(b.expr), StepMeta(b.meta.step_id))
        for b in wf.bindings
    )
    erased_outputs = tuple((name, _erase_expr(expr)) for name, expr in wf.outputs)
    return Workflow(wf.name, wf.inputs, erased_bindings, erased_outputs)


def map_children(node: Any, fn: Callable[[Any], Any]) -> Any:
    """`node` with `fn` applied to each child: each item of a tuple, each field of an expression, a predicate, a
    case arm or a branch. Anything else (a value, a type, a task, a workflow, metadata) is returned as it is."""
    if isinstance(node, tuple):
        return tuple(fn(item) for item in node)
    if isinstance(node, (Expr.__value__, Pred.__value__, CaseArm, ChooseBranch)):
        cls: Any = type(node)
        return cls(**{f.name: fn(getattr(node, f.name)) for f in fields(node)})
    return node


def _erase_expr(expr: Expr) -> Expr:
    match expr:
        case Var() | Lit():
            return expr
        case RecordExpr(items):
            return RecordExpr(tuple((k, _erase_expr(v)) for k, v in items))
        case FieldExpr(target, name):
            return FieldExpr(_erase_expr(target), name)
        case ListExpr(items, elem_t):
            return ListExpr(tuple(_erase_expr(it) for it in items), elem_t)
        case InjExpr(label, payload, sum_t):
            return InjExpr(label, _erase_expr(payload), sum_t)
        case WidenExpr(inner, to_t):
            return WidenExpr(_erase_expr(inner), to_t)
        case BoxExpr(inner):
            return BoxExpr(_erase_expr(inner))
        case UnboxExpr(inner, to_t):
            return UnboxExpr(_erase_expr(inner), to_t)
        case CallExpr(target, args):
            erased_target = erase_meta(target) if isinstance(target, Workflow) else target
            return CallExpr(erased_target, tuple((k, _erase_expr(v)) for k, v in args))
        case CaseExpr(scrut, arms):
            return CaseExpr(
                _erase_expr(scrut),
                tuple(CaseArm(arm.label, arm.binder, _erase_expr(arm.body)) for arm in arms),
            )
        case GuardExpr(pred, body):
            return GuardExpr(pred, _erase_expr(body))
        case ChooseExpr(branches, default):
            return ChooseExpr(
                tuple(ChooseBranch(br.pred, _erase_expr(br.body)) for br in branches),
                _erase_expr(default),
            )
        case TolerateExpr(codes, body):
            return TolerateExpr(codes, _erase_expr(body))
        case AfterExpr(deps, body):
            return AfterExpr(deps, _erase_expr(body))
        case MapExpr(binder, body, over):
            return MapExpr(binder, _erase_expr(body), _erase_expr(over))
        case ZipExpr(lists):
            return ZipExpr(tuple(_erase_expr(it) for it in lists))
        case ProductExpr(lists):
            return ProductExpr(tuple(_erase_expr(it) for it in lists))
        case FlattenExpr(inner):
            return FlattenExpr(_erase_expr(inner))
        case GroupByExpr(inner, key):
            return GroupByExpr(_erase_expr(inner), key)
        case JoinExpr(left, right, lk, rk):
            return JoinExpr(_erase_expr(left), _erase_expr(right), lk, rk)
        case LoopExpr(init, max_iters, binder, until, body):
            return LoopExpr(_erase_expr(init), max_iters, binder, until, _erase_expr(body))
        case _:
            assert_never(expr)


def alpha_equiv(wf1: Workflow, wf2: Workflow) -> bool:
    """Return True iff two workflows are identical up to alpha-renaming of bound Vars."""
    if wf1.inputs != wf2.inputs or len(wf1.bindings) != len(wf2.bindings) or len(wf1.outputs) != len(wf2.outputs):
        return False
    env1 = {inp.name: idx for idx, inp in enumerate(wf1.inputs)}
    env2 = dict(env1)
    depth = len(wf1.inputs)
    for b1, b2 in zip(wf1.bindings, wf2.bindings):
        if not _alpha_obj(b1.expr, b2.expr, env1, env2, depth):
            return False
        env1[b1.var] = depth
        env2[b2.var] = depth
        depth += 1
    return _alpha_named(wf1.outputs, wf2.outputs, env1, env2, depth)


def _var_alpha(n1: str, n2: str, env1: dict[str, int], env2: dict[str, int]) -> bool:
    i1 = env1.get(n1)
    i2 = env2.get(n2)
    return (i1 == i2) if (i1 is not None or i2 is not None) else (n1 == n2)


def _alpha_named(
    p1: tuple[tuple[str, Expr], ...],
    p2: tuple[tuple[str, Expr], ...],
    env1: dict[str, int],
    env2: dict[str, int],
    depth: int,
) -> bool:
    d1 = dict(p1)
    d2 = dict(p2)
    return set(d1) == set(d2) and all(_alpha_obj(d1[k], d2[k], env1, env2, depth) for k in d1)


def _alpha_obj(a: object, b: object, env1: dict[str, int], env2: dict[str, int], depth: int) -> bool:
    if type(a) is not type(b):
        return False
    match (a, b):
        case (Var(n1), Var(n2)) | (PVar(n1), PVar(n2)):
            return _var_alpha(n1, n2, env1, env2)
        case (Workflow(), Workflow()):
            return alpha_equiv(a, b)
        case (RecordExpr(f1), RecordExpr(f2)):
            return _alpha_named(f1, f2, env1, env2, depth)
        case (CallExpr(t1, a1), CallExpr(t2, a2)):
            return _alpha_obj(t1, t2, env1, env2, depth) and _alpha_named(a1, a2, env1, env2, depth)
        case (CaseExpr(s1, arms1), CaseExpr(s2, arms2)):
            m1 = {arm.label: arm for arm in arms1}
            m2 = {arm.label: arm for arm in arms2}
            return (
                _alpha_obj(s1, s2, env1, env2, depth)
                and set(m1) == set(m2)
                and all(
                    _alpha_obj(
                        m1[k].body,
                        m2[k].body,
                        env1 | {m1[k].binder: depth},
                        env2 | {m2[k].binder: depth},
                        depth + 1,
                    )
                    for k in m1
                )
            )
        case (AfterExpr(deps1, b1), AfterExpr(deps2, b2)):
            return (
                len(deps1) == len(deps2)
                and all(_var_alpha(x, y, env1, env2) for x, y in zip(deps1, deps2))
                and _alpha_obj(b1, b2, env1, env2, depth)
            )
        case (MapExpr(b1, body1, o1), MapExpr(b2, body2, o2)):
            return _alpha_obj(o1, o2, env1, env2, depth) and _alpha_obj(
                body1, body2, env1 | {b1: depth}, env2 | {b2: depth}, depth + 1
            )
        case (LoopExpr(i1, m1, b1, u1, body1), LoopExpr(i2, m2, b2, u2, body2)):
            loop_env1 = env1 | {b1: depth}
            loop_env2 = env2 | {b2: depth}
            return (
                m1 == m2
                and _alpha_obj(i1, i2, env1, env2, depth)
                and _alpha_obj(u1, u2, loop_env1, loop_env2, depth + 1)
                and _alpha_obj(body1, body2, loop_env1, loop_env2, depth + 1)
            )
        case (tuple(), tuple()):
            return len(a) == len(b) and all(_alpha_obj(x, y, env1, env2, depth) for x, y in zip(a, b))
        case _ if is_dataclass(a) and not isinstance(a, type) and isinstance(a, (Expr.__value__, Pred.__value__, ChooseBranch)):
            return all(_alpha_obj(getattr(a, f.name), getattr(b, f.name), env1, env2, depth) for f in fields(a))
        case _:
            return a == b


def free_vars_pred(pred: Pred) -> frozenset[str]:
    """Return all free term variable names referenced inside `pred`."""
    match pred:
        case PLit():
            return frozenset()
        case PVar(name):
            return frozenset({name})
        case PField(t, _) | PIsTag(t, _) | PNot(t):
            return free_vars_pred(t)
        case PIndex(a, b) | PAnd(a, b) | POr(a, b) | PCmp(_, a, b):
            return free_vars_pred(a) | free_vars_pred(b)
        case _:
            assert_never(pred)


def free_vars_expr(expr: Expr) -> frozenset[str]:
    """Return all lexically free variable names referenced inside `expr`."""
    match expr:
        case Var(name):
            return frozenset({name})
        case Lit():
            return frozenset()
        case RecordExpr(f_exprs) | CallExpr(_, f_exprs):
            return frozenset(v for _, fe in f_exprs for v in free_vars_expr(fe))
        case (
            FieldExpr(t, _)
            | WidenExpr(t, _)
            | BoxExpr(t)
            | UnboxExpr(t, _)
            | InjExpr(_, t, _)
            | TolerateExpr(_, t)
            | FlattenExpr(t)
            | GroupByExpr(t, _)
        ):
            return free_vars_expr(t)
        case ListExpr(items, _) | ZipExpr(items) | ProductExpr(items):
            return frozenset(v for it in items for v in free_vars_expr(it))
        case CaseExpr(scrut, arms):
            acc = set(free_vars_expr(scrut))
            for arm in arms:
                acc |= free_vars_expr(arm.body) - {arm.binder}
            return frozenset(acc)
        case GuardExpr(pred, body):
            return free_vars_pred(pred) | free_vars_expr(body)
        case ChooseExpr(branches, default):
            acc = set(free_vars_expr(default))
            for br in branches:
                acc |= free_vars_pred(br.pred) | free_vars_expr(br.body)
            return frozenset(acc)
        case AfterExpr(deps, body):
            return frozenset(deps) | free_vars_expr(body)
        case MapExpr(binder, body, over):
            return free_vars_expr(over) | (free_vars_expr(body) - {binder})
        case JoinExpr(l, r, _, _):
            return free_vars_expr(l) | free_vars_expr(r)
        case LoopExpr(init, _, binder, until, body):
            return free_vars_expr(init) | ((free_vars_pred(until) | free_vars_expr(body)) - {binder})
        case _:
            assert_never(expr)
