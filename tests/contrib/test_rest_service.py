"""Tests for the stateless 0.2.0 `.wic` compiler REST service (`sophios.contrib.rest`)."""
from concurrent.futures import ThreadPoolExecutor
import os
import shutil

from fastapi.testclient import TestClient
import pytest

from sophios.contrib.rest import create_app

_STUFFED_WIC = """\
workflow: greet_rest
inputs:
  msg: String
steps:
  echo:
    run: std/echo
    in:
      message: !* msg
    out:
      stdout: !& echoed
outputs:
  out: !* echoed
"""

_INLINE_TOOL_WIC = """\
workflow: inline_rest
steps:
  hi:
    run:
      tool: say_hi
      inputs:
        who: String
      outputs:
        out: String = read(stdout)
      command: 'printf "%s" {who}'
    in:
      who: ada
    out:
      out: !& said
outputs:
  out: !* said
"""

_LEGACY_001_WIC = """\
steps:
- echo:
    in:
      message: hi
"""

_EXTERNAL_REF_WIC = """\
workflow: bad_ref
steps:
  leak:
    run: /etc/passwd
"""

_BARE_TOOL_WIC = """\
tool: only_a_tool
command: [echo, hi]
"""


@pytest.mark.fast
@pytest.mark.contrib
def test_health_openapi_check_compile_and_draw() -> None:
    """Health, OpenAPI schema, `/check`, `/compile` (CWL + Nextflow), and `/draw` work end-to-end."""
    client = TestClient(create_app())

    health = client.get("/health")
    assert health.status_code == 200 and health.json()["status"] == "ok"

    spec = client.get("/openapi.json")
    assert spec.status_code == 200
    assert {"/health", "/check", "/compile", "/service-bundle", "/draw"} <= set(spec.json()["paths"])

    chk = client.post("/check", json={"wic": _STUFFED_WIC, "target": "nextflow"})
    assert chk.status_code == 200 and chk.json()["ok"] is True

    cwl_packed = client.post("/compile", json={"wic": _INLINE_TOOL_WIC, "target": "cwl", "inline_cwl": True})
    assert cwl_packed.status_code == 200
    cwl_data = cwl_packed.json()
    assert cwl_data["ok"] is True and len(cwl_data["files"]) == 1 and cwl_data["entry"] in cwl_data["files"]

    nf = client.post("/compile", json={"wic": _INLINE_TOOL_WIC, "target": "nextflow"})
    assert nf.status_code == 200
    nf_data = nf.json()
    assert nf_data["ok"] is True and nf_data["entry"] == "workflow.nf"
    assert "_sophios_runtime.nf" not in nf_data["files"]

    dot = client.post(
        "/draw",
        json={"wic": _STUFFED_WIC, "format": "dot", "dark": True, "label_steps": True, "depth": 1},
    )
    assert dot.status_code == 200 and dot.json()["ok"] is True and "digraph" in dot.json()["content"]
    if shutil.which("dot") is not None:
        svg = client.post("/draw", json={"wic": _STUFFED_WIC, "format": "svg"})
        assert svg.status_code == 200 and svg.json()["ok"] is True and "<svg" in svg.json()["content"]

    wics = (_STUFFED_WIC, _INLINE_TOOL_WIC) * 4
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda src: client.post("/compile", json={"wic": src, "target": "cwl"}).json(), wics))
    assert all(r["ok"] is True for r in results)
    assert [r["entry"] for r in results] == ["greet_rest.cwl", "inline_rest.cwl"] * 4


@pytest.mark.fast
@pytest.mark.contrib
def test_service_bundle_routes_cwl_and_nextflow() -> None:
    """`/service-bundle` builds CWL and Nextflow `POST /runs` payloads and returns structured errors."""
    client = TestClient(create_app())

    cwl_res = client.post("/service-bundle", json={"wic": _STUFFED_WIC, "target": "cwl", "inputs": {"msg": "hello"}})
    assert cwl_res.status_code == 200
    cwl_body = cwl_res.json()
    assert cwl_body["ok"] is True and cwl_body["request"]["inputs"] == {"msg": "hello"}

    nf_res = client.post("/service-bundle", json={"wic": _STUFFED_WIC, "target": "nextflow", "inputs": {"msg": "hi"}})
    assert nf_res.status_code == 200
    nf_body = nf_res.json()
    assert nf_body["ok"] is True and "workflow" in nf_body["request"]

    bad_in = client.post("/service-bundle", json={"wic": _STUFFED_WIC, "target": "nextflow", "inputs": {"nope": 1}})
    assert bad_in.status_code == 200
    bad_body = bad_in.json()
    assert bad_body["ok"] is False and any(d["code"] == "E201" for d in bad_body["diagnostics"])

    for tgt in ("cwl", "nextflow"):
        miss = client.post("/service-bundle", json={"wic": _STUFFED_WIC, "target": tgt, "inputs": {}}).json()
        assert miss["ok"] is False and any(d["code"] == "E201" for d in miss["diagnostics"])

    for loc, ok in (
        ("observations.tsv", False), ("/tmp/atomselect.py", False), ("file:///tmp/atomselect.py", False),
        ("FILE:///tmp/atomselect.py", False), ("rel/a://b", False), ("s3://bucket/a.tsv", True), ("http://[x", True),
    ):
        local_wic = f"workflow: rw\nsteps:\n  c:\n    run: std/cat\n    in: {{file: {loc!r}}}\n    out: !& r\noutputs: {{t: !* r.stdout}}\n"
        loc_res = client.post("/compile", json={"wic": local_wic, "target": "cwl"}).json()
        assert loc_res["ok"] is ok and (ok or any(d["code"] == "E303" for d in loc_res["diagnostics"]))
        assert os.getcwd() not in str(loc_res["diagnostics"])


@pytest.mark.fast
@pytest.mark.contrib
def test_stuffed_020_enforcement_and_guards() -> None:
    """Service rejects 0.0.1 `.wic`, external disk refs, bare tools, unknown keys, bad tokens, and huge bodies."""
    client = TestClient(create_app())

    for payload, code in ((_LEGACY_001_WIC, "E102"), (_BARE_TOOL_WIC, "E102"), (_EXTERNAL_REF_WIC, "E104")):
        res = client.post("/check", json={"wic": payload})
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is False and any(d["code"] == code for d in body["diagnostics"])

    assert client.post("/check", json={"wic": _STUFFED_WIC, "plugins": []}).status_code == 422

    origin = "https://app.example"
    authed = TestClient(create_app(token="secret-token", max_bytes=256, cors_origins=[origin]))
    assert authed.get("/health").status_code == 200
    preflight = authed.options(
        "/compile",
        headers={"Origin": origin, "Access-Control-Request-Method": "POST"},
    )
    assert preflight.status_code == 200 and preflight.headers.get("access-control-allow-origin") == origin
    unauth = authed.post("/check", json={"wic": _STUFFED_WIC}, headers={"Origin": origin})
    assert unauth.status_code == 401 and unauth.headers.get("access-control-allow-origin") == origin
    bad_tok = authed.post("/check", json={"wic": _STUFFED_WIC}, headers={"Authorization": "Bearer wrong"})
    assert bad_tok.status_code == 401
    ok_res = authed.post("/check", json={"wic": _STUFFED_WIC}, headers={"Authorization": "Bearer secret-token"})
    assert ok_res.status_code == 200 and ok_res.json()["ok"] is True

    too_big = authed.post(
        "/check",
        json={"wic": _STUFFED_WIC + ("# pad\n" * 60)},
        headers={"Authorization": "Bearer secret-token"},
    )
    assert too_big.status_code == 413
