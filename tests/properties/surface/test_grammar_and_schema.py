"""Property tests for 0.2.0 micro-grammars, predicate evaluation, and Draft-07 JSON Schema parity."""
from __future__ import annotations

from hypothesis import given, strategies as st
import jsonschema
import pytest

from core.budgets import budget
from properties.kernel.gen import st_type
from sophios import diagnostics
from sophios.kernel import abt, dynamics, statics, types
from sophios.surface import schema, syntax, wic

FAST = budget(150)
_IDENT = st.from_regex(r"[a-z][a-z0-9_]{1,8}", fullmatch=True).filter(lambda s: s not in syntax.RESERVED_IDENTS)
_SCHEMA_VALIDATOR = jsonschema.Draft7Validator(schema.generate_schema_0_2_0())


@pytest.mark.fast
@FAST
@given(t1=st_type(max_depth=2), t2=st_type(max_depth=1))
def test_surface_type_algebra(t1: types.Type, t2: types.Type) -> None:
    """Surface types satisfy parse(format(t)) == t and union commutativity/collision laws."""
    parsed, pdiags = syntax.parse_type_expr(wic.format_type(t1))
    assert pdiags == () and parsed == t1
    assert syntax.parse_type_expr("Record(from: Enum(None, Fast), seq: File(bio/2bit))")[1] == ()
    utf8_t = types.FileT(companions=frozenset({"café", "μm"}))
    assert syntax.parse_type_expr(wic.format_type(utf8_t)) == (utf8_t, ())
    nested_u, nested_d = syntax.parse_type_expr("Opt(Int | String)")
    expected_nested = types.opt_t(types.SumT({"Int": types.INT, "String": types.STRING}))
    assert nested_d == () and nested_u == expected_nested
    assert wic.format_type(expected_nested) == "Opt(Int | String)"

    u12, d12 = syntax.parse_type_expr(f"{wic.format_type(t1)} | {wic.format_type(t2)}")
    u21, d21 = syntax.parse_type_expr(f"{wic.format_type(t2)} | {wic.format_type(t1)}")
    if syntax.union_label(t1) == syntax.union_label(t2):
        assert d12 and d12[0].code is diagnostics.Code.E102
    else:
        assert not d12 and not d21 and u12 is not None and u12 == u21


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
    del b, c
    mode_t = types.enum_t("None", "Fast")
    t_env: dict[str, types.Type] = {"in": types.INT, "flag": types.BOOL, "mode": mode_t, "s": types.STRING}
    pred, pdiags = syntax.parse_pred(f"in <= {a} or not flag and mode == .None", t_env)
    assert pdiags == () and pred is not None
    v_env: dict[str, abt.Val] = {
        "in": abt.IntVal(x),
        "flag": abt.BoolVal(flag),
        "mode": abt.InjVal("None" if is_fast else "Fast", abt.UNIT_VAL),
        "s": abt.StringVal("hi"),
    }
    expected_b = (x <= a) or ((not flag) and is_fast)
    assert dynamics.evaluate_pred(v_env, pred) == dynamics.Ok(abt.BoolVal(expected_b))
    assert syntax.parse_pred("-5") == (abt.PLit(abt.IntVal(-5)), ())
    assert syntax.parse_pred("-3.14") == (abt.PLit(abt.FloatVal(-3.14)), ())
    assert syntax.parse_pred("-y > 0.5")[1][0].code is diagnostics.Code.E102
    assert syntax.parse_pred("in + 1 == 2")[1][0].code is diagnostics.Code.E102
    _, s_errs = statics.check_pred(t_env, abt.PCmp("<", abt.PVar("s"), abt.PLit(abt.StringVal("z"))))
    assert s_errs
    assert syntax.parse_pred("x > 1e-5", {"x": types.FLOAT}) == (
        abt.PCmp(">", abt.PVar("x"), abt.PLit(abt.FloatVal(1e-5))),
        (),
    )
    assert syntax.parse_pred(syntax.format_quoted("café μm")) == (abt.PLit(abt.StringVal("café μm")), ())

    expected_words = (
        abt.LitWord("tool"),
        abt.JoinWord((abt.HoleWord(abt.PortRef(port)), abt.LitWord(":"), abt.HoleWord(abt.PortRef(port)))),
        abt.FlagWord(abt.PortRef(port), (abt.LitWord("--msg"), abt.LitWord("a } b"))),
        abt.LitWord("hello world"),
        abt.LitWord(""),
        abt.LitWord("{x}"),
        abt.LitWord("{lit}"),
    )
    cmd = f'tool {{{port}}}:{{{port}}} {{{port}: --msg "a }} b"}} "hello world" "" "{{x}}" {{{{lit}}}}'
    assert syntax.parse_cmd_template(cmd, {port: types.BOOL}) == (expected_words, ())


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
    """Draft-07 schema and Stage-1 `parse_wic` agree on valid and invalid tools and workflows."""
    tool: dict[str, object] = {
        "tool": name, "container": "alpine:3.20", "needs": {"cores": cores, "memory": f"{mem_gib} GiB"},
        "env": {"LC_ALL": "C"},
        "inputs": {"reads": "File(bio/fastq)"}, "outputs": {"report": 'File(report/html) = glob("*.html")'},
        "stage": [{"input": "reads", "as": "in.fq"}, {"text": "{reads}", "as": "meta.txt"}],
        body_kind: {"interp": "bash", "body": "echo \"$LC_ALL\""} if body_kind == "script" else "echo {reads}",
    }
    wf_doc: dict[str, object] = {"workflow": name, "inputs": {"x": "Int"}, "outputs": {"y": 1}}
    assert all(_SCHEMA_VALIDATOR.is_valid(d) and wic.parse_wic(syntax.dump_yaml(d))[1] == () for d in (tool, wf_doc))
    bad_steps: tuple[dict[str, object], ...] = (
        {"run": "t", "out": [name]},
        {"run": "t", "each": "xs"},
        {"run": "t", "each": {}},
        {"run": "t", "each": {"x-y": 1}},
        {"match": {"on": "m", "cases": {"A": {"run": "t", "in": {}}}}},
        {"choose": [{"when": "x", "run": "t", "in": {}}, {"else": 1}]},
        {"match": [1]},
        {"choose": [1]},
        {"choose": []},
        {"choose": {"branches": None, "default": 1}},
        {"zip": ["a", "b"]},
    )
    bads = (
        tool | {bogus_key: 1}, tool | {"todo": "x"}, {"tool": name}, tool | {"tool": f"{name}!"},
        tool | {"interp": ["bash"]},
        tool | {"needs": {"cores": cores, "env": {"A": "1"}}},
        tool | {"stage": [{"name": "a.txt", "text": "x"}]},
        tool | {"stage": [{"input": "reads"}]},
        wf_doc | {bogus_key: 1}, wf_doc | {"todo": "x"}, wf_doc | {"workflow": f"{name}!"},
        *(wf_doc | {"steps": {"s": s}} for s in bad_steps),
    )
    assert all(
        not _SCHEMA_VALIDATOR.is_valid(b) and wic.parse_wic(syntax.dump_yaml(b))[1][0].code is diagnostics.Code.E102
        for b in bads
    )
