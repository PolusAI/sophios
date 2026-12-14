"""Standalone stdlib-only watch agent run beside a workflow (locally, in `run.sh`, or on a remote site)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from typing import Any

_POLL_DEFAULT = 0.5
_CANCEL_GRACE_SECONDS = 10.0


def _dumps_params(params: dict[str, Any], target: str) -> str:
    text = json.dumps(params, indent=2, sort_keys=True, ensure_ascii=False)
    if target == "nextflow":
        text = text.replace("$", "\\u0024")
    return text + "\n"


def _wire_file(path: Path, target: str, fmt: str | None, enc: str | None) -> dict[str, Any]:
    resolved = path.resolve()
    if target == "nextflow":
        entry: dict[str, Any] = {
            "class": "File",
            "path": str(resolved),
            "basename": resolved.name,
        }
        if fmt:
            entry["format"] = fmt
        if enc:
            entry["encoding"] = enc
        return entry
    cwl_entry: dict[str, Any] = {
        "class": "File",
        "location": resolved.as_uri(),
    }
    if fmt:
        cwl_entry["format"] = fmt
    return cwl_entry


def _wire_port(
    staged: list[Path],
    spec: dict[str, Any],
    target: str,
) -> Any:
    fmt = spec.get("format")
    enc = spec.get("encoding")
    many = bool(spec.get("many"))
    optional = bool(spec.get("optional"))
    if not staged:
        if target == "nextflow" and optional:
            return {"__tag__": "Null", "__val__": None}
        return None
    if many:
        value: Any = [_wire_file(item, target, fmt, enc) for item in staged]
    else:
        value = _wire_file(staged[0], target, fmt, enc)
    if target == "nextflow" and optional:
        return {"__tag__": "Some", "__val__": value}
    return value


def _is_under(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _scan_port(
    pattern: str,
    many: bool,
    roots: list[Path],
    watch_dir: Path,
) -> tuple[list[tuple[Path, int, int]], int]:
    """Return matched `(path, size, mtime_ns)` tuples and distinct matching parent dir count."""
    hits: list[tuple[Path, int, int]] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.is_dir():
            continue
        try:
            candidates = list(root.rglob(pattern))
        except OSError:
            continue
        for candidate in candidates:
            if _is_under(candidate, watch_dir):
                continue
            try:
                resolved = candidate.resolve()
                if resolved in seen or not resolved.is_file():
                    continue
                stat = resolved.stat()
            except OSError:
                continue
            seen.add(resolved)
            hits.append((resolved, stat.st_size, stat.st_mtime_ns))
    if not hits:
        return [], 0
    parents = {item[0].parent for item in hits}
    if many:
        hits.sort(key=lambda item: str(item[0]))
        return hits, len(parents)
    hits.sort(key=lambda item: (item[2], str(item[0])))
    return [hits[-1]], len(parents)


class ObserverRunner:
    """Tracks one observer's live file signatures and launches snapshot ticks."""

    def __init__(self, spec: dict[str, Any], watch_dir: Path, roots: list[Path]) -> None:
        self.spec = spec
        self.name = str(spec["name"])
        self.target = str(spec["target"])
        self.live: dict[str, dict[str, Any]] = dict(spec["live"])
        self.triggers: list[str] = list(spec["on"])
        self.interval = float(spec["interval"])
        self.max_runs = int(spec["max_runs"])
        self.observer_dir = watch_dir / self.name
        self.watch_dir = watch_dir
        self.roots = roots
        self.runs = 0
        self.succeeded = 0
        self._last_start: float | None = None
        self._last_scan: float | None = None
        self._last_sig: dict[str, tuple[tuple[str, int, int], ...]] = {}
        self._warned_ports: set[str] = set()

    def _say(self, message: str) -> None:
        print(f"watch {self.name}: {message}", flush=True)

    def _collect(self, *, ending: bool = False) -> tuple[dict[str, list[tuple[Path, int, int]]], list[str]]:
        matched: dict[str, list[tuple[Path, int, int]]] = {}
        missing: list[str] = []
        for port, pspec in self.live.items():
            many = bool(pspec.get("many"))
            hits, parent_count = _scan_port(str(pspec["pattern"]), many, self.roots, self.watch_dir)
            if not many and not ending and parent_count > 1 and port not in self._warned_ports:
                self._warned_ports.add(port)
                self._say(f"port {port!r} matched {parent_count} directories; using newest {hits[0][0].name}")
            if not hits and bool(pspec.get("required", True)):
                missing.append(port)
            matched[port] = hits
        return matched, missing

    @staticmethod
    def _signature(
        matched: dict[str, list[tuple[Path, int, int]]],
        ports: list[str],
    ) -> dict[str, tuple[tuple[str, int, int], ...]]:
        return {
            port: tuple((str(path), size, mtime) for path, size, mtime in matched.get(port, []))
            for port in ports
        }

    def step(self, *, ending: bool, is_cancelled: Any) -> None:
        """Poll once and run a tick if required live inputs exist and trigger ports changed."""
        if is_cancelled():
            return
        limit = self.max_runs if ending else self.max_runs - 1
        if self.runs >= limit:
            return
        now = time.monotonic()
        if not ending:
            if self._last_start is not None and (now - self._last_start) < self.interval:
                return
            if self._last_scan is not None and (now - self._last_scan) < self.interval:
                return
        self._last_scan = now
        matched, missing = self._collect(ending=ending)
        if missing:
            return
        sig = self._signature(matched, self.triggers)
        if sig == self._last_sig:
            return
        reason = "final snapshot" if ending else "live files changed"
        self._execute(matched, sig, reason, is_cancelled)

    def _execute(
        self,
        matched: dict[str, list[tuple[Path, int, int]]],
        sig: dict[str, tuple[tuple[str, int, int], ...]],
        reason: str,
        is_cancelled: Any,
    ) -> None:
        self._last_start = time.monotonic()
        run_number = self.runs + 1
        run_dir = self.observer_dir / f"run-{run_number:03d}"
        stage_dir = run_dir / "_stage"
        work_dir = run_dir / "_work"
        out_dir = run_dir / "out"
        stage_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "w").mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)

        payload: dict[str, Any] = dict(self.spec.get("static_inputs") or {})
        try:
            for port, hits in matched.items():
                staged_files: list[Path] = []
                for idx, (src, _, _) in enumerate(hits):
                    dst_dir = stage_dir / port / str(idx)
                    dst_dir.mkdir(parents=True, exist_ok=True)
                    dst = dst_dir / src.name
                    shutil.copyfile(src, dst)
                    staged_files.append(dst)
                wire_val = _wire_port(staged_files, self.live[port], self.target)
                if wire_val is not None or self.target == "nextflow":
                    payload[port] = wire_val
        except OSError as err:
            shutil.rmtree(stage_dir, ignore_errors=True)
            shutil.rmtree(work_dir, ignore_errors=True)
            self._say(f"skipped snapshot ({err})")
            return

        inputs_name = "params.json" if self.target == "nextflow" else "inputs.json"
        inputs_file = run_dir / inputs_name
        inputs_file.write_text(_dumps_params(payload, self.target), encoding="utf-8")

        self.runs = run_number
        self._last_sig = sig
        mapping = {
            "outdir": str(out_dir),
            "inputs_file": str(inputs_file),
            "work_dir": str(work_dir),
        }
        argv = [token.format(**mapping) for token in self.spec["argv_template"]]
        env = dict(os.environ)
        for key, val in (self.spec.get("env") or {}).items():
            env[str(key)] = str(val)
        cwd = str(self.spec.get("cwd") or self.observer_dir)
        log_path = run_dir / "run.log"
        started = time.monotonic()
        exit_code: int | None = None
        try:
            with log_path.open("w", encoding="utf-8") as stream, subprocess.Popen(
                argv,
                stdout=stream,
                stderr=subprocess.STDOUT,
                cwd=cwd,
                env=env,
                start_new_session=True,
            ) as child:
                exit_code = _wait_child(child, is_cancelled)
        except OSError as err:
            log_path.write_text(f"Failed to launch observer: {err}\n", encoding="utf-8")
            exit_code = 1
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)
            shutil.rmtree(work_dir, ignore_errors=True)

        elapsed = time.monotonic() - started
        if exit_code is None:
            self._say(f"run {run_number} ({reason}) cancelled; log: {log_path}")
        elif exit_code == 0:
            self.succeeded += 1
            self._say(f"run {run_number} ({reason}) finished in {elapsed:.1f}s; outputs: {out_dir}")
        else:
            self._say(f"run {run_number} ({reason}) failed (exit {exit_code}); log: {log_path}")

    def summarize(self) -> None:
        """Print final run/success tally."""
        self._say(f"{self.runs} runs, {self.succeeded} succeeded")


