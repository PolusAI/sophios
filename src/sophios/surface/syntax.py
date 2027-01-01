"""YAML 1.2 loader/emitter (`ruamel.yaml`), 0.2.0 micro-grammars, and ToolResolver protocol."""
from collections.abc import Callable, Mapping
import io
import math
import re
from typing import Any, Literal, Protocol, TypeAlias
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq, TaggedScalar
from ruamel.yaml.constructor import DuplicateKeyError
from ruamel.yaml.error import YAMLError

from sophios import conventions, diagnostics
from sophios.kernel import abt, statics, types

RESERVED_IDENTS: frozenset[str] = frozenset(("true", "false", "null", "and", "or", "not"))
# An `each:` block holds items, a nested `each:` and `drop_nulls`, so no input port may take those two names.
RESERVED_PORT_NAMES: frozenset[str] = RESERVED_IDENTS | {"each", "drop_nulls"}
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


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


class _QuotedString:
    """§6.1 double-quoted string escaping and unescaping (preserving UTF-8)."""

    _ESCAPES: dict[str, str] = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"'}

    @classmethod
    def unescape_quoted(cls, inner: str) -> str:
        return re.sub(r"\\(.)", lambda m: cls._ESCAPES.get(m.group(1), m.group(1)), inner)

    @staticmethod
    def format_quoted(s: str) -> str:
        esc = (
            s.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\t", "\\t")
            .replace("\r", "\\r")
        )
        return f'"{esc}"'

    @classmethod
    def format_cmd_lit(cls, s: str) -> str:
        if s and not any(c.isspace() or c in '"{}\\' for c in s):
            return s
        return cls.format_quoted(s)


def unescape_quoted(inner: str) -> str:
    """Unescape the interior of a §6.1 double-quoted string without corrupting UTF-8."""
    return _QuotedString.unescape_quoted(inner)


def format_quoted(s: str) -> str:
    """Format a string as a §6.1 double-quoted literal preserving UTF-8."""
    return _QuotedString.format_quoted(s)


def format_cmd_lit(s: str) -> str:
    """Format a literal argv word for `cmd_tpl` (bare when safe, §6.1 quoted string otherwise)."""
    return _QuotedString.format_cmd_lit(s)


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
        if key is not None:
            if isinstance(node, CommentedSeq):
                pair = lc.item(key)
            elif is_key:
                pair = lc.key(key)
            else:
                pair = lc.value(key)
            if pair is not None:
                return diagnostics.SourceSpan(path, int(pair[0]) + 1, int(pair[1]) + 1)
        if getattr(lc, "line", None) is not None and getattr(lc, "col", None) is not None:
            return diagnostics.SourceSpan(path, int(lc.line) + 1, int(lc.col) + 1)
    return diagnostics.SourceSpan(path, 1, 1)


class _YamlCodec:
    """YAML 1.2 round-trip codec enforcing 0.2.0 tag and duplicate-key rules."""

    _WIC_TAGS: frozenset[str] = frozenset(("!&", "!*", "!ii"))

    @staticmethod
    def _yaml() -> YAML:
        codec = YAML(typ="rt")
        codec.allow_duplicate_keys = False
        codec.default_flow_style = False
        return codec

    @classmethod
    def dump(cls, obj: Any) -> str:
        buf = io.StringIO()
        cls._yaml().dump(obj, buf)
        return buf.getvalue()

    @classmethod
    def _normalize(cls, node: Any, path: str, diags: list[diagnostics.Diagnostic], span: diagnostics.SourceSpan) -> Any:
        if isinstance(node, (CommentedMap, CommentedSeq)):
            if (t := tag_of(node)) is not None:
                diags.append(
                    diag_err(diagnostics.Code.E102, f"Tag {t!r} must be on a scalar", "Tag scalars only.", span)
                )
            if isinstance(node, CommentedMap):
                for k, v in list(node.items()):
                    if isinstance(k, TaggedScalar):
                        diags.append(
                            diag_err(
                                diagnostics.Code.E102,
                                f"Tagged key {tag_of(k)!r} forbidden",
                                "Tag values only.",
                                span_of(node, path, k, True),
                            )
                        )
                    if (nv := cls._normalize(v, path, diags, span_of(node, path, k))) is not v:
                        node[k] = nv
            else:
                for idx, item in enumerate(node):
                    if (nv := cls._normalize(item, path, diags, span_of(node, path, idx))) is not item:
                        node[idx] = nv
            return node
        if isinstance(node, TaggedScalar):
            t = tag_of(node)
            if t is not None and t not in cls._WIC_TAGS:
                diags.append(
                    diag_err(diagnostics.Code.E102, f"Unsupported tag {t!r}", "Use only `!&`, `!*`, `!ii`.", span)
                )
                return node
            if t == "!ii":
                try:
                    decoded = cls.ii_literal(node)
                except YAMLError as exc:
                    diags.append(
                        diag_err(
                            diagnostics.Code.E102,
                            "Invalid `!ii` literal",
                            "Use a valid scalar literal.",
                            span,
                            str(exc),
                        )
                    )
                    return None
                if isinstance(decoded, (dict, list, TaggedScalar)):
                    diags.append(
                        diag_err(
                            diagnostics.Code.E102,
                            "`!ii` must tag a scalar literal",
                            "Quote string values or omit `!ii`.",
                            span,
                        )
                    )
                    return None
                return decoded
        return node

    @classmethod
    def ii_literal(cls, node: TaggedScalar) -> Any:
        """The value an `!ii` tag holds: a quoted scalar is a string, anything else is read as YAML."""
        if node.style in ('"', "'"):
            return str(node.value)
        return cls._yaml().load(str(node.value))

    @classmethod
    def parse(cls, text: str, path: str = "<string>") -> tuple[Any, tuple[diagnostics.Diagnostic, ...]]:
        try:
            root = cls._yaml().load(text)
        except YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            span = (
                diagnostics.SourceSpan(path, mark.line + 1, mark.column + 1)
                if mark
                else diagnostics.SourceSpan(path, 1, 1)
            )
            if isinstance(exc, DuplicateKeyError):
                return None, (
                    diag_err(
                        diagnostics.Code.E102, "Duplicate YAML key", "Remove duplicate mapping key.", span, str(exc)
                    ),
                )
            return None, (diag_err(diagnostics.Code.E101, "Invalid YAML syntax", "Fix YAML syntax.", span, str(exc)),)
        if root is None and not text.strip():
            return None, (
                diag_err(
                    diagnostics.Code.E102,
                    "Empty YAML document",
                    "Provide `workflow:` or `tool:`.",
                    diagnostics.SourceSpan(path, 1, 1),
                ),
            )
        diags: list[diagnostics.Diagnostic] = []
        root = cls._normalize(root, path, diags, span_of(root, path))
        return (root, ()) if not diags else (None, tuple(diags))


