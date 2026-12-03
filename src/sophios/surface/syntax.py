"""YAML 1.2 loader/emitter (`ruamel.yaml`), 0.2.0 micro-grammars, and ToolResolver protocol."""
from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import dataclass
import io
import math
import re
import tokenize
from typing import Any, Literal, Protocol, TypeAlias, cast
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq, TaggedScalar
from ruamel.yaml.constructor import DuplicateKeyError
from ruamel.yaml.error import YAMLError

from sophios import diagnostics
from sophios.kernel import abt, statics, types

RESERVED_IDENTS: frozenset[str] = frozenset(("true", "false", "null", "and", "or", "not"))
WIC_TAGS: frozenset[str] = frozenset(("!&", "!*", "!ii"))
_MATH_FNS: frozenset[str] = frozenset(("abs", "floor", "ceil", "round", "sqrt", "min", "max", "pow"))

IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FMT_RE = re.compile(r"^[a-z0-9_-]+(?:/[a-z0-9_-]+)*$")
_TYPE_TOK_RE = re.compile(
    r'\s*(?:(?P<STR>"(?:[^"\\]|\\.)*")|(?P<OP>[|(),:\[\]=])|(?P<ID>[A-Za-z0-9_][A-Za-z0-9_/-]*)|(?P<BAD>.))')
_QTY_RE = re.compile(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)\s*")
_TPL_RE = re.compile(r"\{\{|\}\}|\{([^}]*)\}|([{}])")

_BYTE_UNITS: dict[str, int] = {
    "B": 1, "KB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12,
    "KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "TiB": 2**40,
}
_TIME_UNITS: dict[str, int] = {"s": 1, "m": 60, "h": 3600, "d": 86400}

_YAML = YAML(typ="rt")
_YAML.allow_duplicate_keys = False
_YAML.default_flow_style = False


