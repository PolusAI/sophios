"""Standalone stdlib-only runtime shim embedded into lowered Python `CodeTask` scripts."""
from __future__ import annotations

from collections.abc import Sequence
import dataclasses
import enum
import importlib
import json
import os
from pathlib import Path
import shutil
import sys
import sysconfig
import types
import typing
from typing import Any


def _coerce_float(val: Any, shape: Any) -> Any:
    """Coerce whole-number JSON ints back to `float` at Kernel `FloatT` positions."""
    if shape is None or val is None:
        return val
    if shape == "f":
        return float(val) if isinstance(val, int) and not isinstance(val, bool) else val
    if isinstance(shape, list):
        tag, inner = shape
        if tag == "o":
            return _coerce_float(val, inner)
        if tag == "l" and isinstance(val, list):
            return [_coerce_float(x, inner) for x in val]
        if tag == "m" and isinstance(val, dict):
            return {k: _coerce_float(v, inner) for k, v in val.items()}
    if isinstance(shape, dict) and isinstance(val, dict):
        return {k: _coerce_float(v, shape.get(k)) for k, v in val.items()}
    return val


def _from_data(val: Any, ann: Any) -> Any:
    """Reconstruct Python Enum/dataclass/NamedTuple values from JSON data using `ann`."""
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
        if (
            issubclass(ann, tuple)
            and isinstance(val, dict)
            and isinstance(nt_fields := getattr(ann, "_fields", None), tuple)
        ):
            hints = typing.get_type_hints(ann, include_extras=True)
            return ann(**{fn: _from_data(val[fn], hints.get(fn)) for fn in nt_fields})
    return val


def _to_data(val: Any) -> Any:
    """Convert Python dataclass/NamedTuple/Enum output values to JSON-serializable data."""
    if dataclasses.is_dataclass(val) and not isinstance(val, type):
        return {f.name: _to_data(getattr(val, f.name)) for f in dataclasses.fields(val)}
    if isinstance(val, tuple) and isinstance(nt_fields := getattr(val, "_fields", None), tuple):
        return {fn: _to_data(getattr(val, fn)) for fn in nt_fields}
    if isinstance(val, enum.Enum):
        return val.name
    if hasattr(val, "_enum_label"):
        return val._enum_label
    if isinstance(val, dict):
        return {k: _to_data(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_to_data(v) for v in val]
    return val


def _place_path(val: str | os.PathLike[str], out_dir: Path) -> None:
    """Place a task output file or directory under `out_dir` without mutating external inputs."""
    orig = Path(val)
    src = orig.resolve()
    if not src.exists():
        raise FileNotFoundError(f"Task output path does not exist: {src}")
    name = orig.name or src.name
    if name.startswith("."):
        raise ValueError(f"Task output basename cannot start with '.': {name!r}")
    out_abs = out_dir.resolve()
    if src.is_dir() and out_abs.is_relative_to(src):
        raise ValueError(f"Task output directory cannot contain Sophios output folder {out_abs}: {src}")
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / name
    if dst.exists() or dst.is_symlink():
        if dst.resolve() == src:
            return
        raise ValueError(f"Duplicate output basename in {out_dir}: {name}")
    if src.is_dir():
        shutil.copytree(src, dst, symlinks=True)
        return
    task_dir = Path.cwd().resolve()
    if src.is_relative_to(task_dir) and src.stat().st_nlink == 1:
        try:
            os.link(src, dst)
            return
        except OSError:
            pass
    shutil.copy2(src, dst)


def _run(
    fn_ref: str,
    in_spec: Sequence[tuple[str, str, bool, Any]],
    out_spec: Sequence[tuple[str, str, bool]],
    sys_paths: Sequence[str] = (),
    argv: Sequence[str] | None = None,
) -> None:
    """Load `fn_ref`, decode staged inputs and path args, invoke it, and place outputs under `_sophios_out`."""
    if sys_paths:
        site_dirs = {
            os.path.realpath(p)
            for key in ("purelib", "platlib")
            if (p := sysconfig.get_path(key))
        }
        insert_at = next(
            (i for i, p in enumerate(sys.path) if os.path.realpath(p) in site_dirs),
            len(sys.path),
        )
        for path_entry in reversed(sys_paths):
            if path_entry and path_entry not in sys.path:
                sys.path.insert(insert_at, path_entry)
    args = sys.argv[1:] if argv is None else argv
    path_args: dict[str, Path] = {}
    list_args: dict[str, list[Path]] = {}
    present_opt_lists: set[str] = set()
    it = iter(args)
    for flag in it:
        if flag == "--p":
            k = next(it)
            path_args[k] = Path(next(it))
        elif flag == "--l":
            k = next(it)
            list_args.setdefault(k, []).append(Path(next(it)))
        elif flag == "--op":
            present_opt_lists.add(next(it))

    mod_name, _, attr = fn_ref.rpartition(".")
    obj = getattr(importlib.import_module(mod_name), attr)
    fn = getattr(obj, "_fn", obj)
    hints = typing.get_type_hints(fn, include_extras=True)

    kwargs: dict[str, Any] = {}
    for name, kind, is_str, fshape in in_spec:
        if kind == "data":
            raw = Path("_sophios_in", name).read_bytes().decode("utf-8")
            val = raw if is_str else _coerce_float(json.loads(raw), fshape)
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
    if not out_spec:
        return

    out_names = [name for name, _, _ in out_spec]
    if (
        dataclasses.is_dataclass(ret)
        and not isinstance(ret, type)
        and [f.name for f in dataclasses.fields(ret)] == out_names
    ):
        out_vals = {name: getattr(ret, name) for name in out_names}
    elif (
        isinstance(ret, tuple)
        and isinstance(nt_fields := getattr(ret, "_fields", None), tuple)
        and list(nt_fields) == out_names
    ):
        out_vals = {name: getattr(ret, name) for name in out_names}
    elif len(out_spec) == 1:
        out_vals = {out_names[0]: ret}
    else:
        raise TypeError(f"Expected dataclass/NamedTuple with fields {out_names}, got {type(ret).__name__}")

    out_root = Path("_sophios_out")
    out_root.mkdir(parents=True, exist_ok=True)
    for name, kind, is_str in out_spec:
        val = out_vals[name]
        if kind == "data":
            text = val if is_str else json.dumps(_to_data(val), allow_nan=False)
            (out_root / name).write_bytes(text.encode("utf-8"))
        elif kind == "path":
            _place_path(val, out_root / name)
        elif kind == "opt_path":
            if val is not None:
                _place_path(val, out_root / name)
        elif kind == "list_path":
            for idx, item in enumerate(val):
                _place_path(item, out_root / name / f"{idx:06d}")