def dump_yaml(obj: Any) -> str:
    """Emit a Python mapping/sequence (with optional TaggedScalars) as canonical YAML 1.2."""
    return _YamlCodec.dump(obj)


def ii_literal(node: TaggedScalar) -> Any:
    """The value an `!ii` tag holds, for a document built in memory rather than read from text."""
    return _YamlCodec.ii_literal(node)


def parse_yaml(text: str, path: str = "<string>") -> tuple[Any, tuple[diagnostics.Diagnostic, ...]]:
    """Parse YAML 1.2 text via ruamel.yaml with spans, duplicate-key, tag, and `!ii` normalization."""
    return _YamlCodec.parse(text, path)


# ---------------------------------------------------------------------------
# Union label & Kernel SumT union recognition
# ---------------------------------------------------------------------------


class _UnionTypes:
    """Canonical 13-constructor union labels and Kernel `SumT` union recognition."""

    _TYPE_LABELS: dict[type, str] = {
        types.BoolT: "Bool",
        types.IntT: "Int",
        types.FloatT: "Float",
        types.StringT: "String",
        types.FileT: "File",
        types.DirT: "Dir",
        types.ListT: "List",
        types.MapT: "Map",
        types.AnyT: "Any",
    }

    @classmethod
    def label(cls, typ: types.Type) -> str:
        if (lbl := cls._TYPE_LABELS.get(type(typ))) is not None:
            return lbl
        if isinstance(typ, types.RecordT):
            return "Unit" if not typ.items else "Record"
        if isinstance(typ, types.SumT):
            if types.is_opt(typ):
                return "Opt"
            if types.is_enum(typ):
                return "Enum"
            return "Sum"
        return "Sum"

    @classmethod
    def is_union_sum(cls, t: types.Type) -> bool:
        return (
            isinstance(t, types.SumT)
            and len(t.items) >= 2
            and not types.is_opt(t)
            and not types.is_enum(t)
            and all(lbl == cls.label(arm) for lbl, arm in t.items)
        )


def union_label(typ: types.Type) -> str:
    """Canonical 13-constructor label for a union arm."""
    return _UnionTypes.label(typ)


def is_union_sum(t: types.Type) -> bool:
    """Return True iff `t` is a Kernel `SumT` formed by a surface union `tau_1 | ... | tau_k`."""
    return _UnionTypes.is_union_sum(t)


def union_arm[V](
    raw: Any,
    union: types.SumT,
    take: Callable[[Any, types.Type], V | None],
    span: diagnostics.SourceSpan | None = None,
) -> tuple[str, V] | diagnostics.Diagnostic:
    """The arm of `union` a literal `raw` is: `{Label: x}` names it; else the arms other than File and Dir are asked
    first, File and Dir only when none of them takes `raw`; two takers in that group is E203."""
    if isinstance(raw, Mapping) and len(raw) == 1:
        label, payload = next(iter(raw.items()))
        if isinstance(label, str) and label in union.arms:
            taken = take(payload, union.arms[label])
            if taken is None:
                return diag_err(diagnostics.Code.E203, f"{payload!r} is not a {label}", f"Write a {label} value.", span)
            return label, taken
    path_labels = [label for label, arm in union.items if isinstance(arm, (types.FileT, types.DirT))]
    other_labels = [label for label in union.arms if label not in path_labels]
    for group in (other_labels, path_labels):
        hits: list[tuple[str, V]] = []
        for label in group:
            taken = take(raw, union.arms[label])
            if taken is not None:
                hits.append((label, taken))
        if len(hits) == 1:
            return hits[0]
        if hits:
            spellings = " or ".join(f"`{{{label}: {raw}}}`" for label, _ in hits)
            return diag_err(
                diagnostics.Code.E203,
                f"Ambiguous literal {raw!r} ({', '.join(label for label, _ in hits)})",
                f"Name the arm: write {spellings}.",
                span,
            )
    return diag_err(diagnostics.Code.E203, f"Literal {raw!r} matches no union arm", "Match a union arm.", span)


# ---------------------------------------------------------------------------
# Shared micro-grammar cursor for type_expr and pred (§6.1)
# ---------------------------------------------------------------------------


