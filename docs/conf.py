from pathlib import Path
import os
import sys
from typing import Any, Dict

from sphinx.application import Sphinx
# Configuration file for the Sphinx documentation builder.
#
# This file only contains a selection of the most common options. For a full
# list see the documentation:
# https://www.sphinx-doc.org/en/master/usage/configuration.html

# -- Path setup --------------------------------------------------------------

# If extensions (or modules to document with autodoc) are in another directory,
# add these directories to sys.path here. If the directory is relative to the
# documentation root, use os.path.abspath to make it absolute, like shown here.
#
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))


# -- Project information -----------------------------------------------------

project = 'Sophios'
copyright = '2023, Axle Informatics'
author = 'Jake Fennick'


# -- General configuration ---------------------------------------------------

# Add any Sphinx extension module names here, as strings. They can be
# extensions coming with Sphinx (named 'sphinx.ext.*') or your custom
# ones.
extensions = [
    'myst_parser',
    'sphinx.ext.napoleon',  # Support google (and numpy) docstring styles
    "sphinx_autodoc_typehints",  # Load AFTER napoleon
    # See https://github.com/agronholm/sphinx-autodoc-typehints/issues/15
    # NOTE: sphinx_autodoc_typehints automatically strips type annotations
    # from the function signature and inserts them into the docstring.
    # This avoids duplication and looks much cleaner. (particularly
    # since type aliases get expanded and the trick below isn't working...)
    # Docstrings should avoid repeating type annotations already present in signatures.
    'sphinx.ext.duration',
    'sphinx.ext.doctest',
    'sphinx.ext.autodoc',
    'sphinx.ext.autosummary',
    'sphinx.ext.intersphinx',
]

intersphinx_mapping = {
    'python': ('https://docs.python.org/3/', None),
    'sphinx': ('https://www.sphinx-doc.org/en/master/', None),
    'numpy': ('https://numpy.org/doc/stable/', None),
}
intersphinx_disabled_domains = ['std']

# See https://myst-parser.readthedocs.io/en/latest/syntax/optional.html#auto-generated-header-anchors
myst_heading_anchors = 6
# Unbelievably, this is not enabled by default.
# See https://github.com/executablebooks/MyST-Parser/blob/master/CHANGELOG.md#0170---2022-02-11

autodoc_default_options = {
    'members': True,
    'member-order': 'bysource',
    'special-members': '__init__',
    'undoc-members': True,
}


# See https://www.sphinx-doc.org/en/master/usage/extensions/autodoc.html#confval-autodoc_type_aliases
# See https://www.sphinx-doc.org/en/master/usage/extensions/napoleon.html#confval-napoleon_type_aliases
# The sphinx autodoc documentation claims type aliases defined in lang/aliases.py
# can be added to autodoc_type_aliases instead of showing their expansions.
# The automatic alias expansion is disabled until it works reliably.
autodoc_type_aliases: Dict[str, str] = {
}
napoleon_use_param = True
napoleon_preprocess_types = True  # `optional` in a type is a keyword, never a cross-reference
napoleon_type_aliases: Dict[str, str] = {
}

# Add any paths that contain templates here, relative to this directory.
templates_path = ['_templates']

# List of patterns, relative to source directory, that match files and
# directories to ignore when looking for source files.
# This pattern also affects html_static_path and html_extra_path.
building_pdf = os.environ.get('SOPHIOS_BUILD_PDF') == '1'

# LMS/ holds course downloads and a README that GitHub shows; it is not a page of this site.
exclude_patterns = ['_build', 'Thumbs.db', '.DS_Store', 'LMS']
if building_pdf:
    exclude_patterns.append('index.md')
else:
    # landing.md re-includes the landing page for the PDF, whose root is a bare toctree.
    exclude_patterns += ['pdf_index.rst', 'landing.md']


# -- Options for HTML output -------------------------------------------------

# The regular documentation site keeps the RTD-facing theme. The PDF build uses
# Sphinx's minimal theme plus a dedicated print stylesheet so the generated
# document reads like a native PDF instead of a captured web page.
if building_pdf:
    html_theme = 'basic'
    html_css_files = ['pdf.css']
else:
    html_theme = 'alabaster'
    html_css_files = []
html_context = {'building_pdf': building_pdf}

# Add any paths that contain custom static files (such as style sheets) here,
# relative to this directory. They are copied after the builtin static files,
# so a file named "default.css" will overwrite the builtin "default.css".
html_static_path = ['_static']


# -- Tables rendered from the code -------------------------------------------
# docs/nextflow.md shows src/sophios/lang/cwl_fields.py's table and docs/error_codes.md the catalog of
# src/sophios/lang/error_codes.py and docs/cli-reference.md the flags of src/sophios/cli.py, each where the page
# holds its marker (`_RENDERED`).

# Where a class's fields are written, for a class whose name does not say.
_NF_SUPPORT_PLACES = {
    'WorkflowStep': 'a workflow step',
    'WorkflowStepInput': "an entry of a step's `in`",
    'WorkflowInputParameter': 'a workflow input',
    'InputArraySchema': "a workflow input's array type",
    'WorkflowOutputParameter': 'a workflow output',
    'OutputArraySchema': "a workflow output's array type",
    'CommandInputParameter': 'a tool input',
    'CommandInputArraySchema': "a tool input's array type",
    'CommandLineBinding': 'an `inputBinding`, or an `arguments` entry',
    'CommandOutputParameter': 'a tool output',
    'CommandOutputBinding': 'an `outputBinding`',
    'Dirent': 'an entry of an `InitialWorkDirRequirement` listing',
    'EnvironmentDef': 'an `envDef` entry of an `EnvVarRequirement`',
}


