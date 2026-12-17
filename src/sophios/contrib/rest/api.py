"""Stateless FastAPI compiler service accepting self-contained 0.2.0 `.wic` workflows only."""
from collections.abc import Awaitable, Callable, Iterator, Sequence
import hmac
import os
from typing import Any

from fastapi import FastAPI, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import graphviz

from sophios import __version__, compute, diagnostics, driver, runners
from sophios.doors import legacy as legacy_door
from sophios.doors.cwl import CwlBackdoor
from sophios.doors.nextflow import NextflowBackdoor
from sophios.doors.protocols import Lowered, Refused, child_exprs
from sophios.kernel import abt
from sophios.runtime._bundle import inline_cwl_artifact
from sophios.std import read_std_tool
from sophios.surface import wic
from .schemas import (
    CheckRequest,
    CheckResponse,
    CompileRequest,
    CompileResponse,
    DiagnosticItem,
    DrawRequest,
    DrawResponse,
    HealthResponse,
    ServiceBundleRequest,
    ServiceBundleResponse,
)

__all__ = ["app", "create_app"]

_DEFAULT_MAX_BYTES = 1_048_576
_ENV_TOKEN = "SOPHIOS_REST_TOKEN"
_ENV_MAX_BYTES = "SOPHIOS_REST_MAX_BYTES"
_ENV_CORS_ORIGINS = "SOPHIOS_REST_CORS_ORIGINS"
_REMOTE_URI_PREFIXES: tuple[str, ...] = ("http://", "https://", "s3://", "gs://", "az://")


def _local_locs_in_val(val: abt.Val) -> Iterator[str]:
    match val:
        case abt.FileVal(loc=loc, companions=comps):
            if not loc.lower().startswith(_REMOTE_URI_PREFIXES):
                yield loc
            for _, comp in comps:
                yield from _local_locs_in_val(comp)
        case abt.DirVal(loc=loc):
            if not loc.lower().startswith(_REMOTE_URI_PREFIXES):
                yield loc
        case abt.ListVal(items):
            for item in items:
                yield from _local_locs_in_val(item)
        case abt.MapVal(items) | abt.RecordVal(items):
            for _, item in items:
                yield from _local_locs_in_val(item)
        case abt.InjVal(_, payload) | abt.DynVal(payload):
            yield from _local_locs_in_val(payload)


def _local_locs_in_wf(wf: abt.Workflow) -> Iterator[str]:
    def _expr(e: abt.Expr) -> Iterator[str]:
        if isinstance(e, abt.Lit):
            yield from _local_locs_in_val(e.value)
            return
        if isinstance(e, abt.CallExpr):
            if isinstance(e.target, abt.Workflow):
                yield from _local_locs_in_wf(e.target)
            else:
                for p in e.target.inputs:
                    if p.default is not None:
                        yield from _local_locs_in_val(p.default)
        for child in child_exprs(e):
            yield from _expr(child)

    for p in wf.inputs:
        if p.default is not None:
            yield from _local_locs_in_val(p.default)
    for b in wf.bindings:
        yield from _expr(b.expr)
    for _, out_e in wf.outputs:
        yield from _expr(out_e)