class ToolResolver(Protocol):
    """Cross-dialect `run:` resolver injected into surface and legacy doors."""

    def resolve(
        self, ref: str, span: diagnostics.SourceSpan
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        """Resolve a tool or subworkflow reference into a Kernel Task or Workflow."""


class DictResolver:
    """In-memory ToolResolver backed by a mapping of target names to Tasks/Workflows."""

    def __init__(self, targets: Mapping[str, abt.Task | abt.Workflow]) -> None:
        self._targets = targets

    def resolve(
        self, ref: str, span: diagnostics.SourceSpan
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        """Look up `ref` or return E104."""
        if (found := self._targets.get(ref)) is not None:
            return found, ()
        return None, (diag_err(diagnostics.Code.E104, f"Unknown tool/workflow {ref!r}", f"Register {ref!r}.", span),)


def diag_err(
    code: diagnostics.Code,
    message: str,
    fix: str,
    span: diagnostics.SourceSpan | None = None,
    upstream: str | None = None,
) -> diagnostics.Diagnostic:
    """Construct a structured ERROR Diagnostic."""
    return diagnostics.Diagnostic(diagnostics.Severity.ERROR, code, message, fix=fix, span=span, upstream=upstream)


def tagged(tag: str, value: str) -> Any:
    """Build a ruamel.yaml TaggedScalar (`!&`, `!*`, `!ii`) for YAML 1.2 emission."""
    return TaggedScalar(value=value, style=None, tag=tag)


def tag_of(val: Any) -> str | None:
    """Return custom YAML tag string on a ruamel.yaml node, or None."""
    raw = getattr(getattr(val, "tag", None), "value", None)
    return str(raw) if raw else None


def span_of(node: Any, path: str = "<string>", key: Any = None, is_key: bool = False) -> diagnostics.SourceSpan:
    """Extract a 1-based SourceSpan from a ruamel.yaml CommentedMap/CommentedSeq."""
    lc = getattr(node, "lc", None)
    if lc is not None:
        if key is not None and (pair := lc.key(key) if is_key else lc.value(key)) is not None:
            return diagnostics.SourceSpan(path, int(pair[0]) + 1, int(pair[1]) + 1)
        if getattr(lc, "line", None) is not None and getattr(lc, "col", None) is not None:
            return diagnostics.SourceSpan(path, int(lc.line) + 1, int(lc.col) + 1)
    return diagnostics.SourceSpan(path, 1, 1)


def dump_yaml(obj: Any) -> str:
    """Emit a Python mapping/sequence (with optional TaggedScalars) as canonical YAML 1.2."""
    buf = io.StringIO()
    _YAML.dump(obj, buf)
    return buf.getvalue()


def _check_yaml_tree(node: Any, path: str, diags: list[diagnostics.Diagnostic]) -> None:
    if isinstance(node, (CommentedMap, CommentedSeq)):
        if (t := tag_of(node)) is not None:
            diags.append(diag_err(diagnostics.Code.E102,
                         f"Tag {t!r} must be on a scalar", "Tag scalars only.", span_of(node, path)))
        if isinstance(node, CommentedMap):
            for k, v in node.items():
                if isinstance(k, TaggedScalar):
                    diags.append(diag_err(diagnostics.Code.E102,
                                 f"Tagged key {tag_of(k)!r} forbidden", "Tag values only.", span_of(node, path, k, True)))
                _check_yaml_tree(v, path, diags)
        else:
            for item in node:
                _check_yaml_tree(item, path, diags)
    elif isinstance(node, TaggedScalar) and (t := tag_of(node)) is not None and t not in WIC_TAGS:
        diags.append(diag_err(diagnostics.Code.E102,
                     f"Unsupported tag {t!r}", "Use only `!&`, `!*`, `!ii`.", diagnostics.SourceSpan(path, 1, 1)))


def parse_yaml(text: str, path: str = "<string>") -> tuple[Any, tuple[diagnostics.Diagnostic, ...]]:
    """Parse YAML 1.2 text via ruamel.yaml with spans, duplicate-key, and tag checks (Stage 1)."""
    try:
        root = _YAML.load(text)
    except YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        span = diagnostics.SourceSpan(path, mark.line + 1, mark.column +
                                      1) if mark else diagnostics.SourceSpan(path, 1, 1)
        if isinstance(exc, DuplicateKeyError):
            return None, (diag_err(diagnostics.Code.E102, "Duplicate YAML key", "Remove duplicate mapping key.", span, str(exc)),)
        return None, (diag_err(diagnostics.Code.E101, "Invalid YAML syntax", "Fix YAML syntax.", span, str(exc)),)
    if root is None and not text.strip():
        return None, (diag_err(diagnostics.Code.E102, "Empty YAML document", "Provide `workflow:` or `tool:`.", diagnostics.SourceSpan(path, 1, 1)),)
    diags: list[diagnostics.Diagnostic] = []
    _check_yaml_tree(root, path, diags)
    return (root, ()) if not diags else (None, tuple(diags))


def unwrap_ii(val: Any) -> Any:
    """Decode an optional `!ii` inline-literal tag into its underlying YAML 1.2 scalar."""
    return _YAML.load(str(val.value)) if isinstance(val, TaggedScalar) and tag_of(val) == "!ii" else val


@dataclass(frozen=True, slots=True)
class UnionT:
    """Surface union `tau_1 | ... | tau_k` kept prior to bidirectional literal checking."""

    members: tuple[SurfaceType, ...]


SurfaceType: TypeAlias = types.Type | UnionT

_SCALAR_TYPES: dict[str, types.Type] = {
    "Bool": types.BOOL, "Int": types.INT, "Float": types.FLOAT, "String": types.STRING, "Unit": types.UNIT,
}
_TYPE_LABELS: dict[type, str] = {
    types.BoolT: "Bool", types.IntT: "Int", types.FloatT: "Float", types.StringT: "String",
    types.FileT: "File", types.DirT: "Dir", types.ListT: "List", types.MapT: "Map",
}


def union_label(typ: SurfaceType) -> str:
    """Canonical 13-constructor label for a surface union arm."""
    if (lbl := _TYPE_LABELS.get(type(typ))) is not None:
        return lbl
    if isinstance(typ, types.RecordT):
        return "Unit" if not typ.items else "Record"
    if isinstance(typ, types.SumT):
        return "Opt" if types.is_opt(typ) else ("Enum" if types.is_enum(typ) else "Sum")
    return "Sum"


def lower_surface_type(
    st: SurfaceType, span: diagnostics.SourceSpan | None = None
) -> tuple[types.Type | None, tuple[diagnostics.Diagnostic, ...]]:
    """Lower SurfaceType into canonical Kernel Type (enforcing distinct union labels)."""
    if not isinstance(st, UnionT):
        return st, ()
    arms: dict[str, types.Type] = {}
    for member in st.members:
        lowered, diags = lower_surface_type(member, span)
        if diags or lowered is None:
            return None, diags
        lbl = union_label(member)
        if lbl in arms:
            return None, (diag_err(diagnostics.Code.E102, f"Union arms share label {lbl!r}", f"Use explicit Sum(...) for {lbl}.", span),)
        arms[lbl] = lowered
    return types.SumT(arms), ()


class _SyntaxFail(Exception):
    def __init__(self, msg: str, fix: str) -> None:
        super().__init__(msg)
        self.msg = msg
        self.fix = fix


def parse_type_expr(
    text: str, span: diagnostics.SourceSpan | None = None
) -> tuple[SurfaceType | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse a 0.2.0 `type_expr` string with a dedicated grammar (supports `bio/2bit`, `Enum(None, ...)`)."""
    toks: list[tuple[str, str]] = []
    for m in _TYPE_TOK_RE.finditer(text):
        if m.lastgroup == "BAD":
            return None, (diag_err(diagnostics.Code.E102, f"Unexpected character {m.group(0)!r}", "Check type syntax.", span),)
        if m.lastgroup is not None:
            toks.append((m.lastgroup, m.group(m.lastgroup)))
    pos = 0

    def peek(off: int = 0) -> tuple[str, str] | None:
        return toks[pos + off] if pos + off < len(toks) else None

    def eat(op: str) -> bool:
        nonlocal pos
        if peek() == ("OP", op):
            pos += 1
            return True
        return False

    def need(op: str) -> None:
        if not eat(op):
            raise _SyntaxFail(f"Expected {op!r}", f"Add missing {op!r}.")

    def ident(pattern: re.Pattern[str] = IDENT_RE, label: str = "identifier") -> str:
        nonlocal pos
        tok = peek()
        if tok is None or tok[0] != "ID" or not pattern.match(tok[1]):
            raise _SyntaxFail(f"Expected {label}, got {tok[1] if tok else 'EOF'!r}", f"Use a valid {label}.")
        pos += 1
        return tok[1]

    def quoted_str() -> str:
        nonlocal pos
        tok = peek()
        if tok is None or tok[0] != "STR":
            raise _SyntaxFail("Expected quoted string", 'Wrap string in "...".')
        pos += 1
        return bytes(tok[1][1:-1], "utf-8").decode("unicode_escape")

    def lower_req(st: SurfaceType) -> types.Type:
        kt, ds = lower_surface_type(st)
        if ds or kt is None:
            raise _SyntaxFail(ds[0].message, ds[0].fix or "Fix union type.")
        return kt

    def union() -> SurfaceType:
        items = [atom()]
        while eat("|"):
            items.append(atom())
        return items[0] if len(items) == 1 else UnionT(tuple(items))

    def parse_file() -> types.FileT:
        if not eat("(") or eat(")"):
            return types.FileT()
        fmt: str | None = None
        enc: types.Encoding | None = None
        comps: set[str] = set()
        while True:
            if peek(1) != ("OP", "="):
                if fmt is not None:
                    raise _SyntaxFail("Duplicate format path in File(...)", "Provide one format path.")
                fmt = ident(_FMT_RE, "format path")
            else:
                key = ident()
                need("=")
                if key == "enc":
                    raw = ident()
                    if raw not in types.VALID_ENCODINGS:
                        raise _SyntaxFail(f"Unsupported encoding {raw!r}", "Use gzip, bgzip, or zstd.")
                    enc = cast(types.Encoding, raw)
                elif key == "companions":
                    need("[")
                    if not eat("]"):
                        comps.add(quoted_str())
                        while eat(","):
                            comps.add(quoted_str())
                        need("]")
                else:
                    raise _SyntaxFail(f"Unknown File arg {key!r}", "Use enc=... or companions=[...].")
            if not eat(","):
                break
        need(")")
        return types.FileT(fmt=fmt, enc=enc, companions=frozenset(comps))

    def atom() -> SurfaceType:
        name = ident()
        if name in _SCALAR_TYPES:
            return _SCALAR_TYPES[name]
        match name:
            case "File":
                return parse_file()
            case "Dir":
                if not eat("(") or eat(")"):
                    return types.DirT()
                if peek() == ("ID", "of") and peek(1) == ("OP", "="):
                    ident()
                    need("=")
                    inner = lower_req(union())
                    need(")")
                    return types.DirT(of=inner)
                fmt = ident(_FMT_RE, "format path")
                need(")")
                return types.DirT(fmt=fmt)
            case "List" | "Map" | "Opt":
                need("(")
                inner = lower_req(union())
                need(")")
                return types.ListT(inner) if name == "List" else (types.MapT(inner) if name == "Map" else types.opt_t(inner))
            case "Enum":
                need("(")
                labels = [ident()]
                while eat(","):
                    labels.append(ident())
                need(")")
                if len(labels) != len(set(labels)):
                    raise _SyntaxFail("Duplicate Enum symbol", "Use distinct Enum symbols.")
                return types.enum_t(*labels)
            case "Record" | "Sum":
                need("(")
                pairs: list[tuple[str, types.Type]] = []
                while True:
                    k = ident()
                    need(":")
                    pairs.append((k, lower_req(union())))
                    if not eat(","):
                        break
                need(")")
                return types.RecordT(tuple(pairs)) if name == "Record" else types.SumT(tuple(pairs))
            case _:
                raise _SyntaxFail(f"Unknown type {name!r}", "Use a valid 0.2.0 type name.")

    try:
        st = union()
        if peek() is not None:
            raise _SyntaxFail(f"Unexpected token {toks[pos][1]!r}", "Check type syntax.")
        _, diags = lower_surface_type(st, span)
        return (None, diags) if diags else (st, ())
    except (_SyntaxFail, ValueError) as exc:
        msg = exc.msg if isinstance(exc, _SyntaxFail) else str(exc)
        fix = exc.fix if isinstance(exc, _SyntaxFail) else "Check type syntax."
        return None, (diag_err(diagnostics.Code.E102, msg, fix, span),)


def parse_quantity(
    text: str, kind: Literal["bytes", "time"], span: diagnostics.SourceSpan | None = None
) -> tuple[int | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse a 0.2.0 `quantity` string (e.g. `4 GiB`, `30 m`) into positive bytes or seconds."""
    units = _BYTE_UNITS if kind == "bytes" else _TIME_UNITS
    m = _QTY_RE.fullmatch(text)
    if not m or m.group(2) not in units or float(m.group(1)) <= 0:
        return None, (diag_err(diagnostics.Code.E102, f"Invalid {kind} quantity {text!r}", f"Use `<num> <unit>` ({', '.join(units)}).", span),)
    return int(math.ceil(float(m.group(1)) * units[m.group(2)])), ()


# ---------------------------------------------------------------------------
# Direct Predicate parser via Python stdlib tokenize + ast.parse (§6.1)
# ---------------------------------------------------------------------------

_AST_CMP: dict[type[ast.cmpop], abt.CmpOp] = {
    ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=",
}
_AST_ARITH: dict[type[ast.operator], abt.ArithOp] = {
    ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.Mod: "%",
}


def _rewrite_enum_syms(text: str) -> str:
    toks = [t for t in tokenize.generate_tokens(io.StringIO(text).readline) if t.type not in (
        tokenize.ENDMARKER, tokenize.NEWLINE, tokenize.NL)]
    out: list[tuple[int, str]] = []
    for i, t in enumerate(toks):
        prev = toks[i - 1] if i > 0 else None
        nxt = toks[i + 1] if i + 1 < len(toks) else None
        is_dot_sym = (
            t.type == tokenize.OP and t.string == "." and nxt is not None and nxt.type == tokenize.NAME
            and (prev is None or (prev.type not in (tokenize.NAME, tokenize.NUMBER) and prev.string not in (")", "]")))
        )
        if is_dot_sym:
            out.append((tokenize.NAME, "__sym__"))
        out.append((t.type, t.string))
    return tokenize.untokenize(out)


def _sym_label(n: ast.expr) -> str | None:
    return n.attr if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "__sym__" else None


def parse_pred(
    text: str,
    env: Mapping[str, types.Type] | None = None,
    span: diagnostics.SourceSpan | None = None,
) -> tuple[abt.Pred | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse a 0.2.0 predicate directly into Kernel `abt.Pred` using Python's ast.parse."""
    extra: list[diagnostics.Diagnostic] = []

    def conv(node: ast.expr) -> abt.Pred:
        match node:
            case ast.Constant(value=int(n)) if not isinstance(n, bool):
                return abt.PLit(abt.IntVal(n))
            case ast.Constant(value=float(f)) if math.isfinite(f):
                return abt.PLit(abt.FloatVal(f))
            case ast.Constant(value=str(s)):
                return abt.PLit(abt.StringVal(s))
            case ast.Name(id="true" | "false" as b):
                return abt.PLit(abt.BoolVal(b == "true"))
            case ast.Name(id="null"):
                raise _SyntaxFail("Compare `null` with `==` or `!=`", "Use `x == null`.")
            case ast.Name(id=name):
                return abt.PVar(name)
            case ast.Attribute(value=ast.Name(id="__sym__")):
                raise _SyntaxFail("Compare `.Symbol` with `==` or `!=`", "Use `x == .Symbol`.")
            case ast.Attribute(value=target, attr=fld):
                return abt.PField(conv(target), fld)
            case ast.Subscript(value=target, slice=idx):
                return abt.PIndex(conv(target), conv(idx))
            case ast.UnaryOp(op=ast.Not(), operand=arg):
                return abt.PNot(conv(arg))
            case ast.UnaryOp(op=ast.USub(), operand=arg):
                inner = conv(arg)
                if isinstance(inner, abt.PLit) and isinstance(inner.value, abt.IntVal):
                    return abt.PLit(abt.IntVal(-inner.value.value))
                if isinstance(inner, abt.PLit) and isinstance(inner.value, abt.FloatVal):
                    return abt.PLit(abt.FloatVal(-inner.value.value))
                return abt.PArith("-", abt.PLit(abt.IntVal(0)), inner)
            case ast.BoolOp(op=op, values=vals):
                cur = conv(vals[0])
                for v in vals[1:]:
                    cur = abt.PAnd(cur, conv(v)) if isinstance(op, ast.And) else abt.POr(cur, conv(v))
                return cur
            case ast.Compare(left=left, ops=[cmp_op], comparators=[right]) if type(cmp_op) in _AST_CMP:
                op_s = _AST_CMP[type(cmp_op)]
                l_null = isinstance(left, ast.Name) and left.id == "null"
                r_null = isinstance(right, ast.Name) and right.id == "null"
                if op_s in ("==", "!=") and (l_null or r_null):
                    tag = abt.PIsTag(conv(right if l_null else left), "Null")
                    return tag if op_s == "==" else abt.PNot(tag)
                ls = _sym_label(left)
                rs = _sym_label(right)
                if op_s in ("==", "!=") and (ls is not None or rs is not None):
                    lbl = ls if ls is not None else rs
                    assert lbl is not None
                    eo = conv(right if ls is not None else left)
                    lit_t: types.Type | None = None
                    if env is not None:
                        ot, oerrs = statics.check_pred(env, eo, span)
                        if oerrs:
                            from .elaborate import static_error_to_diagnostic
                            extra.extend(static_error_to_diagnostic(e) for e in oerrs)
                            raise _SyntaxFail("", "")
                        if not (isinstance(ot, types.SumT) and types.is_enum(ot) and lbl in ot.arms):
                            extra.append(diag_err(diagnostics.Code.E206,
                                         f"`.{lbl}` mismatches Enum", "Use an Enum symbol.", span))
                            raise _SyntaxFail("", "")
                        lit_t = ot
                    lit = abt.PLit(abt.InjVal(lbl, abt.UNIT_VAL), lit_t)
                    return abt.PCmp(op_s, lit, eo) if ls is not None else abt.PCmp(op_s, eo, lit)
                return abt.PCmp(op_s, conv(left), conv(right))
            case ast.BinOp(left=left, op=arith_op, right=right) if type(arith_op) in _AST_ARITH:
                return abt.PArith(_AST_ARITH[type(arith_op)], conv(left), conv(right))
            case ast.Call(func=ast.Name(id=fn), args=args, keywords=[]):
                if fn not in _MATH_FNS:
                    extra.append(diag_err(diagnostics.Code.E206,
                                 f"Unknown math function {fn!r}", "Use a 0.2.0 math function.", span))
                    raise _SyntaxFail("", "")
                return abt.PMath(cast(abt.MathFn, fn), tuple(conv(a) for a in args))
            case _:
                raise _SyntaxFail(f"Unsupported predicate syntax {ast.dump(node)}", "Use 0.2.0 predicate operators.")

    try:
        return conv(ast.parse(_rewrite_enum_syms(text), mode="eval").body), ()
    except (_SyntaxFail, SyntaxError, tokenize.TokenError) as exc:
        if extra:
            return None, tuple(extra)
        msg = exc.msg if isinstance(exc, _SyntaxFail) else f"Invalid predicate syntax: {exc}"
        fix = exc.fix if isinstance(exc, _SyntaxFail) else "Check predicate syntax."
        return None, (diag_err(diagnostics.Code.E102, msg, fix, span),)


def parse_str_template(
    text: str, span: diagnostics.SourceSpan | None = None
) -> tuple[abt.Template | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse a string template with `{port}`, `{port.field}`, `{runtime.cores|memory}`, `{{`/`}}`."""
    parts: list[str | abt.PortRef] = []

    def push_str(s: str) -> None:
        if not s:
            return
        if parts and isinstance(parts[-1], str):
            parts[-1] = parts[-1] + s
        else:
            parts.append(s)

    pos = 0
    for m in _TPL_RE.finditer(text):
        push_str(text[pos:m.start()])
        pos = m.end()
        if m.group(2) is not None:
            return None, (diag_err(diagnostics.Code.E102, f"Stray `{m.group(2)}` in template", "Close `{...}` or escape `{{`/`}}`.", span),)
        if m.group(1) is None:
            push_str(m.group(0)[0])
            continue
        segs = m.group(1).strip().split(".")
        is_rt = len(segs) == 2 and segs[0] == "runtime" and segs[1] in ("cores", "memory")
        if is_rt or (len(segs) in (1, 2) and segs[0] != "runtime" and all(IDENT_RE.match(s) for s in segs)):
            parts.append(abt.PortRef(segs[0], segs[1] if len(segs) == 2 else None))
        else:
            return None, (diag_err(diagnostics.Code.E102, f"Invalid hole {{{m.group(1)}}}", "Use `{port}`, `{port.field}`, or `{runtime.cores|memory}`.", span),)
    push_str(text[pos:])
    return tuple(parts), ()


def _split_cmd_words(text: str, span: diagnostics.SourceSpan | None) -> tuple[list[str] | None, tuple[diagnostics.Diagnostic, ...]]:
    words: list[str] = []
    buf: list[str] = []
    depth = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if depth == 0 and ch.isspace():
            if buf:
                words.append("".join(buf))
                buf.clear()
        elif depth == 0 and ch in ("{", "}") and i + 1 < len(text) and text[i + 1] == ch:
            buf.append(ch + ch)
            i += 1
        else:
            depth += 1 if ch == "{" else (-1 if ch == "}" else 0)
            if depth < 0:
                return None, (diag_err(diagnostics.Code.E102, "Stray `}` in command", "Escape braces as `}}`.", span),)
            buf.append(ch)
        i += 1
    if depth != 0:
        return None, (diag_err(diagnostics.Code.E102, "Unclosed `{` in command", "Close every `{...}` hole.", span),)
    if buf:
        words.append("".join(buf))
    return words, ()


def parse_cmd_template(
    text: str,
    ports: Mapping[str, types.Type] | None = None,
    span: diagnostics.SourceSpan | None = None,
) -> tuple[tuple[abt.Word, ...] | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse a 0.2.0 `cmd_tpl` into Kernel `abt.Word`s (resolving `{port: words}` via `ports`)."""
    raw_words, wd = _split_cmd_words(text, span)
    if wd or raw_words is None:
        return None, wd
    words: list[abt.Word] = []
    for raw in raw_words:
        if raw.startswith("{") and raw.endswith("}") and not raw.startswith("{{") and ":" in raw[1:-1]:
            port, body = raw[1:-1].split(":", 1)
            port = port.strip()
            if not IDENT_RE.match(port):
                return None, (diag_err(diagnostics.Code.E102, f"Invalid hole port {port!r}", "Use `{port: words}`.", span),)
            sub, sd = parse_cmd_template(body.strip(), ports, span)
            if sd or sub is None:
                return None, sd
            if ports is None:
                words.append(abt.OptFlagWord(port, sub))
            elif (pt := ports.get(port)) is None:
                return None, (diag_err(diagnostics.Code.E201, f"Unbound hole port {port!r}", f"Declare `{port}`.", span),)
            elif isinstance(pt, types.BoolT) or types.is_opt(pt):
                words.append(abt.OptFlagWord(port, sub))
            elif isinstance(pt, types.ListT):
                words.append(abt.RepeatWord(port, sub))
            else:
                return None, (diag_err(diagnostics.Code.E203, f"`{{{port}: ...}}` needs Bool, Opt, or List", "Fix port type.", span),)
        else:
            parts, pd = parse_str_template(raw, span)
            if pd or parts is None:
                return None, pd
            as_words = tuple(abt.LitWord(p) if isinstance(p, str) else abt.HoleWord(p) for p in parts)
            words.append(as_words[0] if len(as_words) == 1 else abt.JoinWord(as_words))
    return tuple(words), ()
