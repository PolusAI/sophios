"""Sphinx configuration for Sophios documentation."""
from pathlib import Path
import os
import sys
from typing import Any

from sphinx.application import Sphinx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# -- Project information -----------------------------------------------------

project = "Sophios"
copyright = "2023-2026, Axle Informatics"
author = "Axle Informatics"

# -- General configuration ---------------------------------------------------

extensions = [
    "myst_parser",
    "sphinx_design",
    "sphinx_copybutton",
    "sphinx.ext.napoleon",
    "sphinx_autodoc_typehints",  # Load AFTER napoleon
    "sphinx.ext.duration",
    "sphinx.ext.doctest",
    "sphinx.ext.autodoc",
    "sphinx.ext.autosummary",
    "sphinx.ext.intersphinx",
]

myst_enable_extensions = [
    "colon_fence",
    "deflist",
    "fieldlist",
]
myst_heading_anchors = 6

intersphinx_mapping = {
    "python": ("https://docs.python.org/3/", None),
    "sphinx": ("https://www.sphinx-doc.org/en/master/", None),
}
intersphinx_disabled_domains = ["std"]

autodoc_default_options = {
    "members": True,
    "member-order": "bysource",
    "special-members": "__init__",
    "undoc-members": False,
}

napoleon_google_docstring = True
napoleon_numpy_docstring = False
napoleon_use_param = True
napoleon_use_ivar = True
napoleon_use_rtype = True
napoleon_preprocess_types = True

copybutton_prompt_text = r"\$ |>>> |\.\.\. "
copybutton_prompt_is_regexp = True

building_pdf = os.environ.get("SOPHIOS_BUILD_PDF") == "1"

# LMS/ holds archived 0.7.0 course downloads; tutorials/ holds legacy 0.0.1 corpus files.
exclude_patterns = ["_build", "Thumbs.db", ".DS_Store", "LMS", "tutorials"]
if building_pdf:
    exclude_patterns.append("index.md")
else:
    exclude_patterns += ["pdf_index.rst", "landing.md"]

# -- Options for HTML output -------------------------------------------------

html_static_path = ["_static"]
pygments_style = "friendly"
pygments_dark_style = "monokai"

if building_pdf:
    html_theme = "basic"
    html_css_files = ["pdf.css"]
else:
    html_theme = "pydata_sphinx_theme"
    html_css_files = ["custom.css"]
    html_title = "Sophios Documentation"
    html_theme_options = {
        "github_url": "https://github.com/PolusAI/sophios",
        "header_links_before_dropdown": 7,
        "navbar_align": "left",
        "show_nav_level": 2,
        "navigation_depth": 3,
        "show_toc_level": 2,
        "secondary_sidebar_items": ["page-toc"],
        "footer_start": ["copyright"],
        "footer_end": ["sphinx-version"],
    }
    html_sidebars = {
        "index": [],
    }

html_context = {"building_pdf": building_pdf}


# -- Tables rendered directly from source code -------------------------------
# Keep reference tables single-sourced from code so flags, error codes, .wic
# schema keys, and sophios.toml settings can never drift from implementation.


def _table(head: str, rows: list[tuple[str, ...]]) -> list[str]:
    columns = head.split(" | ")
    return [f"| {head} |", "|" + "---|" * len(columns), *(f"| {' | '.join(row)} |" for row in rows)]


def error_code_markdown() -> str:
    """Render the full E1xx-E5xx catalog from `sophios.diagnostics`."""
    from sophios.diagnostics import Code, Diagnostic, Severity, explain_code

    rows: list[tuple[str, ...]] = []
    for code in Code:
        meaning, fix = explain_code(code)
        stage = str(Diagnostic(Severity.NOTE, code, meaning).kind)
        rows.append((f"`{code}`", f"`{code.slug}`", stage, meaning, fix))
    return "\n".join(_table("Code | Slug | Stage | Meaning | Fix", rows)) + "\n"


def cli_flag_markdown() -> str:
    """Render one Markdown table per argument group from `sophios.cli`."""
    from sophios.cli import neutral, parser, target_options

    def default(action: Any) -> str:
        value = action.default
        if action.nargs == 0:
            return "off"
        if value in ("", None):
            return ""
        if value == sys.maxsize:
            return "unlimited"
        return f"`{' '.join(map(str, value)) if isinstance(value, list) else value}`"

    lines: list[str] = []
    for group in (neutral, *target_options.values()):
        if group._group_actions:
            lines += [
                "",
                f"### {group.title}",
                "",
                *_table(
                    "Flag | Default | Effect",
                    [
                        (
                            f"`{parser._get_formatter()._format_action_invocation(action)}`",
                            default(action),
                            " ".join((action.help or "").split()),
                        )
                        for action in group._group_actions
                    ],
                ),
            ]
    return "\n".join(lines) + "\n"