def _wait_child(child: subprocess.Popen[bytes], is_cancelled: Any) -> int | None:
    while True:
        try:
            return child.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            if is_cancelled():
                _stop_group(child)
                return None


def _stop_group(child: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except OSError:
        child.terminate()
    try:
        child.wait(timeout=_CANCEL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except OSError:
            child.kill()
        child.wait()


def run_manifest(manifest_path: Path) -> int:
    """Run the watch loop described by `manifest_path` until `.done` appears or SIGTERM arrives."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    watch_dir = Path(manifest["watch_dir"]).resolve()
    done_file = Path(manifest["done_file"])
    poll = float(manifest.get("poll", _POLL_DEFAULT))
    roots = [Path(item).resolve() for item in manifest.get("search_roots", [])]
    observers = [ObserverRunner(spec, watch_dir, roots) for spec in manifest.get("observers", [])]

    cancelled = False

    def _handle_stop(_signum: int, _frame: Any) -> None:
        nonlocal cancelled
        cancelled = True

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    for obs in observers:
        obs.observer_dir.mkdir(parents=True, exist_ok=True)

    while not cancelled:
        ending = done_file.exists()
        for obs in observers:
            obs.step(ending=ending, is_cancelled=lambda: cancelled)
        if ending:
            break
        time.sleep(poll)

    for obs in observers:
        obs.summarize()
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: `python3 _watch_agent.py <manifest.json>`."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("Usage: _watch_agent.py <manifest.json>", file=sys.stderr)
        return 2
    return run_manifest(Path(args[0]))


if __name__ == "__main__":
    raise SystemExit(main())