class _SyntaxFail(Exception):
    def __init__(self, msg: str, fix: str) -> None:
        super().__init__(msg)
        self.msg = msg
        self.fix = fix


class _Cursor:
    """Shared lookahead cursor over a tokenized micro-grammar stream."""

    def __init__(self, text: str, tok_re: re.Pattern[str], err_fix: str) -> None:
        self.toks: list[tuple[str, str]] = []
        for m in tok_re.finditer(text):
            if m.lastgroup == "BAD":
                raise _SyntaxFail(f"Unexpected character {m.group(0)!r}", err_fix)
            if m.lastgroup is not None:
                self.toks.append((m.lastgroup, m.group(m.lastgroup)))
        self.pos = 0

    def peek(self, off: int = 0) -> tuple[str, str] | None:
        return self.toks[self.pos + off] if self.pos + off < len(self.toks) else None

    def take(self) -> tuple[str, str]:
        tok = self.toks[self.pos]
        self.pos += 1
        return tok

    def eat(self, val: str, kind: str = "OP") -> bool:
        if self.peek() == (kind, val):
            self.pos += 1
            return True
        return False

    def need(self, op: str) -> None:
        if not self.eat(op):
            raise _SyntaxFail(f"Expected {op!r}", f"Add missing {op!r}.")

    def ident(self, pattern: re.Pattern[str] = IDENT_RE, label: str = "identifier") -> str:
        tok = self.peek()
        if tok is None or tok[0] != "ID" or not pattern.match(tok[1]):
            got = tok[1] if tok else "EOF"
            raise _SyntaxFail(f"Expected {label}, got {got!r}", f"Use a valid {label}.")
        self.pos += 1
        return tok[1]

    def quoted_str(self) -> str:
        tok = self.peek()
        if tok is None or tok[0] != "STR":
            raise _SyntaxFail("Expected quoted string", 'Wrap string in "...".')
        self.pos += 1
        return unescape_quoted(tok[1][1:-1])

    def sep_by[T](self, elem: Callable[[], T], close: str, *, allow_empty: bool = False) -> list[T]:
        if allow_empty and self.eat(close):
            return []
        items = [elem()]
        while self.eat(","):
            items.append(elem())
        self.need(close)
        return items


class _TypeParser:
    """Recursive-descent parser for 0.2.0 `type_expr` directly into Kernel `types.Type`."""

    _FMT_RE = re.compile(r"^[a-z0-9_-]+(?:/[a-z0-9_-]+)*$")
    _TOK_RE = re.compile(
        r"""
        \s*(?:
            (?P<STR>"(?:[^"\\]|\\.)*")
          | (?P<OP>[|(),:\[\]=])
          | (?P<ID>[A-Za-z0-9_][A-Za-z0-9_/-]*)
          | (?P<BAD>.)
        )
        """,
        re.VERBOSE,
    )
    _SCALARS: dict[str, types.Type] = {
        "Bool": types.BOOL,
        "Int": types.INT,
        "Float": types.FLOAT,
        "String": types.STRING,
        "Unit": types.UNIT,
        "Any": types.ANY,
    }

    def __init__(self, text: str) -> None:
        self._cur = _Cursor(text, self._TOK_RE, "Check type syntax.")

    def parse(self) -> types.Type:
        typ = self._union()
        if (rem := self._cur.peek()) is not None:
            raise _SyntaxFail(f"Unexpected token {rem[1]!r}", "Check type syntax.")
        return typ

    def _union(self) -> types.Type:
        items = [self._atom()]
        while self._cur.eat("|"):
            items.append(self._atom())
        if len(items) == 1:
            return items[0]
        arms: dict[str, types.Type] = {}
        for member in items:
            lbl = union_label(member)
            if lbl in arms:
                raise _SyntaxFail(f"Union arms share label {lbl!r}", f"Use explicit Sum(...) for {lbl}.")
            arms[lbl] = member
        return types.SumT(arms)

    def _parse_file(self) -> types.FileT:
        if not self._cur.eat("(") or self._cur.eat(")"):
            return types.FileT()
        fmts: set[str] = set()
        enc: types.Encoding | None = None
        comps: set[str] = set()
        while True:
            if self._cur.peek(1) != ("OP", "="):
                if fmts:
                    raise _SyntaxFail("Duplicate format path in File(...)", "Separate multiple formats with `|`.")
                fmts.add(self._cur.ident(self._FMT_RE, "format path"))
                while self._cur.eat("|"):
                    fmts.add(self._cur.ident(self._FMT_RE, "format path"))
            else:
                key = self._cur.ident()
                self._cur.need("=")
                if key == "enc":
                    raw = self._cur.ident()
                    match raw:
                        case "gzip" | "bgzip" | "zstd":
                            enc = raw
                        case _:
                            raise _SyntaxFail(f"Unsupported encoding {raw!r}", "Use gzip, bgzip, or zstd.")
                elif key == "companions":
                    self._cur.need("[")
                    comps.update(self._cur.sep_by(self._cur.quoted_str, "]", allow_empty=True))
                else:
                    raise _SyntaxFail(f"Unknown File arg {key!r}", "Use enc=... or companions=[...].")
            if not self._cur.eat(","):
                break
        self._cur.need(")")
        return types.FileT(fmts=frozenset(fmts), enc=enc, companions=frozenset(comps))

    def _pair(self) -> tuple[str, types.Type]:
        k = self._cur.ident()
        self._cur.need(":")
        return k, self._union()

    def _atom(self) -> types.Type:
        name = self._cur.ident()
        if name in self._SCALARS:
            return self._SCALARS[name]
        match name:
            case "File":
                return self._parse_file()
            case "Dir":
                if not self._cur.eat("(") or self._cur.eat(")"):
                    return types.DirT()
                if self._cur.peek() == ("ID", "of") and self._cur.peek(1) == ("OP", "="):
                    self._cur.ident()
                    self._cur.need("=")
                    inner = self._union()
                    self._cur.need(")")
                    return types.DirT(of=inner)
                fmt = self._cur.ident(self._FMT_RE, "format path")
                self._cur.need(")")
                return types.DirT(fmt=fmt)
            case "List":
                self._cur.need("(")
                inner = self._union()
                self._cur.need(")")
                return types.ListT(inner)
            case "Map":
                self._cur.need("(")
                inner = self._union()
                self._cur.need(")")
                return types.MapT(inner)
            case "Opt":
                self._cur.need("(")
                inner = self._union()
                self._cur.need(")")
                return types.opt_t(inner)
            case "Enum":
                self._cur.need("(")
                labels = self._cur.sep_by(self._cur.ident, ")")
                if len(labels) != len(set(labels)):
                    raise _SyntaxFail("Duplicate Enum symbol", "Use distinct Enum symbols.")
                return types.enum_t(*labels)
            case "Record":
                self._cur.need("(")
                return types.RecordT(tuple(self._cur.sep_by(self._pair, ")")))
            case "Sum":
                self._cur.need("(")
                return types.SumT(tuple(self._cur.sep_by(self._pair, ")")))
            case _:
                raise _SyntaxFail(f"Unknown type {name!r}", "Use a valid 0.2.0 type name.")


