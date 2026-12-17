"""Pydantic v2 request and response schemas for the Sophios compiler REST service."""
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "CheckRequest",
    "CheckResponse",
    "CompileRequest",
    "CompileResponse",
    "DiagnosticItem",
    "DrawRequest",
    "DrawResponse",
    "HealthResponse",
    "ServiceBundleRequest",
    "ServiceBundleResponse",
]

Target = Literal["cwl", "nextflow"]
ContainerEngine = Literal["docker", "singularity"]
DrawFormat = Literal["dot", "svg"]


class _StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DiagnosticItem(BaseModel):
    """Structured compiler diagnostic returned in API responses."""

    severity: str
    code: str
    message: str
    fix: str | None = None
    location: str | None = None


class HealthResponse(BaseModel):
    """Liveness response for container and orchestrator health probes."""

    status: Literal["ok"] = "ok"
    version: str


class CheckRequest(_StrictRequest):
    """Static Stage 1-3 check request for a self-contained 0.2.0 `.wic` workflow."""

    wic: str = Field(..., min_length=1, description="Self-contained 0.2.0 `.wic` workflow source.")
    target: Target = "cwl"
    engine: ContainerEngine = "docker"


class CheckResponse(BaseModel):
    """Static check outcome with any diagnostics."""

    ok: bool
    diagnostics: list[DiagnosticItem] = Field(default_factory=list)


class CompileRequest(_StrictRequest):
    """Compilation request turning a stuffed 0.2.0 `.wic` workflow into CWL v1.2 or Nextflow DSL2."""

    wic: str = Field(..., min_length=1, description="Self-contained 0.2.0 `.wic` workflow source.")
    target: Target = "cwl"
    engine: ContainerEngine = "docker"
    inline_cwl: bool = Field(
        default=True,
        description="When `target='cwl'`, inline all tools and subworkflows into a single stuffed CWL file.",
    )


class CompileResponse(BaseModel):
    """Compiled artifact files (in-memory) and any diagnostics."""

    ok: bool
    target: Target
    entry: str | None = None
    files: dict[str, str] = Field(default_factory=dict)
    diagnostics: list[DiagnosticItem] = Field(default_factory=list)


class ServiceBundleRequest(_StrictRequest):
    """Request to build a validated `POST /runs` compute-service payload from a stuffed 0.2.0 `.wic` workflow."""

    wic: str = Field(..., min_length=1, description="Self-contained 0.2.0 `.wic` workflow source.")
    target: Target = "cwl"
    inputs: dict[str, Any] = Field(default_factory=dict)
    outdir: str | None = None


class ServiceBundleResponse(BaseModel):
    """Validated compute-service request JSON and any diagnostics."""

    ok: bool
    request: dict[str, Any] | None = None
    diagnostics: list[DiagnosticItem] = Field(default_factory=list)


class DrawRequest(_StrictRequest):
    """Graph rendering request producing Graphviz DOT or SVG for a stuffed 0.2.0 `.wic` workflow."""

    wic: str = Field(..., min_length=1, description="Self-contained 0.2.0 `.wic` workflow source.")
    format: DrawFormat = "dot"
    dark: bool = False
    label_edges: bool = False
    label_steps: bool = False
    depth: int | None = None
    background: str | None = None


class DrawResponse(BaseModel):
    """Rendered graph content and any diagnostics."""

    ok: bool
    format: DrawFormat
    content: str | None = None
    diagnostics: list[DiagnosticItem] = Field(default_factory=list)
