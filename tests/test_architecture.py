"""docs/ARCHITECTURE.md stays true to the code: every module is in it, and every module,
test file and function it names exists."""

from __future__ import annotations

import ast
import importlib
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOC = (ROOT / "docs" / "ARCHITECTURE.md").read_text()
SRC = ROOT / "src" / "amoeba"
MODULES = sorted(p.stem for p in SRC.glob("*.py") if p.name != "__init__.py")
CODE = re.findall(r"`([^`\n]+)`", DOC)
FILES = sorted({c for c in CODE if re.fullmatch(r"[\w/]+\.py", c)})
NAMES = sorted({c for c in CODE if re.fullmatch(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)+", c)
                and c.split(".")[0] in MODULES and c not in FILES and c != "config.toml"})


def resolve(dotted: str) -> object:
    """Look up a name like `repl.Repl.send` in amoeba.

    Args:
        dotted: The module name, then attributes, separated by dots.

    Returns:
        The object it names.
    """
    module, *attrs = dotted.split(".")
    obj = importlib.import_module(f"amoeba.{module}")
    for attr in attrs:
        obj = getattr(obj, attr)
    return obj


@pytest.mark.parametrize("module", MODULES)
def test_every_module_is_in_the_doc(module):
    """Each module in src/amoeba is described in the doc."""
    assert f"`{module}.py`" in DOC, f"add {module}.py to docs/ARCHITECTURE.md"


@pytest.mark.parametrize("name", FILES)
def test_named_files_exist(name):
    """Each module or test file the doc names exists."""
    path = Path(name)
    candidates = [ROOT / path, SRC / path.name, ROOT / "tests" / path.name]
    assert any(p.is_file() for p in candidates), f"docs/ARCHITECTURE.md names missing {name}"


@pytest.mark.parametrize("name", NAMES)
def test_named_functions_exist(name):
    """Each function, class or constant the doc names exists."""
    try:
        resolve(name)
    except AttributeError:
        pytest.fail(f"docs/ARCHITECTURE.md names {name}, which no longer exists")


def test_the_doc_names_code_to_check():
    """The checks above find names in the doc, so a change in its style can't hide them."""
    assert len(FILES) > 20 and len(NAMES) > 50


def test_module_diagram_matches_imports():
    """Check both directions of the module map, including imports inside commands."""
    diagram = DOC.split("## Modules\n", 1)[1].split("```mermaid", 1)[1].split("```", 1)[0]
    nodes = re.findall(r'^\s*(\w+)\["(\w+)\.py', diagram, re.M)
    assert set(nodes) == {(name, name) for name in MODULES}
    arrows = {(a, b) for a, b in re.findall(r"^\s*(\w+) --> (\w+)", diagram, re.M)
              if a in MODULES and b in MODULES}
    imports = set()
    for name in MODULES:
        tree = ast.parse((SRC / f"{name}.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                paths = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    base = f"amoeba.{base}".rstrip(".")
                paths = [f"{base}.{alias.name}" for alias in node.names]
            else:
                continue
            for path in paths:
                if path.startswith("amoeba."):
                    target = path.split(".")[1]
                    if target in MODULES and target not in {"config", "private"}:
                        imports.add((name, target))
    assert arrows == imports
    assert not ({("generation", "repl"), ("lifecycle", "repl")} & imports)
