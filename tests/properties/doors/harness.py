"""Shared one-way door conformance, codec-law, and local POSIX oracle harness."""
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import glob as pyglob
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
from typing import Any

from sophios import diagnostics, driver
from sophios.doors.cwl import CWL_MAX_SAFE_INT, CwlBackdoor, CwlIntOverflowError, decode_cwl, encode_cwl
from sophios.doors import protocols as door_protocols
from sophios.doors.protocols import (
    Backdoor,
    Lowered,
    Refused,
    TargetReport,
    scan_dir_entries,
    validate_read_capture,
)
from sophios.kernel import abt, dynamics, statics, types

__all__ = [
    "ArgsExec",
    "CWL_ADAPTER",
    "DOORS_FIXTURES",
    "HAS_CWLTOOL",
    "LocalOracleExec",
    "TargetAdapter",
    "assert_codec_laws",
    "assert_no_proprietary_keys",
    "assert_one_way_conformance",
    "assert_stage3_totality",
    "checkouts_root",
    "dir_val",
    "file_val",
    "materialize_val",
    "run_cwltool",
    "validate_cwl",
]

DOORS_FIXTURES = Path(__file__).resolve().parent / "fixtures"
HAS_CWLTOOL = sys.platform != "win32" and shutil.which("cwltool") is not None
_STAGE3_CODES = frozenset({diagnostics.Code.E301, diagnostics.Code.E302, diagnostics.Code.E303})


def checkouts_root() -> Path:
    """Locate the parent directory holding sibling checkouts (`image-workflows`, `mm-workflows`)."""
    here = Path(__file__).resolve()
    for anc in here.parents:
        if (anc / "image-workflows").is_dir() or (anc / "mm-workflows").is_dir():
            return anc
    return here.parents[4]


def assert_no_proprietary_keys(files: Mapping[str, str]) -> None:
    """Assert emitted target files contain zero proprietary `sophios:` keys."""
    for rel, text in files.items():
        assert "sophios:" not in text, f"Proprietary sophios: key leaked into {rel}"


