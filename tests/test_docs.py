"""Documentation stays in sync with the code.

The Markdown files are read and checked against the argument parser, the
category table, the web routes and the test suite. These tests are offline and
cheap; they fail when a documented flag, category, method, route, test name or
relative link no longer exists.
"""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from darkcrawl import config  # noqa: E402
from darkcrawl.categorize import CATEGORIES  # noqa: E402

FLAG_RE = re.compile(r"(?<![\w-])(--[a-z0-9][a-z0-9-]*)")
COMMAND_RE = re.compile(r"([A-Z][A-Za-z0-9_]*)\.(test_[a-z0-9_]+)")
LINK_RE = re.compile(r"\]\(([^)]+)\)")
ROUTE_RE = re.compile(r'"(/[a-z0-9/_-]*)"')

DOCS = ("README.md", "docs/DATABASE.md", "docs/TRIAGE.md", "docs/SECURITY_ANALYSIS.md",
        "darkcrawl/web/README.md", "HISTORY.md", "docs/TESTS.md", "docs/CONFIG.md",
        "docs/TOR.md", "docs/CRAWLING.md", "docs/BENCHMARK.md")


def read(name):
    return (ROOT / name).read_text(encoding="utf-8")


def source_flags(name):
    """Every long option literal defined in a module (not its help text)."""
    return set(re.findall(r'"(?P<flag>--[a-z0-9][a-z0-9-]*)"', read(name)))


class TestDocumentedFlags(unittest.TestCase):
    def test_readme_flags_exist_in_the_cli(self):
        known = source_flags("darkcrawl/cli.py") | {"--die-with-parent"}
        missing = sorted(documented_flags(read("README.md")) - known)
        self.assertEqual(missing, [], "README documents flags the CLI does not define")

    def test_every_cli_flag_is_documented(self):
        documented = documented_flags(read("README.md"))
        # Browser flags live in browser.py; --die-with-parent is a bwrap argument.
        missing = sorted(source_flags("darkcrawl/cli.py") - documented)
        self.assertEqual(missing, [], "CLI flags missing from README.md")

    def test_explorer_readme_flags_exist_in_the_server(self):
        # The explorer README also names crawler flags it depends on
        # (--triage, --export-analysis), so both parsers are authoritative.
        known = source_flags("darkcrawl/web/server.py") | source_flags("darkcrawl/cli.py")
        missing = sorted(documented_flags(read("darkcrawl/web/README.md")) - known)
        self.assertEqual(missing, [], "explorer README documents flags the server lacks")


def documented_flags(text):
    return set(FLAG_RE.findall(text))


class TestDocumentedValues(unittest.TestCase):
    def test_categories_are_listed(self):
        triage = read("docs/TRIAGE.md")
        missing = [key for key in CATEGORIES if f"`{key}`" not in triage]
        self.assertEqual(missing, [], "categories missing from docs/TRIAGE.md")
        # README names them in prose, not as identifiers, so check the newest one.
        self.assertIn("gambling", read("README.md").lower())

    def test_category_methods_are_listed(self):
        database = read("docs/DATABASE.md")
        for method in ("rules", "redirect", "clone", "neighbours", "manual", "none"):
            self.assertIn(f"`{method}`", database, f"method {method!r} missing from docs/DATABASE.md")

    def test_connect_timeout_matches_config(self):
        seconds = f"{config.LIGHT_CONNECT_TIMEOUT} s"
        for name in ("docs/CRAWLING.md", "docs/TRIAGE.md", "docs/SECURITY_ANALYSIS.md"):
            self.assertIn(seconds, read(name), f"{name} does not state the real timeout")

    def test_version_has_one_source(self):
        import darkcrawl
        self.assertIn(f'version = "{darkcrawl.__version__}"', read("pyproject.toml"),
                      "pyproject.toml and darkcrawl.__version__ disagree")

    def test_config_doc_lists_every_tunable(self):
        config_doc = read("docs/CONFIG.md")
        missing = sorted(name for name in config.TUNABLES if f"`{name}`" not in config_doc)
        self.assertEqual(missing, [], "tunables missing from docs/CONFIG.md")

    def test_config_example_lists_every_tunable(self):
        import tomllib
        example = tomllib.loads(read("config.example.toml"))
        self.assertEqual(sorted(set(config.TUNABLES) - set(example)), [],
                         "tunables missing from config.example.toml")
        self.assertEqual(sorted(set(example) - set(config.TUNABLES)), [],
                         "config.example.toml lists unknown tunables")

    def test_every_test_module_is_mapped(self):
        modules = {path.stem for path in (ROOT / "tests").glob("test_*.py")}
        tests_doc = read("docs/TESTS.md")
        self.assertEqual(sorted(m for m in modules if m not in tests_doc), [],
                         "test modules missing from docs/TESTS.md")


class TestDocumentedRoutes(unittest.TestCase):
    def test_every_server_route_is_documented(self):
        server = read("darkcrawl/web/server.py")
        documented = read("darkcrawl/web/README.md")
        routes = {r for r in ROUTE_RE.findall(server) if r.startswith(("/api/", "/report"))}
        missing = sorted(
            route for route in routes
            if route not in documented
            and not any(other.startswith(route) for other in routes if other != route)
        )
        self.assertEqual(missing, [], "routes missing from darkcrawl/web/README.md")


class TestDocumentedTests(unittest.TestCase):
    def test_named_tests_still_exist(self):
        security = read("docs/SECURITY_ANALYSIS.md")
        sources = {path: path.read_text(encoding="utf-8")
                   for path in (ROOT / "tests").glob("test_*.py")}
        missing = []
        for cls, method in COMMAND_RE.findall(security):
            if not any(f"def {method}" in text and f"class {cls}" in text
                       for text in sources.values()):
                missing.append(f"{cls}.{method}")
        self.assertEqual(missing, [], "docs/SECURITY_ANALYSIS.md names tests that do not exist")

    def test_named_test_files_exist(self):
        for name in re.findall(r"tests/(test_[a-z0-9_]+)\.py", read("docs/SECURITY_ANALYSIS.md")):
            self.assertTrue((ROOT / "tests" / f"{name}.py").exists(), name)


class TestRelativeLinks(unittest.TestCase):
    def test_relative_links_resolve(self):
        broken = []
        for name in DOCS:
            doc = ROOT / name
            for target in LINK_RE.findall(doc.read_text(encoding="utf-8")):
                if target.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                path = target.split("#", 1)[0]
                if path and not (doc.parent / path).resolve().exists():
                    broken.append(f"{name}: {target}")
        self.assertEqual(broken, [], "broken relative links in the documentation")

    def test_history_lists_the_documentation(self):
        history = read("HISTORY.md")
        for name in DOCS:
            if name != "HISTORY.md":
                self.assertIn(name, history)


if __name__ == "__main__":
    unittest.main()