def _table(head: str, rows: list[tuple[str, ...]]) -> list[str]:
    columns = head.split(' | ')
    return [f'| {head} |', '|' + '---|' * len(columns), *(f"| {' | '.join(row)} |" for row in rows)]


def _noted(row: Any) -> str:
    """A row's note, and for a rejected field the code a refusal of it carries (docs/error_codes.md)."""
    return row.note if row.code is None else f'{row.note} (`{row.code}`)'


# pylint: disable-next=too-many-locals
def nf_support_markdown() -> str:
    """The support table as Markdown: a summary line, then one table per class."""
    from collections import Counter  # pylint: disable=import-outside-toplevel
    from sophios.lang import SUPPORT_MATRIX, Support  # pylint: disable=import-outside-toplevel
    # pylint: disable-next=import-outside-toplevel
    from sophios.lang.cwl_fields import FIELDS, REQUIREMENT_CLASSES, State

    native = Counter(FIELDS[cwl_class][name].state for cwl_class, rows in SUPPORT_MATRIX.items()
                     for name, support in rows.items() if support is Support.NATIVE)
    lines = [
        f'Of the {native.total()} fields Sophios supports natively, the Nextflow target lowers '
        f'{native[State.LOWERED]}, uses {native[State.COMPILE_TIME]} at compile time only, and rejects '
        f'{native[State.REJECTED]}.',
    ]
    requirements = {name for classes in REQUIREMENT_CLASSES.values() for name in classes}
    for cwl_class, rows in FIELDS.items():
        if cwl_class in requirements:
            continue
        place = _NF_SUPPORT_PLACES.get(cwl_class)
        lines += ['', f'### `{cwl_class}`' + (f', {place}' if place else ''), '']
        if (sophios := SUPPORT_MATRIX.get(cwl_class)) is None:
            lines += _table('Field | Nextflow | Note', [
                (f'`{name}`', row.state, _noted(row)) for name, row in rows.items()])
        else:
            lines += _table('Field | Sophios | Nextflow | Note', [
                (f'`{name}`', sophios[name], row.state, _noted(row)) for name, row in rows.items()])
    for level, classes in REQUIREMENT_CLASSES.items():
        tool = level == 'CommandLineTool'
        lines += ['', f'### Requirement and hint classes of a `{level}`' + ('' if tool else ' or a step'), '']
        lines += _table('Class | Nextflow | Note', [
            (f'`{name}`', row.state, _noted(row)) for name, row in classes.items()])
        lines += ['', 'Any other class is rejected.' if tool else
                  'Any other class is inherited by each tool step inside, and lowered or rejected as the same '
                  'entry written on its tool.']
    for cwl_class, rows in FIELDS.items():
        if cwl_class in requirements:
            lines += ['', f'### `{cwl_class}` fields', '']
            lines += _table('Field | Nextflow | Note', [
                (f'`{name}`', row.state, _noted(row)) for name, row in rows.items()])
    return '\n'.join(lines) + '\n'


def error_code_markdown() -> str:
    """The catalog of error codes as Markdown: one row per code, in the order the codes are declared."""
    from sophios.lang.error_codes import EXPLANATIONS  # pylint: disable=import-outside-toplevel

    return '\n'.join(_table('Code | Kind | Meaning | Fix', [
        (f'`{code}`', explanation.kind, explanation.meaning, explanation.fix)
        for code, explanation in EXPLANATIONS.items()])) + '\n'


def cli_flag_markdown() -> str:
    """One table per argument group of the `sophios` command's parser, in the parser's order."""
    from sophios.cli import neutral, parser, target_options  # pylint: disable=import-outside-toplevel

    def default(action: Any) -> str:
        value = action.default
        if action.nargs == 0:
            return 'off'
        if value in ('', None):
            return ''
        if value == str(Path.home()):
            return 'your home directory'
        if value == sys.maxsize:
            return 'unlimited'
        return f"`{' '.join(map(str, value)) if isinstance(value, list) else value}`"

    lines: list[str] = []
    for group in (neutral, *target_options.values()):
        if group._group_actions:  # pylint: disable=protected-access
            lines += ['', f'### {group.title}', '', *_table('Flag | Default | Effect', [
                (f'`{parser._get_formatter()._format_action_invocation(action)}`',  # pylint: disable=protected-access
                 default(action), ' '.join((action.help or '').split()))
                for action in group._group_actions])]  # pylint: disable=protected-access
    return '\n'.join(lines) + '\n'


# Per page, the marker it holds and the table Sphinx renders there from the code.
_RENDERED = {
    'nextflow': ('<!-- nf-support-table -->', nf_support_markdown),
    'error_codes': ('<!-- error-code-table -->', error_code_markdown),
    'cli-reference': ('<!-- cli-flag-tables -->', cli_flag_markdown),
}


def _render_tables(_app: Sphinx, docname: str, source: list[str]) -> None:
    if docname in _RENDERED:
        marker, render = _RENDERED[docname]
        if marker not in source[0]:
            raise ValueError(f'docs/{docname}.md has no {marker} for its table')
        source[0] = source[0].replace(marker, render())


def setup(app: Sphinx) -> None:
    """Render each table that is held in the code into its page as Sphinx reads it."""
    app.connect('source-read', _render_tables)
    if building_pdf:  # the PDF's contents go one level deeper than the site's
        app.connect('include-read', lambda app, rel, parent, content: content.__setitem__(
            0, content[0].replace(':maxdepth: 1', ':maxdepth: 2')))