def _describe_json_shape(spec: dict[str, Any]) -> str:
    if not spec:
        return "any value / `!&` or `!*` handle"
    if "$ref" in spec:
        return f"recursive `{spec['$ref'].rsplit('/', 1)[-1]}` mapping"
    if "const" in spec:
        return f"`{spec['const']!r}`"
    if "oneOf" in spec:
        return " or ".join(_describe_json_shape(opt) for opt in spec["oneOf"])
    if "anyOf" in spec:
        return " or ".join(_describe_json_shape(opt) for opt in spec["anyOf"])
    kind = spec.get("type", "any")
    if kind == "integer":
        lo = spec.get("minimum")
        return f"integer (`>= {lo}`)" if lo is not None else "integer"
    if kind == "string":
        if "pattern" in spec:
            return f"identifier (`{spec['pattern']}`)"
        if spec.get("minLength", 0) >= 1:
            return "non-empty string"
        return "string"
    if kind == "array":
        items = spec.get("items")
        inner = _describe_json_shape(items) if isinstance(items, dict) else "any"
        return f"list of {inner}"
    if kind == "object":
        if "required" in spec:
            req = ", ".join(f"`{k}`" for k in spec["required"])
            return f"mapping requiring {req}"
        if "properties" in spec:
            return "mapping"
        addl = spec.get("additionalProperties")
        if isinstance(addl, dict):
            return f"mapping of string to {_describe_json_shape(addl)}"
        return "mapping"
    return str(kind)


def wic_schema_markdown() -> str:
    """Render live `.wic` 0.2.0 schema tables from `sophios.surface.schema`."""
    from sophios.surface.schema import generate_schema_0_2_0

    root = generate_schema_0_2_0()
    tool_s, wf_s = root["anyOf"]
    step_s = wf_s["properties"]["steps"]["additionalProperties"]
    needs_s = tool_s["properties"]["needs"]

    sections = [
        ("Workflow top-level keys (`workflow:`)", wf_s),
        ("Step keys (`steps.<name>:`)", step_s),
        ("Tool top-level keys (`tool:`)", tool_s),
        ("Resource keys (`needs:`)", needs_s),
    ]
    lines: list[str] = []
    for title, obj in sections:
        required = set(obj.get("required", ()))
        rows = [
            (
                f"`{key}`",
                "yes" if key in required else "no",
                _describe_json_shape(prop),
            )
            for key, prop in obj.get("properties", {}).items()
        ]
        lines += ["", f"### {title}", "", *_table("Key | Required | Accepted shape", rows)]
    return "\n".join(lines) + "\n"


def config_schema_markdown() -> str:
    """Render live `sophios.toml` keys and shipped defaults from `sophios.config`."""
    from sophios.config import CONFIG_FILENAME, SHIPPED_RENAMINGS, empty_config

    defaults = empty_config()
    renamings_fmt = ", ".join(f"`{a}` -> `{b}`" for a, b in SHIPPED_RENAMINGS)
    rows = [
        (
            "`search_paths_cwl.<namespace>`",
            "list of paths",
            f"`{defaults['search_paths_cwl']}`",
            "Directories searched for `.cwl` tools and workflows; relative paths resolve from "
            f"`{CONFIG_FILENAME}`.",
        ),
        (
            "`search_paths_wic.<namespace>`",
            "list of paths",
            f"`{defaults['search_paths_wic']}`",
            "Directories searched for `.wic` and `.nf` workflows/tools; `"
            "global` is searched by default.",
        ),
        (
            "`inference_rules.<format_or_port>`",
            "table of string -> string",
            f"`{defaults['inference_rules']}`",
            "Legacy 0.0.1 edge-inference rules (ignored by 0.2.0 workflows).",
        ),
        (
            "`renaming_conventions`",
            "list of `[before, after]` pairs",
            renamings_fmt,
            "Legacy 0.0.1 filename prefix renamings (ignored by 0.2.0 workflows).",
        ),
        (
            "`converters` / `[inference].converters`",
            "list of paths",
            f"`{defaults['converters']}`",
            "Tool or subworkflow paths eligible for depth-1 converter synthesis.",
        ),
    ]
    return "\n".join(_table("Key | Type | Default | Purpose", rows)) + "\n"


_RENDERED = {
    "reference/error-codes": ("<!-- error-code-table -->", error_code_markdown),
    "reference/cli": ("<!-- cli-flag-tables -->", cli_flag_markdown),
    "reference/wic-language": ("<!-- wic-schema-tables -->", wic_schema_markdown),
    "execution/configuration": ("<!-- config-schema-table -->", config_schema_markdown),
}


def _render_tables(_app: Sphinx, docname: str, source: list[str]) -> None:
    if docname in _RENDERED:
        marker, render = _RENDERED[docname]
        if marker not in source[0]:
            raise ValueError(f"docs/{docname}.md has no {marker} for its table")
        source[0] = source[0].replace(marker, render())


def setup(app: Sphinx) -> None:
    """Hook code-driven table rendering and PDF depth handling into Sphinx."""
    app.connect("source-read", _render_tables)
    if building_pdf:
        app.connect(
            "include-read",
            lambda app, rel, parent, content: content.__setitem__(
                0, content[0].replace(":maxdepth: 1", ":maxdepth: 2")
            ),
        )