def parse_type_expr(
    text: str, span: diagnostics.SourceSpan | None = None
) -> tuple[types.Type | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse a 0.2.0 `type_expr` string directly into a Kernel `types.Type`."""
    try:
        return _TypeParser(text).parse(), ()
    except (_SyntaxFail, ValueError) as exc:
        msg = exc.msg if isinstance(exc, _SyntaxFail) else str(exc)
        fix = exc.fix if isinstance(exc, _SyntaxFail) else "Check type syntax."
        return None, (diag_err(diagnostics.Code.E102, msg, fix, span),)


class _QuantityParser:
    """Parser for 0.2.0 byte (SI/IEC) and time quantities."""

    _QTY_RE = re.compile(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)\s*")
    _BYTE_UNITS: dict[str, int] = {
        "B": 1,
        "KB": 10**3,
        "MB": 10**6,
        "GB": 10**9,
        "TB": 10**12,
        "KiB": 2**10,
        "MiB": 2**20,
        "GiB": 2**30,
        "TiB": 2**40,
    }
    _TIME_UNITS: dict[str, int] = {"s": 1, "m": 60, "h": 3600, "d": 86400}

    @classmethod
    def parse(
        cls, text: str, kind: Literal["bytes", "time"], span: diagnostics.SourceSpan | None = None
    ) -> tuple[int | None, tuple[diagnostics.Diagnostic, ...]]:
        units = cls._BYTE_UNITS if kind == "bytes" else cls._TIME_UNITS
        m = cls._QTY_RE.fullmatch(text)
        if not m or m.group(2) not in units or float(m.group(1)) <= 0:
            return None, (
                diag_err(
                    diagnostics.Code.E102,
                    f"Invalid {kind} quantity {text!r}",
                    f"Use `<num> <unit>` ({', '.join(units)}).",
                    span,
                ),
            )
        return int(math.ceil(float(m.group(1)) * units[m.group(2)])), ()


def parse_quantity(
    text: str, kind: Literal["bytes", "time"], span: diagnostics.SourceSpan | None = None
) -> tuple[int | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse a 0.2.0 `quantity` string (e.g. `4 GiB`, `30 m`) into positive bytes or seconds."""
    return _QuantityParser.parse(text, kind, span)


# ---------------------------------------------------------------------------
# Direct Pratt Predicate parser over _Cursor (§6.1 — zero Python keyword leaks)
# ---------------------------------------------------------------------------


class _PredParser:
    """Pratt parser compiling 0.2.0 §6.1 predicates directly into Kernel `abt.Pred`."""

    _Node: TypeAlias = abt.Pred | tuple[Literal["null", "sym"], str]
    _TOK_RE = re.compile(
        r"""
        \s*(?:
            (?P<STR>"(?:[^"\\]|\\.)*")
          | (?P<NUM>[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)
          | (?P<OP>==|!=|<=|>=|[\-<>.,()\[\]])
          | (?P<ID>[A-Za-z_][A-Za-z0-9_]*)
          | (?P<BAD>.)
        )
        """,
        re.VERBOSE,
    )
    _BIN_PREC: dict[tuple[str, str], int] = {
        ("ID", "or"): 1,
        ("ID", "and"): 2,
        ("OP", "=="): 4,
        ("OP", "!="): 4,
        ("OP", "<"): 4,
        ("OP", "<="): 4,
        ("OP", ">"): 4,
        ("OP", ">="): 4,
    }

    def __init__(
        self, text: str, env: Mapping[str, types.Type] | None, span: diagnostics.SourceSpan | None
    ) -> None:
        self._cur = _Cursor(text, self._TOK_RE, "Check predicate syntax.")
        self._env = env
        self._span = span
        self.extra: list[diagnostics.Diagnostic] = []

    def parse(self) -> abt.Pred:
        pred = self._req(self._expr(1))
        if (rem := self._cur.peek()) is not None:
            raise _SyntaxFail(f"Unexpected token {rem[1]!r}", "Check predicate syntax.")
        return pred

    def _req(self, node: _Node) -> abt.Pred:
        if isinstance(node, tuple):
            msg = "Compare `null` with `==` or `!=`" if node[0] == "null" else "Compare `.Symbol` with `==` or `!=`"
            raise _SyntaxFail(msg, "Use `==` or `!=`.")
        return node

    def _cmp_sym(self, op: Literal["==", "!="], expr: abt.Pred, lbl: str, *, sym_on_left: bool) -> abt.Pred:
        if self._env is None:
            lit = abt.PLit(abt.InjVal(lbl, abt.UNIT_VAL), None)
            return abt.PCmp(op, lit, expr) if sym_on_left else abt.PCmp(op, expr, lit)
        ot, oerrs = statics.check_pred(self._env, expr, self._span)
        if oerrs:
            from .elaborate import static_error_to_diagnostic
            self.extra.extend(static_error_to_diagnostic(e) for e in oerrs)
            raise _SyntaxFail("", "")
        if types.is_enum(ot) and lbl in ot.arms:
            lit = abt.PLit(abt.InjVal(lbl, abt.UNIT_VAL), ot)
            return abt.PCmp(op, lit, expr) if sym_on_left else abt.PCmp(op, expr, lit)
        if isinstance(ot, types.SumT) and lbl in ot.arms:
            tag = abt.PIsTag(expr, lbl)
            return tag if op == "==" else abt.PNot(tag)
        self.extra.append(
            diag_err(diagnostics.Code.E206, f"`.{lbl}` is not a case of {ot}",
                     "Use an Enum or Sum arm label.", self._span)
        )
        raise _SyntaxFail("", "")

    def _combine(self, op: str, left: _Node, right: _Node) -> abt.Pred:
        match op:
            case "or":
                return abt.POr(self._req(left), self._req(right))
            case "and":
                return abt.PAnd(self._req(left), self._req(right))
            case "==" | "!=":
                match (left, right):
                    case (("null", _), _):
                        tag = abt.PIsTag(self._req(right), "Null")
                        return tag if op == "==" else abt.PNot(tag)
                    case (_, ("null", _)):
                        tag = abt.PIsTag(self._req(left), "Null")
                        return tag if op == "==" else abt.PNot(tag)
                    case (("sym", lbl), _):
                        return self._cmp_sym(op, self._req(right), lbl, sym_on_left=True)
                    case (_, ("sym", lbl)):
                        return self._cmp_sym(op, self._req(left), lbl, sym_on_left=False)
                    case _:
                        return abt.PCmp(op, self._req(left), self._req(right))
            case "<" | "<=" | ">" | ">=":
                return abt.PCmp(op, self._req(left), self._req(right))
            case _:
                raise _SyntaxFail(f"Unknown operator {op!r}", "Use a valid predicate operator.")

    def _parse_num(self, raw: str, *, neg: bool = False) -> abt.PLit:
        text = f"-{raw}" if neg else raw
        if any(ch in raw for ch in ".eE"):
            f = float(text)
            if not math.isfinite(f):
                raise _SyntaxFail(f"Non-finite float {text!r}", "Use a finite number.")
            return abt.PLit(abt.FloatVal(f))
        return abt.PLit(abt.IntVal(int(text)))

    def _expr(self, min_prec: int) -> _Node:
        left = self._prefix()
        while (tok := self._cur.peek()) is not None and (prec := self._BIN_PREC.get(tok, 0)) >= min_prec:
            op = self._cur.take()[1]
            # Comparisons (prec 4) are non-chaining; all others are left-associative
            rhs = self._expr(prec + 1)
            if prec == 4 and (nxt := self._cur.peek()) is not None and self._BIN_PREC.get(nxt) == 4:
                raise _SyntaxFail(f"Chained comparison {nxt[1]!r} unsupported", "Join with `and`.")
            left = self._combine(op, left, rhs)
        return left

    def _prefix(self) -> _Node:
        if self._cur.eat("not", "ID"):
            return abt.PNot(self._req(self._expr(3)))
        if self._cur.eat("-"):
            tok = self._cur.peek()
            if tok is None or tok[0] != "NUM":
                raise _SyntaxFail("Unary `-` is only allowed on numeric literals",
                                  "Negate numeric literals directly (e.g. `-5`).")
            self._cur.take()
            return self._parse_num(tok[1], neg=True)
        node = self._atom()
        while True:
            if self._cur.eat("."):
                node = abt.PField(self._req(node), self._cur.ident())
            elif self._cur.eat("["):
                idx = self._req(self._expr(1))
                self._cur.need("]")
                node = abt.PIndex(self._req(node), idx)
            else:
                return node

    def _atom(self) -> _Node:
        tok = self._cur.peek()
        if tok is None:
            raise _SyntaxFail("Unexpected end of predicate", "Complete the predicate expression.")
        kind, val = tok
        if kind == "NUM":
            self._cur.take()
            return self._parse_num(val)
        if kind == "STR":
            return abt.PLit(abt.StringVal(self._cur.quoted_str()))
        if self._cur.eat("("):
            inner = self._expr(1)
            self._cur.need(")")
            return inner
        if self._cur.eat("."):
            return ("sym", self._cur.ident())
        if kind == "ID":
            self._cur.take()
            if val in ("true", "false"):
                return abt.PLit(abt.BoolVal(val == "true"))
            if val == "null":
                return ("null", "")
            if val in ("and", "or", "not"):
                raise _SyntaxFail(f"Unexpected keyword {val!r}", "Check predicate syntax.")
            if val == "len" and self._cur.eat("("):
                target = self._req(self._expr(1))
                self._cur.need(")")
                return abt.PLen(target)
            if val == "has" and self._cur.eat("("):
                target = self._req(self._expr(1))
                self._cur.need(",")
                key = self._req(self._expr(1))
                self._cur.need(")")
                return abt.PHas(target, key)
            return abt.PVar(val)
        raise _SyntaxFail(f"Unexpected token {val!r}", "Check predicate syntax.")


def parse_pred(
    text: str,
    env: Mapping[str, types.Type] | None = None,
    span: diagnostics.SourceSpan | None = None,
) -> tuple[abt.Pred | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse a 0.2.0 predicate directly into Kernel `abt.Pred` (only §6.1 keywords reserved)."""
    extra: list[diagnostics.Diagnostic] = []
    try:
        parser = _PredParser(text, env, span)
        extra = parser.extra
        return parser.parse(), ()
    except _SyntaxFail as exc:
        if extra:
            return None, tuple(extra)
        return None, (diag_err(diagnostics.Code.E102, exc.msg, exc.fix, span),)


# ---------------------------------------------------------------------------
# Unified brace/string template scanner (str_tpl and cmd_tpl — §6.1)
# ---------------------------------------------------------------------------


def _parse_hole(raw: str) -> abt.PortRef:
    segs = raw.strip().split(".")
    is_rt = len(segs) == 2 and segs[0] == "runtime" and segs[1] in ("cores", "memory")
    if is_rt or (len(segs) in (1, 2) and segs[0] != "runtime" and all(IDENT_RE.match(s) for s in segs)):
        return abt.PortRef(segs[0], segs[1] if len(segs) == 2 else None)
    raise _SyntaxFail(f"Invalid hole {{{raw}}}", "Use `{port}`, `{port.field}`, or `{runtime.cores|memory}`.")


def _scan_quoted(text: str, i: int) -> tuple[str, int]:
    j = i + 1
    while j < len(text):
        if text[j] == "\\":
            j += 2
        elif text[j] == '"':
            return unescape_quoted(text[i + 1:j]), j + 1
        else:
            j += 1
    raise _SyntaxFail('Unclosed `"` in command', 'Close every `"..."` literal.')


def _scan_atoms(text: str, i: int, *, stop_ws: bool) -> tuple[list[str | abt.PortRef], int]:
    """Scan literal/hole atoms (plus §6.1 quoted strings when `stop_ws=True`)."""
    parts: list[str | abt.PortRef] = []
    n = len(text)
    stops = '"{}' if stop_ws else "{}"

    def push(s: str, *, keep_empty: bool = False) -> None:
        if not s and (not keep_empty or parts):
            return
        if parts and isinstance(parts[-1], str):
            parts[-1] += s
        else:
            parts.append(s)

    while i < n and (not stop_ws or not text[i].isspace()):
        if stop_ws and text[i] == '"':
            lit, i = _scan_quoted(text, i)
            push(lit, keep_empty=True)
        elif text[i:i + 2] in ("{{", "}}"):
            push(text[i])
            i += 2
        elif text[i] == "}":
            raise _SyntaxFail("Stray `}` in template", "Escape braces as `}}`.")
        elif text[i] == "{":
            end = text.find("}", i + 1)
            if end < 0:
                raise _SyntaxFail("Unclosed `{` in template", "Close `{...}` or escape `{{`.")
            parts.append(_parse_hole(text[i + 1:end]))
            i = end + 1
        else:
            j = i + 1
            while j < n and text[j] not in stops and (not stop_ws or not text[j].isspace()):
                j += 1
            push(text[i:j])
            i = j
    return parts, i


def _find_clause(text: str, start: int) -> tuple[str, str, int] | None:
    """If `text[start:]` begins with a standalone `{port: body}` clause, return `(port, body, end_idx)`."""
    depth = 0
    colon = -1
    i = start
    while i < len(text):
        ch = text[i]
        if ch == '"':
            _, i = _scan_quoted(text, i)
            continue
        if ch == "{" and i + 1 < len(text) and text[i + 1] == "{":
            i += 2
            continue
        if ch == "}" and depth <= 1 and i + 1 < len(text) and text[i + 1] == "}":
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                if colon < 0 or (i + 1 < len(text) and not text[i + 1].isspace()):
                    return None
                return text[start + 1:colon].strip(), text[colon + 1:i].strip(), i + 1
        elif ch == ":" and depth == 1 and colon < 0:
            colon = i
        i += 1
    raise _SyntaxFail("Unclosed `{` in command", "Close every `{...}` hole.")


def parse_str_template(
    text: str, span: diagnostics.SourceSpan | None = None
) -> tuple[abt.Template | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse a string template with `{port}`, `{port.field}`, `{runtime.cores|memory}`, `{{`/`}}`."""
    try:
        parts, _ = _scan_atoms(text, 0, stop_ws=False)
        return tuple(parts), ()
    except _SyntaxFail as exc:
        return None, (diag_err(diagnostics.Code.E102, exc.msg, exc.fix, span),)


def _parse_single_quoted(raw: str) -> str:
    s = raw.strip()
    if not s.startswith('"'):
        raise _SyntaxFail(f"Expected quoted string, got {raw!r}", 'Quote as "...".')
    lit, end = _scan_quoted(s, 0)
    if end != len(s):
        raise _SyntaxFail(f"Unexpected trailing text after string in {raw!r}", 'Use a single "..." literal.')
    return lit


def parse_out_capture(
    text: str, span: diagnostics.SourceSpan | None = None
) -> tuple[abt.Capture | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse a 0.2.0 functional output capture (`glob(...)`, `path(...)`, `stdout`, `stderr`, `read(...)`)."""
    s = text.strip()
    if s == "stdout":
        return abt.StdoutCapture(), ()
    if s == "stderr":
        return abt.StderrCapture(), ()
    m = re.fullmatch(r"(glob|path|read)\s*\((.*)\)", s, flags=re.DOTALL)
    if not m:
        return None, (
            diag_err(
                diagnostics.Code.E102,
                f"Invalid output capture {text!r}",
                'Use `glob("...")`, `path("...")`, `stdout`, `stderr`, or `read(...)`.',
                span,
            ),
        )
    fn = m.group(1)
    arg = m.group(2).strip()
    if fn == "read":
        if arg == "stdout":
            return abt.ReadCapture(abt.StdoutCapture()), ()
        if arg == "stderr":
            return abt.ReadCapture(abt.StderrCapture()), ()
    try:
        unquoted = _parse_single_quoted(arg)
    except _SyntaxFail as exc:
        return None, (diag_err(diagnostics.Code.E102, exc.msg, exc.fix, span),)
    tmpl, td = parse_str_template(unquoted, span)
    if td or tmpl is None:
        return None, td
    if fn == "glob":
        return abt.GlobCapture(tmpl), ()
    if fn == "path":
        return abt.PathCapture(tmpl), ()
    return abt.ReadCapture(tmpl), ()


_CLAUSE_REF_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?$")


def _parse_clause_ref(raw: str) -> abt.PortRef:
    segs = raw.split(".")
    if segs[0] != "runtime" and _CLAUSE_REF_RE.match(raw):
        return abt.PortRef(segs[0], segs[1] if len(segs) == 2 else None)
    raise _SyntaxFail(f"Invalid command hole {{{raw}: ...}}", "Use `{port: ...}`.")


def _lookup_clause_type(
    ref: abt.PortRef, ports: Mapping[str, types.Type], span: diagnostics.SourceSpan | None
) -> tuple[types.Type | None, tuple[diagnostics.Diagnostic, ...]]:
    if (pt := ports.get(ref.port)) is None:
        return None, (diag_err(diagnostics.Code.E201, f"Unbound hole port {ref.port!r}", f"Declare `{ref.port}`.", span),)
    if ref.field is None:
        return pt, ()
    if isinstance(pt, types.RecordT) and ref.field in pt.fields:
        return pt.fields[ref.field], ()
    return None, (diag_err(diagnostics.Code.E203, f"Unknown field {ref.field!r} on {pt}", "Check Record fields.", span),)


def _item_ref(ref: abt.PortRef, head: abt.PortRef, binder: str) -> abt.PortRef:
    """`ref` read inside the clause on `head`: the head's own name means the item, held by `binder`."""
    if head.field is None and ref.port == head.port:
        return abt.PortRef(binder, ref.field)
    if ref == head:
        return abt.PortRef(binder)
    return ref


def _rebind_word(word: abt.Word, head: abt.PortRef, binder: str) -> abt.Word:
    match word:
        case abt.LitWord():
            return word
        case abt.HoleWord(ref):
            return abt.HoleWord(_item_ref(ref, head, binder))
        case abt.JoinWord(parts):
            rebound_parts: list[abt.LitWord | abt.HoleWord] = []
            for part in parts:
                if isinstance(part, abt.HoleWord):
                    rebound_parts.append(abt.HoleWord(_item_ref(part.ref, head, binder)))
                else:
                    rebound_parts.append(part)
            return abt.JoinWord(tuple(rebound_parts))
        case abt.FlagWord(src, words):
            return abt.FlagWord(_item_ref(src, head, binder), tuple(_rebind_word(w, head, binder) for w in words))
        case abt.OptWord(src, inner, words):
            return abt.OptWord(_item_ref(src, head, binder), inner, tuple(_rebind_word(w, head, binder) for w in words))
        case abt.RepeatWord(src, inner, words):
            rebound = tuple(_rebind_word(w, head, binder) for w in words)
            return abt.RepeatWord(_item_ref(src, head, binder), inner, rebound)


def _fresh_binder(head: abt.PortRef, suffix: str, ports: Mapping[str, types.Type], used: set[str]) -> str:
    """A kernel name for the item of the clause on `head`, apart from every port and every other item."""
    binder = f"{head.port}_{head.field}_{suffix}" if head.field else f"{head.port}_{suffix}"
    while binder in ports or binder in used:
        binder += "_"
    used.add(binder)
    return binder


def _parse_cmd_words(
    text: str,
    ports: Mapping[str, types.Type],
    used_binders: set[str],
    span: diagnostics.SourceSpan | None,
) -> tuple[tuple[abt.Word, ...] | None, tuple[diagnostics.Diagnostic, ...]]:
    words: list[abt.Word] = []
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        if text[i] == "{" and text[i:i + 2] != "{{" and (clause := _find_clause(text, i)) is not None:
            head_s, body, i = clause
            head = _parse_clause_ref(head_s)
            st, ld = _lookup_clause_type(head, ports, span)
            if ld or st is None:
                return None, ld
            if not body.strip():
                return None, (
                    diag_err(
                        diagnostics.Code.E102,
                        f"Empty command clause `{{{head_s}: }}`",
                        "Provide at least one argument inside `{port: ...}`.",
                        span,
                    ),
                )
            is_opt_bool = types.is_opt(st) and isinstance(st.arms["Some"], types.BoolT)
            if isinstance(st, types.BoolT) or is_opt_bool:
                sub, sd = _parse_cmd_words(body, ports, used_binders, span)
                if sd or sub is None:
                    return None, sd
                words.append(abt.FlagWord(head, sub))
                continue
            if types.is_opt(st):
                item_t = st.arms["Some"]
                suffix = "value"
            elif isinstance(st, types.ListT):
                item_t = st.elem
                suffix = "item"
            else:
                return None, (
                    diag_err(
                        diagnostics.Code.E203,
                        f"`{{{head_s}: ...}}` requires Bool, Opt or List, got {st}",
                        "Use `{port}` for a plain value.",
                        span,
                    ),
                )
            binder = _fresh_binder(head, suffix, ports, used_binders)
            sub_ports = dict(ports) | {head.port: item_t} if head.field is None else ports
            sub, sd = _parse_cmd_words(body, sub_ports, used_binders, span)
            if sd or sub is None:
                return None, sd
            rebound = tuple(_rebind_word(w, head, binder) for w in sub)
            if suffix == "value":
                words.append(abt.OptWord(head, binder, rebound))
            else:
                words.append(abt.RepeatWord(head, binder, rebound))
            continue
        parts, i = _scan_atoms(text, i, stop_ws=True)
        as_words = tuple(abt.LitWord(p) if isinstance(p, str) else abt.HoleWord(p) for p in parts)
        words.append(as_words[0] if len(as_words) == 1 else abt.JoinWord(as_words))
    return tuple(words), ()


def parse_cmd_template(
    text: str,
    ports: Mapping[str, types.Type],
    span: diagnostics.SourceSpan | None = None,
) -> tuple[tuple[abt.Word, ...] | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse a 0.2.0 `cmd_tpl` into Kernel `abt.Word`s; inside `{p: ...}` on an Opt or List, `p` is its value."""
    try:
        return _parse_cmd_words(text, ports, set(), span)
    except _SyntaxFail as exc:
        return None, (diag_err(diagnostics.Code.E102, exc.msg, exc.fix, span),)


_TOLERATE_RANGE_RE = re.compile(r"^([1-9][0-9]*)-([1-9][0-9]*)$")


def _parse_tolerate_item(item: Any, out: set[int]) -> str | None:
    match item:
        case bool():
            return f"Invalid exit code {item!r}"
        case int() if 1 <= item <= 255:
            out.add(item)
            return None
        case int():
            return f"Exit code {item} must be in 1..255"
        case str() if item == "any":
            out.update(conventions.TOLERATE_ANY_CODES)
            return None
        case str():
            m = _TOLERATE_RANGE_RE.match(item)
            if m is None:
                return f"Invalid tolerate exit-code spec {item!r}"
            lo = int(m.group(1))
            hi = int(m.group(2))
            if lo > hi or hi > 255:
                return f"Invalid exit-code range {item!r} (expected 1 <= lo <= hi <= 255)"
            out.update(range(lo, hi + 1))
            return None
        case _:
            return f"Invalid tolerate exit-code entry {item!r}"


def parse_tolerate_codes(
    raw: Any, span: diagnostics.SourceSpan | None = None
) -> tuple[frozenset[int] | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse `on_failure.tolerate` (`"any"`, `"lo-hi"`, or list of ints/ranges) into a non-empty `1..255` set."""
    items: list[Any]
    match raw:
        case str():
            items = [raw]
        case list() | tuple() | range():
            items = list(raw)
        case _:
            return None, (
                diag_err(
                    diagnostics.Code.E102,
                    f"Invalid `tolerate` specification {raw!r}",
                    "Use `tolerate`, `'any'`, `'1-125'`, or a list of exit codes/ranges in 1..255.",
                    span,
                ),
            )
    if not items:
        return None, (
            diag_err(
                diagnostics.Code.E102,
                "`tolerate` requires at least one exit code",
                "Pass e.g. `[1, 2]`, `'1-125'`, or `'any'`.",
                span,
            ),
        )
    codes: set[int] = set()
    for item in items:
        err = _parse_tolerate_item(item, codes)
        if err is not None:
            return None, (
                diag_err(
                    diagnostics.Code.E102,
                    err,
                    "Use integers in 1..255, `'lo-hi'` ranges, or `'any'`.",
                    span,
                ),
            )
    return frozenset(codes), ()


def format_tolerate_codes(codes: frozenset[int]) -> Any:
    """Format a `TolerateExpr` exit-code set into canonical compact `.wic` `on_failure` syntax."""
    if codes == frozenset({1}):
        return "tolerate"
    if codes == conventions.TOLERATE_ANY_CODES:
        return {"tolerate": "any"}
    runs = conventions.tolerate_code_runs(codes)
    if len(runs) == 1 and runs[0][1] - runs[0][0] >= 2:
        return {"tolerate": f"{runs[0][0]}-{runs[0][1]}"}
    items: list[int | str] = []
    for lo, hi in runs:
        if hi - lo >= 2:
            items.append(f"{lo}-{hi}")
        else:
            items.extend(range(lo, hi + 1))
    return {"tolerate": items}
