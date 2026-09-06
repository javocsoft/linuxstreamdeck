"""What the package ships, and what the website says it ships.

Not a feature suite. Both rules here are maintained by hand in two places at
once, and both fail silently when they drift:

- The action catalogues are imported by name in `app.py` and again in
  `landing/generate.py`. Add a ninth catalogue to the first and forget the
  second, and the application works perfectly while the website quietly drops
  a whole category. `landing/check.mjs` cannot see it: that check compares
  `index.html` against `app.js`, and both are built from the same already
  incomplete `actions.json`.

- Every asset directory needs its own `package-data` pattern in
  `pyproject.toml`. A game whose sounds are not declared installs without
  them, and only an installed package shows it - the test suite runs from the
  source tree, where the files are present either way.

This is the same shape of bug that has already been fixed twice in this
project by replacing a hand-written list with an enumeration: the font paths
in `core/fonts.py` and the GStreamer libraries in the AppImage build. These
two lists cannot be enumerated away, so they are pinned instead.
"""

from __future__ import annotations

import ast
import fnmatch
import re
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "linuxstreamdeck"


def _modules_registering_actions() -> set[str]:
    """Every module whose import puts actions in the registry.

    Found by looking for the decorator rather than by reading a list, which is
    the whole point: a new catalogue is discovered here without anyone
    remembering to add it.
    """
    found = set()
    for path in PACKAGE.rglob("*.py"):
        if re.search(r"^@register\b", path.read_text(encoding="utf-8"), re.M):
            found.add(str(path.relative_to(PACKAGE).with_suffix("")))
    return found


class ActionCatalogueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.modules = _modules_registering_actions()
        self.assertTrue(self.modules, "no action catalogue was found; the test is blind")

    def _imported_modules(self, source: Path) -> set[str]:
        """Every module the file really imports, read from its syntax tree.

        Matching module names as text was the first attempt and it is worthless:
        removing `from .twitch import actions` from app.py left the words
        "twitch" and "actions" in other imports, so the check passed while the
        catalogue was gone. Mutation testing caught it; the parser cannot be
        fooled the same way.
        """
        tree = ast.parse(source.read_text(encoding="utf-8"))
        modules: set[str] = set()

        def normalise(dotted: str) -> str:
            return dotted.removeprefix("linuxstreamdeck.").removeprefix("linuxstreamdeck")

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                base = normalise((node.module or "").lstrip("."))
                for alias in node.names:
                    modules.add(f"{base}.{alias.name}".strip("."))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    modules.add(normalise(alias.name))
        return modules

    def _assert_all_imported(self, source: Path, what: str) -> None:
        imported = self._imported_modules(source)
        missing = sorted(
            m for m in self.modules if m.replace("/", ".") not in imported
        )
        self.assertEqual(
            missing, [],
            f"{what} does not import these action catalogues, so their actions "
            f"are missing from what it produces: {missing}",
        )

    def test_the_application_imports_every_catalogue(self) -> None:
        self._assert_all_imported(PACKAGE / "app.py", "app.py")

    def test_the_website_generator_imports_every_catalogue(self) -> None:
        """Otherwise the site silently publishes an incomplete action list."""
        self._assert_all_imported(
            ROOT / "landing" / "generate.py", "landing/generate.py"
        )


class PackageDataTests(unittest.TestCase):
    def test_every_bundled_asset_has_a_pattern(self) -> None:
        """An asset with no pattern is absent from the installed package."""
        config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        patterns = config["tool"]["setuptools"]["package-data"]["linuxstreamdeck"]

        uncovered = sorted(
            str(path.relative_to(PACKAGE))
            for path in (PACKAGE / "assets").rglob("*")
            if path.is_file() and "__pycache__" not in path.parts
            and not any(
                fnmatch.fnmatch(str(path.relative_to(PACKAGE)), p) for p in patterns
            )
        )
        self.assertEqual(
            uncovered, [],
            "these files live under assets/ but match no package-data pattern "
            "in pyproject.toml, so they will not be installed: "
            f"{uncovered[:10]}",
        )

    def test_no_pattern_points_at_nothing(self) -> None:
        """A pattern matching nothing is a directory that was renamed or removed."""
        config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        patterns = config["tool"]["setuptools"]["package-data"]["linuxstreamdeck"]
        every = [str(p.relative_to(PACKAGE)) for p in PACKAGE.rglob("*") if p.is_file()]

        dead = [p for p in patterns if not any(fnmatch.fnmatch(f, p) for f in every)]
        self.assertEqual(
            dead, [], f"these package-data patterns match no file: {dead}"
        )


if __name__ == "__main__":
    unittest.main()
