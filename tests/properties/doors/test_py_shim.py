"""Property and invariant tests for the standalone `CodeTask` Python shim (`sophios.doors._py_shim`)."""
from dataclasses import dataclass
import enum
import json
import os
from pathlib import Path
from typing import Any

from hypothesis import given, strategies as st
import pytest

from core.budgets import budget
from sophios.doors import _py_shim
from sophios.doors.protocols import _float_shape
from sophios.kernel import types


class _Mode(enum.Enum):
    Fast = "fast"
    Slow = "slow"


@dataclass
class _Cfg:
    scale: float
    tags: list[str]


def _strip_whole_floats(val: Any) -> Any:
    """Simulate CWL/JSON numeric serialization turning whole floats like `2.0` into JSON ints `2`."""
    if isinstance(val, float) and val.is_integer():
        return int(val)
    if isinstance(val, list):
        return [_strip_whole_floats(x) for x in val]
    if isinstance(val, dict):
        return {k: _strip_whole_floats(v) for k, v in val.items()}
    return val


def _assert_types_match(got: Any, want: Any) -> None:
    assert type(got) is type(want)
    if isinstance(want, list):
        assert len(got) == len(want)
        for g, w in zip(got, want):
            _assert_types_match(g, w)
    elif isinstance(want, dict):
        assert set(got) == set(want)
        for k in want:
            _assert_types_match(got[k], want[k])
    elif isinstance(want, _Cfg):
        _assert_types_match(got.scale, want.scale)
        _assert_types_match(got.tags, want.tags)
    else:
        assert got == want


_SHIM_FLOATS = st.one_of(
    st.integers(-100, 100).map(float),
    st.floats(allow_nan=False, allow_infinity=False, width=32),
)
_SHIM_CASES = st.one_of(
    st.tuples(st.just(types.FLOAT), st.just(float), _SHIM_FLOATS),
    st.tuples(st.just(types.INT), st.just(int), st.integers(-1000, 1000)),
    st.tuples(st.just(types.BOOL), st.just(bool), st.booleans()),
    st.tuples(st.just(types.STRING), st.just(str), st.text("ab\r\n", max_size=8)),
    st.tuples(st.just(types.enum_t("Fast", "Slow")), st.just(_Mode), st.sampled_from(list(_Mode))),
    st.tuples(
        st.just(types.RecordT({"scale": types.FLOAT, "tags": types.ListT(types.STRING)})),
        st.just(_Cfg),
        st.builds(_Cfg, scale=_SHIM_FLOATS, tags=st.lists(st.text("ab", max_size=4), max_size=3)),
    ),
    st.tuples(st.just(types.ListT(types.FLOAT)), st.just(list[float]), st.lists(_SHIM_FLOATS, max_size=4)),
    st.tuples(
        st.just(types.MapT(types.FLOAT)),
        st.just(dict[str, float]),
        st.dictionaries(st.text("abc", min_size=1, max_size=3), _SHIM_FLOATS, max_size=3),
    ),
    st.tuples(st.just(types.opt_t(types.FLOAT)), st.just(float | None), st.none() | _SHIM_FLOATS),
)


@pytest.mark.fast
@budget(40)
@given(_SHIM_CASES)
def test_py_shim_data_roundtrip_property(case: tuple[types.Type, Any, Any]) -> None:
    """`_py_shim` round-trips JSON data (including whole floats) identically for hinted and unhinted tasks."""
    ktype, ann, val = case
    wire = _py_shim._to_data(val)
    cwl_json = json.loads(json.dumps(_strip_whole_floats(wire), allow_nan=False))
    coerced = _py_shim._coerce_float(cwl_json, _float_shape(ktype))
    _assert_types_match(coerced, wire)
    _assert_types_match(_py_shim._from_data(coerced, ann), val)


@pytest.mark.fast
def test_py_shim_place_path_invariants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`_place_path` isolates external/hard-linked inputs, preserves symlinks, and refuses dotfiles/self-dirs."""
    ext_file = tmp_path / "ext.txt"
    ext_file.write_text("orig", encoding="utf-8")
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    monkeypatch.chdir(task_dir)

    local_f = Path("local.txt")
    local_f.write_text("loc", encoding="utf-8")
    _py_shim._place_path(local_f, Path("_sophios_out/loc"))
    assert Path("_sophios_out/loc/local.txt").read_text(encoding="utf-8") == "loc"

    ext_link = Path("staged.txt")
    try:
        ext_link.symlink_to(ext_file)
    except OSError:
        pass
    else:
        _py_shim._place_path(ext_link, Path("_sophios_out/ext"))
        assert os.stat(Path("_sophios_out/ext/staged.txt")).st_ino != os.stat(ext_file).st_ino

    hl_in = Path("hardlinked.txt")
    os.link(ext_file, hl_in)
    _py_shim._place_path(hl_in, Path("_sophios_out/hl"))
    assert os.stat(Path("_sophios_out/hl/hardlinked.txt")).st_ino != os.stat(ext_file).st_ino

    sym = Path("latest.txt")
    try:
        sym.symlink_to(local_f)
    except OSError:
        pass
    else:
        _py_shim._place_path(sym, Path("_sophios_out/sym"))
        assert Path("_sophios_out/sym/latest.txt").is_file()

    sub = Path("sub_dir")
    sub.mkdir()
    (sub / "a.txt").write_text("a", encoding="utf-8")
    _py_shim._place_path(sub, Path("_sophios_out/dir"))
    assert Path("_sophios_out/dir/sub_dir/a.txt").read_text(encoding="utf-8") == "a"

    dot = Path(".hidden")
    dot.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="basename"):
        _py_shim._place_path(dot, Path("_sophios_out/dot"))
    with pytest.raises(ValueError, match="output folder"):
        _py_shim._place_path(Path("."), Path("_sophios_out/self"))
    with pytest.raises(FileNotFoundError):
        _py_shim._place_path(Path("missing.txt"), Path("_sophios_out/miss"))
    other = Path("dup_src")
    other.mkdir()
    (other / "local.txt").write_text("dup", encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate"):
        _py_shim._place_path(other / "local.txt", Path("_sophios_out/loc"))