class _MemoryOnlyResolver:
    """In-memory 0.2.0 resolver permitting only inline tools/subworkflows and packaged `std/*`."""

    def resolve(
        self, ref: str, span: diagnostics.SourceSpan
    ) -> tuple[abt.Task | abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
        if ref.startswith("std/"):
            name = ref.removeprefix("std/")
            src = read_std_tool(name)
            if src is not None:
                return wic.from_wic(src, resolver=self, path=f"std/{name}.wic")
        return None, (
            diagnostics.Diagnostic(
                diagnostics.Severity.ERROR,
                diagnostics.Code.E104,
                f"External reference {ref!r} is not allowed; submit a self-contained 0.2.0 .wic workflow",
                span=span,
                fix="Inline external tools and subworkflows (e.g. via `workflow.write(convert=True)`) or use `std/*`.",
            ),
        )


def _format_diags(diags: Sequence[diagnostics.Diagnostic]) -> list[DiagnosticItem]:
    items: list[DiagnosticItem] = []
    for d in diags:
        loc = f"{d.span.path}:{d.span.line}:{d.span.col}" if d.span is not None else None
        items.append(
            DiagnosticItem(
                severity=d.severity.value,
                code=d.code.value,
                message=d.message,
                fix=d.fix,
                location=loc,
            )
        )
    return items


def _has_errors(diags: Sequence[diagnostics.Diagnostic]) -> bool:
    return any(d.severity is diagnostics.Severity.ERROR for d in diags)


def _load_stuffed_wic(text: str) -> tuple[abt.Workflow | None, tuple[diagnostics.Diagnostic, ...]]:
    """Parse and statically check a self-contained 0.2.0 `.wic` workflow in memory (zero disk reads)."""
    dialect = legacy_door.peek_wic_dialect(text, path="<request>.wic")
    if dialect != "0.2.0":
        return None, (
            diagnostics.Diagnostic(
                diagnostics.Severity.ERROR,
                diagnostics.Code.E102,
                f"Only self-contained 0.2.0 .wic workflows are accepted (detected {dialect!r})",
                fix="Convert the workflow to 0.2.0 .wic with all steps inlined before submitting.",
            ),
        )
    obj, diags = wic.from_wic(text, resolver=_MemoryOnlyResolver(), path="<request>.wic")
    if obj is None or _has_errors(diags):
        return None, diags
    if not isinstance(obj, abt.Workflow):
        return None, (
            *diags,
            diagnostics.Diagnostic(
                diagnostics.Severity.ERROR,
                diagnostics.Code.E102,
                "Expected a 0.2.0 `workflow:` document, not a standalone `tool:`",
                fix="Submit a `workflow:` document containing the tool inline under `steps:`.",
            ),
        )
    local_paths = tuple(dict.fromkeys(_local_locs_in_wf(obj)))
    if local_paths:
        errs = tuple(
            diagnostics.Diagnostic(
                diagnostics.Severity.ERROR,
                diagnostics.Code.E303,
                f"Stateless compilation cannot resolve local path {loc!r}",
                fix="Declare a workflow input or pass a remote URI (http://, https://, s3://, gs://, az://).",
            )
            for loc in local_paths
        )
        return None, (*diags, *errs)
    return obj, diags


def _compile_abt(
    wf: abt.Workflow,
    *,
    target: str,
    engine: str,
    inline_cwl: bool,
) -> tuple[Lowered | Refused, tuple[diagnostics.Diagnostic, ...]]:
    if target == "cwl":
        report = CwlBackdoor().compile(wf)
        if isinstance(report, Lowered) and inline_cwl:
            _, packed = inline_cwl_artifact(report.artifact)
            report = Lowered(packed, report.notes)
        return report, report.notes if isinstance(report, Lowered) else report.diagnostics
    report = NextflowBackdoor(engine=engine).compile(wf)
    return report, report.notes if isinstance(report, Lowered) else report.diagnostics


def _read_max_bytes(override: int | None) -> int:
    if override is not None:
        return override
    raw = os.environ.get(_ENV_MAX_BYTES, "").strip()
    if not raw:
        return _DEFAULT_MAX_BYTES
    val = int(raw)
    if val <= 0:
        raise ValueError(f"{_ENV_MAX_BYTES} must be positive")
    return val


def _read_cors_origins(override: Sequence[str] | None) -> list[str]:
    if override is not None:
        return [o.strip() for o in override if o.strip()]
    raw = os.environ.get(_ENV_CORS_ORIGINS, "")
    return [o.strip() for o in raw.split(",") if o.strip()]


def create_app(
    *,
    token: str | None = None,
    max_bytes: int | None = None,
    cors_origins: Sequence[str] | None = None,
) -> FastAPI:
    """Create the stateless Sophios compiler FastAPI application."""
    eff_token = os.environ.get(_ENV_TOKEN, "").strip() if token is None else token.strip()
    eff_max_bytes = _read_max_bytes(max_bytes)
    eff_origins = _read_cors_origins(cors_origins)

    fastapi_app = FastAPI(
        title="Sophios Compiler API",
        version=__version__,
        description="Stateless compiler service for self-contained 0.2.0 `.wic` workflows (no execution).",
    )

    @fastapi_app.middleware("http")
    async def _guards(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if eff_token and not (request.method == "GET" and request.url.path == "/health"):
            auth = request.headers.get("authorization", "")
            prefix = "Bearer "
            supplied = auth[len(prefix):] if auth.startswith(prefix) else ""
            if not supplied or not hmac.compare_digest(supplied, eff_token):
                return JSONResponse(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    content={"detail": "Unauthorized"},
                    headers={"WWW-Authenticate": "Bearer"},
                )
        cl_hdr = request.headers.get("content-length")
        if cl_hdr is not None:
            try:
                if int(cl_hdr) > eff_max_bytes:
                    return JSONResponse(
                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                        content={"detail": f"Request body exceeds limit of {eff_max_bytes} bytes"},
                    )
            except ValueError:
                pass
        if request.method in ("POST", "PUT", "PATCH"):
            body = await request.body()
            if len(body) > eff_max_bytes:
                return JSONResponse(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    content={"detail": f"Request body exceeds limit of {eff_max_bytes} bytes"},
                )
        return await call_next(request)

    if eff_origins:
        # Registered after `_guards` so Starlette's LIFO stack puts CORS outermost (preflight + 401 ACAO).
        fastapi_app.add_middleware(
            CORSMiddleware,
            allow_origins=eff_origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
        )

    @fastapi_app.get("/health", response_model=HealthResponse, status_code=status.HTTP_200_OK)
    def health() -> HealthResponse:
        """Liveness probe returning service status and Sophios version."""
        return HealthResponse(status="ok", version=__version__)

    @fastapi_app.post("/check", response_model=CheckResponse)
    def check(req: CheckRequest) -> CheckResponse:
        """Run Stage 1-3 static checks on a self-contained 0.2.0 `.wic` workflow."""
        wf, diags = _load_stuffed_wic(req.wic)
        if wf is None:
            return CheckResponse(ok=False, diagnostics=_format_diags(diags))
        report, target_diags = _compile_abt(wf, target=req.target, engine=req.engine, inline_cwl=False)
        all_diags = (*diags, *target_diags)
        return CheckResponse(ok=isinstance(report, Lowered), diagnostics=_format_diags(all_diags))

    @fastapi_app.post("/compile", response_model=CompileResponse)
    def compile_workflow(req: CompileRequest) -> CompileResponse:
        """Compile a self-contained 0.2.0 `.wic` workflow to CWL v1.2 or Nextflow DSL2."""
        wf, diags = _load_stuffed_wic(req.wic)
        if wf is None:
            return CompileResponse(ok=False, target=req.target, diagnostics=_format_diags(diags))
        report, target_diags = _compile_abt(wf, target=req.target, engine=req.engine, inline_cwl=req.inline_cwl)
        all_diags = (*diags, *target_diags)
        if isinstance(report, Refused):
            return CompileResponse(ok=False, target=req.target, diagnostics=_format_diags(all_diags))
        return CompileResponse(
            ok=True,
            target=req.target,
            entry=report.artifact.root_file,
            files=dict(report.artifact.files),
            diagnostics=_format_diags(all_diags),
        )

    @fastapi_app.post("/service-bundle", response_model=ServiceBundleResponse)
    def service_bundle(req: ServiceBundleRequest) -> ServiceBundleResponse:
        """Build a validated compute-service `POST /runs` JSON payload for `cwl` or `nextflow`."""
        wf, diags = _load_stuffed_wic(req.wic)
        if wf is None:
            return ServiceBundleResponse(ok=False, diagnostics=_format_diags(diags))
        cfg = runners.RunConfig(req.outdir) if req.outdir is not None else None
        inp_vals = runners.InputValues(values=dict(req.inputs)) if req.inputs else None
        try:
            payload: dict[str, Any] = compute.build_request(wf, cfg, inputs=inp_vals, target=req.target)
        except diagnostics.SophiosError as exc:
            return ServiceBundleResponse(ok=False, diagnostics=_format_diags((*diags, *exc.diagnostics)))
        return ServiceBundleResponse(ok=True, request=payload, diagnostics=_format_diags(diags))

    @fastapi_app.post("/draw", response_model=DrawResponse)
    def draw(req: DrawRequest) -> DrawResponse:
        """Render a self-contained 0.2.0 `.wic` workflow as Graphviz DOT or SVG."""
        wf, diags = _load_stuffed_wic(req.wic)
        if wf is None:
            return DrawResponse(ok=False, format=req.format, diagnostics=_format_diags(diags))
        opts = driver.GraphOptions(
            dark_theme=req.dark_theme,
            label_edges=req.label_edges,
            label_stepname=req.label_stepname,
        )
        graph = driver.draw_workflow(wf, options=opts, name=wf.name)
        if req.format == "dot":
            return DrawResponse(ok=True, format="dot", content=graph.source, diagnostics=_format_diags(diags))
        try:
            svg = graph.pipe(format="svg", encoding="utf-8")
        except graphviz.ExecutableNotFound:
            err = diagnostics.Diagnostic(
                diagnostics.Severity.ERROR,
                diagnostics.Code.E401,
                "Graphviz `dot` binary is not installed in this environment",
                fix="Install graphviz (or request format='dot' instead of 'svg').",
            )
            return DrawResponse(ok=False, format="svg", diagnostics=_format_diags((*diags, err)))
        return DrawResponse(ok=True, format="svg", content=svg, diagnostics=_format_diags(diags))

    return fastapi_app


app = create_app()