def validate_cwl(cwl_path: Path) -> None:
    """Run `cwltool --validate` when available on POSIX."""
    if not HAS_CWLTOOL:
        return
    proc = subprocess.run(["cwltool", "--validate", str(cwl_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"cwltool --validate failed on {cwl_path}:\n{proc.stdout}\n{proc.stderr}"


def run_cwltool(cwl_path: Path, job: Mapping[str, Any] | Path, tmp_dir: Path) -> tuple[int, Mapping[str, Any] | None, str]:
    """Execute `cwltool --no-container` and return `(returncode, parsed_json_or_none, combined_logs)`."""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    if isinstance(job, Path):
        job_path = job  # Keep relative File inputs anchored beside the original job.
    else:
        job_path = tmp_dir / "job.json"
        job_path.write_text(json.dumps(dict(job)), encoding="utf-8")
    out_dir = tmp_dir / "out"
    out_dir.mkdir(exist_ok=True)
    proc = subprocess.run(
        ["cwltool", "--no-container", "--quiet", "--outdir", str(out_dir), str(cwl_path), str(job_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    logs = f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    if proc.returncode != 0:
        return proc.returncode, None, logs
    return 0, dict(json.loads(proc.stdout)), logs


def file_val(
    path: Path,
    fmt: str | None = None,
    enc: types.Encoding | None = None,
    companions: frozenset[str] = frozenset(),
) -> abt.FileVal:
    """Build a canonical FileVal with real SHA-256 (and optional companions) from a host file."""
    comps = tuple((sfx, file_val(path.parent / f"{path.name}{sfx}")) for sfx in sorted(companions))
    return abt.FileVal(str(path), path.name, hashlib.sha256(path.read_bytes()).hexdigest(), fmt, enc, comps)


def dir_val(path: Path, fmt: str | None = None) -> abt.DirVal:
    """Build a canonical DirVal with sorted relative POSIX entries from a host directory."""
    return abt.DirVal(str(path), scan_dir_entries(path), fmt)


def materialize_val(val: abt.Val, root: Path, counter: list[int] | None = None) -> abt.Val:
    """Materialize synthetic `FileVal`/`DirVal` leaves from `kernel.gen.st_val` onto disk with real SHA-256."""
    seq = counter if counter is not None else [0]
    match val:
        case abt.FileVal(_, basename, tag, fmt, enc, comps):
            seq[0] += 1
            slot = root / f"mat_{seq[0]}"
            slot.mkdir(parents=True, exist_ok=True)
            bname = basename or "item.dat"
            fpath = slot / bname
            fpath.write_bytes((tag or bname).encode("utf-8"))
            real_comps: list[tuple[str, abt.FileVal]] = []
            for sfx, cf in comps:
                cpath = slot / f"{bname}{sfx}"
                cpath.write_bytes((cf.sha256 or cf.basename).encode("utf-8"))
                real_comps.append((sfx, file_val(cpath, cf.fmt, cf.enc)))
            return abt.FileVal(
                str(fpath), bname, hashlib.sha256(fpath.read_bytes()).hexdigest(), fmt, enc, tuple(real_comps)
            )
        case abt.DirVal(loc, entries, fmt):
            seq[0] += 1
            dname = PurePosixPath(loc.rstrip("/")).name or "dir"
            dpath = root / f"mat_{seq[0]}" / dname
            dpath.mkdir(parents=True, exist_ok=True)
            for rel, digest in entries:
                target = dpath / rel
                if digest is None:
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(digest.encode("utf-8"))
            return dir_val(dpath, fmt)
        case abt.ListVal(items):
            return abt.ListVal(tuple(materialize_val(it, root, seq) for it in items))
        case abt.MapVal(items):
            return abt.MapVal({k: materialize_val(v, root, seq) for k, v in items})
        case abt.RecordVal(items):
            return abt.RecordVal({k: materialize_val(v, root, seq) for k, v in items})
        case abt.InjVal(lbl, payload):
            return abt.InjVal(lbl, materialize_val(payload, root, seq))
        case abt.DynVal(payload):
            return abt.DynVal(materialize_val(payload, root, seq))
        case _:
            return val


class ArgsExec:
    """Executor whose one output is the task name and the arguments it got, so a test can see what each run received."""

    def execute(self, step_id: str, task: abt.Task, args: Mapping[str, abt.Val]) -> dynamics.EvalResult:
        """Return the task name with its `Int` and `String` arguments and the Enum members it got."""
        del step_id
        shown: list[str] = []
        for name, val in sorted(args.items()):
            if isinstance(val, (abt.IntVal, abt.StringVal)):
                shown.append(f"{name}={val.value}")
            elif isinstance(val, abt.InjVal) and val.payload == abt.UNIT_VAL and val.label != "Null":
                shown.append(f"{name}={val.label}")
        return dynamics.Ok(abt.RecordVal(((task.outputs[0].name, abt.StringVal(f"{task.name}({','.join(shown)})")),)))


class LocalOracleExec:
    """Canonical local POSIX leaf TaskExecutor injected into `kernel.dynamics.evaluate_workflow`."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._seq = 0

    @classmethod
    def _val_str(cls, val: abt.Val, field: str | None = None) -> str:
        match val:
            case abt.InjVal("Some", payload):
                return cls._val_str(payload, field)
            case abt.InjVal("Null", _):
                return "null"
            case abt.InjVal(label, _):
                return label
            case abt.FileVal(loc, basename):
                if field == "basename":
                    return basename
                if field in ("nameroot", "nameext"):
                    p = PurePosixPath(basename)
                    return p.stem if field == "nameroot" else p.suffix
                return loc
            case abt.DirVal(loc):
                return PurePosixPath(loc.rstrip("/")).name if field == "basename" else loc
            case abt.FloatVal(fv):
                return "-0.0" if (fv == 0.0 and str(fv).startswith("-")) else str(fv)
            case abt.BoolVal(bv):
                return "true" if bv else "false"
            case abt.IntVal(v) | abt.StringVal(v):
                return str(v)
            case _:
                return ""

    def _tmpl(self, tmpl: abt.Template, env: Mapping[str, abt.Val]) -> str:
        parts: list[str] = []
        for seg in tmpl:
            if isinstance(seg, str):
                parts.append(seg)
            else:
                v = env[seg.port]
                if isinstance(v, abt.InjVal) and v.label == "Some":
                    v = v.payload
                if seg.field is not None and isinstance(v, abt.RecordVal):
                    parts.append(self._val_str(v.fields[seg.field]))
                else:
                    parts.append(self._val_str(v, seg.field))
        return "".join(parts)

    def _words(self, word: abt.Word, env: Mapping[str, abt.Val]) -> list[str]:
        match word:
            case abt.LitWord(s):
                return [s]
            case abt.HoleWord(ref):
                v = env[ref.port]
                if ref.field is not None and isinstance(v, abt.RecordVal):
                    return [self._val_str(v.fields[ref.field])]
                return [self._val_str(v, ref.field)]
            case abt.JoinWord(parts):
                return ["".join(self._words(p, env)[0] for p in parts)]
            case abt.FlagWord(src, ws):
                v = env[src.port]
                if src.field is not None and isinstance(v, abt.RecordVal):
                    v = v.fields[src.field]
                on = (isinstance(v, abt.BoolVal) and v.value) or (
                    isinstance(v, abt.InjVal)
                    and v.label == "Some"
                    and isinstance(v.payload, abt.BoolVal)
                    and v.payload.value
                )
                return [a for w in ws for a in self._words(w, env)] if on else []
            case abt.OptWord(src, binder, ws):
                v = env[src.port]
                if src.field is not None and isinstance(v, abt.RecordVal):
                    v = v.fields[src.field]
                if isinstance(v, abt.InjVal) and v.label == "Some":
                    return [a for w in ws for a in self._words(w, dict(env) | {binder: v.payload})]
                return []
            case abt.RepeatWord(src, binder, ws):
                lv = env[src.port]
                if src.field is not None and isinstance(lv, abt.RecordVal):
                    lv = lv.fields[src.field]
                assert isinstance(lv, abt.ListVal)
                return [a for it in lv.items for w in ws for a in self._words(w, dict(env) | {binder: it})]
            case _:
                raise AssertionError(word)

    def execute(self, step_id: str, task: abt.Task, args: Mapping[str, abt.Val]) -> dynamics.EvalResult:
        """Execute one leaf ExecTask or ScriptTask in an isolated temp dir with exact Kernel capture rules."""
        self._seq += 1
        wd = self._root / f"ora_{self._seq}"
        wd.mkdir(parents=True, exist_ok=True)
        match task:
            case abt.CodeTask():
                task = door_protocols.lower_code_task(task)
            case abt.ExecTask() | abt.ScriptTask():
                pass
            case _:
                return dynamics.Fail(dynamics.EvalError("OPAQUE_ORACLE_UNSUPPORTED"))
        cores_v = abt.IntVal(task.needs.cores if task.needs.cores is not None else 1)
        mem_mib = math.ceil(task.needs.memory_bytes / (1024 * 1024)) if task.needs.memory_bytes is not None else 1024
        local_env = {"runtime": abt.RecordVal({"cores": cores_v, "memory": abt.IntVal(mem_mib)})} | dict(args)
        port_types = {p.name: p.typ for p in task.inputs}
        for st in task.stage:
            match st:
                case abt.StageInput(port, as_name):
                    cur = local_env[port]
                    tgt_rel = self._tmpl(as_name, local_env)
                    dst = wd / tgt_rel
                    if dst.exists() or dst.is_symlink():
                        return dynamics.Fail(dynamics.TaskFailed(step_id, 1))
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    src_path = Path(self._val_str(cur))
                    match cur:
                        case abt.DirVal():
                            if src_path.exists():
                                shutil.copytree(src_path, dst)
                            else:
                                dst.mkdir(parents=True, exist_ok=True)
                            local_env[port] = abt.DirVal(tgt_rel, cur.entries, cur.fmt)
                        case abt.FileVal():
                            shutil.copy2(src_path, dst)
                            local_env[port] = abt.FileVal(
                                tgt_rel, cur.basename, cur.sha256, cur.fmt, cur.enc, cur.companions
                            )
                case abt.StageText(name, content):
                    dst = wd / self._tmpl(name, local_env)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_text(self._tmpl(content, local_env), encoding="utf-8", newline="\n")
                case abt.StageData(port, as_name):
                    dst = wd / self._tmpl(as_name, local_env)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_text(
                        door_protocols.encode_data_val(local_env[port], port_types[port]),
                        encoding="utf-8",
                        newline="\n",
                    )
        proc_env = os.environ | {k: self._tmpl(v, local_env) for k, v in task.env}
        if isinstance(task, abt.ExecTask):
            assert isinstance(task.cmd, abt.Command)
            argv = [a for w in (task.cmd.program, *task.cmd.args) for a in self._words(w, local_env)]
        else:
            sp = wd / "_ora.sh"
            sp.write_text(task.body, encoding="utf-8", newline="\n")
            interp = (sys.executable, *task.interp[1:]) if (
                sys.platform == "win32" and task.interp and task.interp[0] == "python3"
            ) else task.interp
            argv = [*interp, sp.name]
            for w in task.args:
                argv.extend(self._words(w, local_env))
        stdin_bytes = (wd / self._val_str(local_env[task.stdin.port])).read_bytes() if (
            task.stdin is not None
        ) else None
        proc = subprocess.run(argv, cwd=wd, env=proc_env, input=stdin_bytes, capture_output=True, check=False)
        if proc.returncode != 0:
            return dynamics.Fail(dynamics.TaskFailed(step_id, proc.returncode))
        out_name = self._tmpl(task.stdout, local_env) if task.stdout else "stdout"
        err_name = self._tmpl(task.stderr, local_env) if task.stderr else "stderr"
        (wd / out_name).write_bytes(proc.stdout)
        (wd / err_name).write_bytes(proc.stderr)
        fields: dict[str, abt.Val] = {}
        for out in task.outputs:
            match out.capture:
                case abt.StdoutCapture():
                    fields[out.name] = file_val(wd / out_name)
                case abt.StderrCapture():
                    fields[out.name] = file_val(wd / err_name)
                case abt.PathCapture(pt):
                    p = wd / self._tmpl(pt, local_env)
                    is_opt_out = types.is_opt(out.typ)
                    inner_t = types.opt_elem(out.typ) or out.typ
                    if not p.exists():
                        if is_opt_out:
                            fields[out.name] = abt.InjVal("Null", abt.UNIT_VAL)
                            continue
                        return dynamics.Fail(dynamics.CaptureFailed(step_id, out.name, "MISSING_PATH"))
                    if isinstance(inner_t, types.DirT):
                        val: abt.Val = dir_val(p, inner_t.fmt)
                    else:
                        assert isinstance(inner_t, types.FileT)
                        if any(not (p.parent / f"{p.name}{sfx}").is_file() for sfx in inner_t.companions):
                            return dynamics.Fail(dynamics.CaptureFailed(step_id, out.name, "MISSING_COMPANION"))
                        val = file_val(p, inner_t.default_fmt, inner_t.enc, inner_t.companions)
                    fields[out.name] = abt.InjVal("Some", val) if is_opt_out else val
                case abt.GlobCapture(gt):
                    pat = self._tmpl(gt, local_env).rstrip("/") or "."
                    rels = dynamics.sort_glob_paths([
                        r.replace("\\", "/") for r in pyglob.glob(pat, root_dir=wd) if not r.startswith("_ora")
                    ])
                    matched = [wd / r for r in rels]
                    if isinstance(out.typ, types.ListT):
                        elem_is_dir = isinstance(out.typ.elem, types.DirT)
                        fields[out.name] = abt.ListVal(
                            tuple(dir_val(m) if elem_is_dir else file_val(m) for m in matched)
                        )
                    elif types.is_opt(out.typ):
                        if len(matched) > 1:
                            return dynamics.Fail(dynamics.CaptureFailed(step_id, out.name, "AMBIGUOUS_OPT_GLOB"))
                        inner_dir = isinstance(out.typ.arms["Some"], types.DirT)
                        fields[out.name] = (
                            abt.InjVal("Some", dir_val(matched[0]) if inner_dir else file_val(matched[0]))
                            if matched
                            else abt.InjVal("Null", abt.UNIT_VAL)
                        )
                    else:
                        if len(matched) != 1:
                            return dynamics.Fail(dynamics.CaptureFailed(step_id, out.name, "EXPECTED_SINGLE_MATCH"))
                        fields[out.name] = dir_val(matched[0]) if isinstance(
                            out.typ, types.DirT) else file_val(matched[0])
                case abt.ReadCapture(text_src):
                    tp = (
                        wd / out_name
                        if isinstance(text_src, abt.StdoutCapture)
                        else (wd / err_name if isinstance(text_src, abt.StderrCapture) else wd / self._tmpl(text_src, local_env))
                    )
                    if not tp.is_file():
                        return dynamics.Fail(dynamics.CaptureFailed(step_id, out.name, "MISSING_TEXT_FILE"))
                    res = validate_read_capture(tp.read_bytes(), step_id, out.name, out.typ)
                    if isinstance(res, dynamics.Fail):
                        return res
                    fields[out.name] = res.value
                case None:
                    return dynamics.Fail(dynamics.CaptureFailed(step_id, out.name, "NO_CAPTURE"))
        return dynamics.Ok(abt.RecordVal(fields))


@dataclass(frozen=True, slots=True)
class TargetAdapter:
    """Target-specific codec and runner hooks tested one-way against `kernel.dynamics`."""

    target: str
    backdoor: Backdoor
    max_safe_int: int
    overflow_exc: type[ValueError]
    encode: Callable[[abt.Val, types.Type], Any]
    decode: Callable[[Any, types.Type], abt.Val]
    is_available: bool
    execute: Callable[[Path, abt.Workflow, Mapping[str, Any], Path], tuple[int, Mapping[str, Any] | None, str]]


CWL_ADAPTER = TargetAdapter(
    target="cwl",
    backdoor=CwlBackdoor(),
    max_safe_int=CWL_MAX_SAFE_INT,
    overflow_exc=CwlIntOverflowError,
    encode=encode_cwl,
    decode=decode_cwl,
    is_available=HAS_CWLTOOL,
    execute=lambda root_path, _wf, job, run_dir: run_cwltool(root_path, job, run_dir),
)


def assert_stage3_totality(backdoor: Backdoor, wf: abt.Workflow) -> TargetReport:
    """Assert `backdoor.compile(wf)` is total on well-typed `wf`: `Lowered` or Stage-3 `Refused`."""
    assert statics.check_workflow(wf).ok
    rep = backdoor.compile(wf)
    match rep:
        case Refused(diags):
            assert diags
            assert all(d.code in _STAGE3_CODES and d.target == backdoor.target for d in diags), diags
        case Lowered(artifact):
            assert artifact.target == backdoor.target and artifact.root_file in artifact.files
            assert_no_proprietary_keys(artifact.files)
    return rep


def _typed_wire_eq(a: Any, b: Any) -> bool:
    """Compare JSON/CWL wire values without Python's `False == 0` / `True == 1` conflation."""
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_typed_wire_eq(x, y) for x, y in zip(a, b, strict=True))
    if isinstance(a, Mapping):
        return set(a) == set(b) and all(_typed_wire_eq(a[k], b[k]) for k in a)
    return bool(a == b)


def assert_codec_laws(
    adapter: TargetAdapter, typ: types.Type, v1: abt.Val, v2: abt.Val, tmp_dir: Path
) -> None:
    """Verify either `check_type(typ)` yields E303, or `encode`/`decode` round-trips and is injective."""
    diags = adapter.backdoor.check_type(typ)
    if diags:
        assert all(d.code is diagnostics.Code.E303 and d.target == adapter.target for d in diags)
        return
    counter = [0]
    mv1 = materialize_val(v1, tmp_dir, counter)
    mv2 = materialize_val(v2, tmp_dir, counter)
    enc1 = adapter.encode(mv1, typ)
    enc2 = adapter.encode(mv2, typ)
    dec1 = adapter.decode(enc1, typ)
    assert dynamics.observable_equiv(dec1, mv1), f"Round-trip mismatch on {typ}: {dec1!r} != {mv1!r}"
    if not dynamics.observable_equiv(mv1, mv2):
        assert not _typed_wire_eq(enc1, enc2), f"Non-injective encoding on {typ}: {mv1!r} vs {mv2!r} -> {enc1!r}"


def assert_one_way_conformance(
    adapter: TargetAdapter,
    wf: abt.Workflow,
    inputs: Mapping[str, abt.Val],
    tmp_dir: Path,
) -> dynamics.EvalResult:
    """Assert `adapter` conforms strictly one-way (`door <= dynamics`) on `(wf, inputs)`."""
    checked = statics.check_workflow(wf)
    assert checked.ok, checked.errors
    oracle = dynamics.evaluate_workflow(wf, inputs, LocalOracleExec(tmp_dir / "ora"))
    pkg_dir = tmp_dir / f"pkg_{adapter.target}"
    res = driver.compile_workflow(wf, target=adapter.target, out=pkg_dir)
    if not res.ok:
        errs = [d for d in res.diagnostics if d.severity is diagnostics.Severity.ERROR]
        assert errs and all(d.code in _STAGE3_CODES and d.target == adapter.target for d in errs), errs
        return oracle
    assert res.root_path is not None and res.artifact is not None
    assert_no_proprietary_keys(res.artifact.files)
    if adapter.target == "cwl":
        validate_cwl(res.root_path)
    if not adapter.is_available:
        return oracle
    job = {inp.name: adapter.encode(inputs[inp.name], inp.typ) for inp in wf.inputs if inp.name in inputs}
    rc, raw_out, logs = adapter.execute(res.root_path, wf, job, tmp_dir / f"run_{adapter.target}")
    match oracle:
        case dynamics.Ok(expected):
            assert rc == 0 and raw_out is not None, f"Target {adapter.target} failed when dynamics succeeded:\n{logs}"
            decoded = adapter.decode(raw_out, types.RecordT(checked.output_types))
            assert dynamics.observable_equiv(decoded, expected), f"{adapter.target}={decoded!r}\nORA={expected!r}"
        case dynamics.Fail(failure):
            assert rc != 0, f"Target {adapter.target} exited 0 despite dynamics Fail({failure!r}):\n{logs}"
    return oracle
