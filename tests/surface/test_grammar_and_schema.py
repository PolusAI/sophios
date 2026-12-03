"""Property tests for 0.2.0 micro-grammars, predicate evaluation, and Draft-07 JSON Schema parity."""
from __future__ import annotations

from hypothesis import given, strategies as st
import jsonschema
import pytest

from core.budgets import budget
from kernel.gen import st_type
from sophios import diagnostics
from sophios.kernel import abt, dynamics, types
from sophios.surface import schema, syntax, wic

FAST = budget(150)
_IDENT = st.from_regex(r"[a-z][a-z0-9_]{1,8}", fullmatch=True).filter(lambda s: s not in syntax.RESERVED_IDENTS)
_SCHEMA_VALIDATOR = jsonschema.Draft7Validator(schema.generate_schema_0_2_0())


@pytest.mark.fast
@FAST
@given(typ=st_type(max_depth=2))
def test_type_expr_format_parse_roundtrip(typ: types.Type) -> None:
    """Every Kernel Type (plus digit-prefixed formats and Python keywords) round-trips cleanly."""
    parsed, pdiags = syntax.parse_type_expr(wic.format_type(typ))
    assert pdiags == () and parsed is not None
    assert syntax.lower_surface_type(parsed) == (typ, ())
    assert syntax.parse_type_expr("Record(from: Enum(None, Fast), seq: File(bio/2bit))")[1] == ()


@pytest.mark.fast
@FAST
@given(t1=st_type(max_depth=1), t2=st_type(max_depth=1))
def test_surface_union_commutativity_and_collision(t1: types.Type, t2: types.Type) -> None:
    """Surface `t1 | t2` is order-independent when constructors differ, and E102 when they collide."""
    u12, d12 = syntax.parse_type_expr(f"{wic.format_type(t1)} | {wic.format_type(t2)}")
    u21, d21 = syntax.parse_type_expr(f"{wic.format_type(t2)} | {wic.format_type(t1)}")
    if syntax.union_label(t1) == syntax.union_label(t2):
        assert d12 and d12[0].code is diagnostics.Code.E102
    else:
        assert not d12 and not d21 and u12 is not None and u21 is not None
        assert syntax.lower_surface_type(u12)[0] == syntax.lower_surface_type(u21)[0]


@pytest.mark.fast
@FAST
@given(
    n=st.integers(1, 500),
    byte_unit=st.sampled_from(("B", "KB", "MB", "GB", "TB", "KiB", "MiB", "GiB", "TiB")),
    time_unit=st.sampled_from(("s", "m", "h", "d")),
)
def test_quantity_si_iec_and_time_oracles(n: int, byte_unit: str, time_unit: str) -> None:
    """Quantity parser separates SI (10^3n) from IEC (2^10n) byte units and exact time units."""
    si_iec = {
        "B": 1, "KB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12,
        "KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "TiB": 2**40,
    }
    time_m = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    assert syntax.parse_quantity(f"{n} {byte_unit}", "bytes") == (n * si_iec[byte_unit], ())
    assert syntax.parse_quantity(f"{n} {time_unit}", "time") == (n * time_m[time_unit], ())
    assert syntax.parse_quantity(f"{n} {time_unit}", "bytes")[1][0].code is diagnostics.Code.E102


@pytest.mark.fast
@FAST
@given(
    x=st.integers(-20, 20),
    a=st.integers(-10, 10),
    b=st.integers(-10, 10),
    c=st.integers(1, 10),
    flag=st.booleans(),
    is_fast=st.booleans(),
    port=_IDENT,
)
def test_pred_eval_and_cmd_template_oracles(
    x: int, a: int, b: int, c: int, flag: bool, is_fast: bool, port: str
) -> None:
    """Parsed predicates agree with Python evaluation across precedence levels; cmd_tpl matches exact Words."""
    mode_t = types.enum_t("Fast", "Accurate")
    t_env: dict[str, types.Type] = {"x": types.INT, "flag": types.BOOL, "mode": mode_t}
    pred, pdiags = syntax.parse_pred(f"x-1 == {a}+{b}*{c}%3 or not flag and mode == .Fast", t_env)
    assert pdiags == () and pred is not None
    v_env: dict[str, abt.Val] = {
        "x": abt.IntVal(x),
        "flag": abt.BoolVal(flag),
        "mode": abt.InjVal("Fast" if is_fast else "Accurate", abt.UNIT_VAL),
    }
    expected_b = (x - 1 == a + (b * c) % 3) or ((not flag) and is_fast)
    assert dynamics.evaluate_pred(v_env, pred) == dynamics.Ok(abt.BoolVal(expected_b))

    expected_words = (
        abt.LitWord("tool"),
        abt.JoinWord((abt.LitWord("--out="), abt.HoleWord(abt.PortRef(port)), abt.LitWord(".bam"))),
        abt.OptFlagWord(port, (abt.LitWord("-i"), abt.HoleWord(abt.PortRef(port)))),
        abt.LitWord("{lit}"),
    )
    assert syntax.parse_cmd_template(
        f"tool --out={{{port}}}.bam {{{port}: -i {{{port}}}}} {{{{lit}}}}") == (expected_words, ())


@pytest.mark.fast
@FAST
@given(
    name=_IDENT,
    cores=st.integers(1, 32),
    mem_gib=st.integers(1, 64),
    body_kind=st.sampled_from(("command", "entrypoint", "script")),
    bogus_key=st.from_regex(r"bogus_[a-z]{1,6}", fullmatch=True),
)
def test_schema_and_parser_parity_property(
    name: str, cores: int, mem_gib: int, body_kind: str, bogus_key: str
) -> None:
    """Draft-07 schema and Stage-1 `parse_wic` agree on generated valid tools and reject unknown keys."""
    tool: dict[str, object] = {
        "tool": name,
        "container": "alpine:3.20",
        "needs": {"cores": cores, "memory": f"{mem_gib} GiB"},
        "inputs": {"reads": "File(bio/fastq)"},
        "outputs": {"report": 'File(report/html) from "*.html"'},
        body_kind: "echo {reads}",
    }
    assert _SCHEMA_VALIDATOR.is_valid(tool) and wic.parse_wic(syntax.dump_yaml(tool))[1] == ()
    bad = tool | {bogus_key: 1}
    assert not _SCHEMA_VALIDATOR.is_valid(bad)
    assert wic.parse_wic(syntax.dump_yaml(bad))[1][0].code is diagnostics.Code.E102
