"""REQ-062: `omni update` asks --source which files it manages, and --source may be a git URL.

Each test builds a throwaway source checkout (a git repo with a stub make_ai.py) and a target workspace, so nothing
touches this repository. Stdlib only:

    python3 -m unittest tests.test_update_source -v
"""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import make_ai as ma  # noqa: E402

STUB_WITH_MANIFEST = """import json, sys
if sys.argv[1:] == ["_manifest"]:
    print(json.dumps({MANIFEST}))
    sys.exit(0)
sys.exit(2)
"""
STUB_WITHOUT_MANIFEST = "import sys\nsys.exit(2)  # predates `_manifest`: argparse would reject it\n"


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=cwd, capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def _update_args(source: str, **extra: object) -> argparse.Namespace:
    values = {"source": source, "include_legal": False, "include_presentation": False, "dry_run": False, "bootstrap": False}
    values.update(extra)
    return argparse.Namespace(**values)


class UpdateFixture(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / "source"
        self.target = Path(tmp.name) / "target"
        self.source.mkdir()
        self.target.mkdir()
        _git(self.source, "init", "-q")

    def commit_source(self, files: dict[str, str]) -> str:
        for rel, text in files.items():
            path = self.source / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        _git(self.source, "add", "-A")
        _git(self.source, "commit", "-q", "-m", "c")
        return _git(self.source, "rev-parse", "HEAD")

    def track(self, ref: str) -> None:
        (self.target / ".ai").mkdir(exist_ok=True)
        (self.target / ma.OMNI_VERSION_FILE).write_text(json.dumps({"source": "x", "ref": ref}), encoding="utf-8")

    def run_update(self, args: argparse.Namespace, source_root: Path | None = None, recorded: str | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = ma._run_update(args, source_root or self.source, self.target, recorded)  # noqa: SLF001
        return code, out.getvalue(), err.getvalue()


class TestManifestCommand(unittest.TestCase):
    def test_manifest_prints_only_json_with_every_list(self) -> None:
        result = subprocess.run([sys.executable, str(ROOT / "make_ai.py"), "_manifest"], cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads(result.stdout)
        self.assertEqual(manifest["template_managed_files"], list(ma.TEMPLATE_MANAGED_FILES))
        self.assertEqual(manifest["adoption_legal_files"], list(ma.ADOPTION_LEGAL_FILES))
        self.assertEqual(manifest["adoption_presentation_files"], list(ma.ADOPTION_PRESENTATION_FILES))
        self.assertEqual(manifest["update_skill_files"], list(ma.UPDATE_SKILL_FILES))

    def test_manifest_is_hidden_from_the_cli(self) -> None:
        self.assertNotIn("_manifest", ma.build_parser().format_help())


class TestSourceManifest(UpdateFixture):
    def test_update_merges_a_file_only_the_source_knows_about(self) -> None:
        base = self.commit_source({"make_ai.py": STUB_WITHOUT_MANIFEST})
        self.track(base)
        manifest = json.dumps({"template_managed_files": ["docs/new-upstream.md"]})
        self.commit_source({"make_ai.py": STUB_WITH_MANIFEST.replace("{MANIFEST}", repr(json.loads(manifest))),
                            "docs/new-upstream.md": "new\n"})
        self.assertNotIn("docs/new-upstream.md", ma.TEMPLATE_MANAGED_FILES)
        code, out, err = self.run_update(_update_args(str(self.source)))
        self.assertEqual(code, 0, out + err)
        self.assertIn("added: docs/new-upstream.md", out)
        self.assertEqual((self.target / "docs/new-upstream.md").read_text(encoding="utf-8"), "new\n")
        self.assertNotIn("predates", out)

    def test_a_source_without_the_command_falls_back_to_the_built_in_list(self) -> None:
        self.commit_source({"make_ai.py": STUB_WITHOUT_MANIFEST})
        self.assertIsNone(ma.fetch_source_manifest(self.source))
        with mock.patch.object(ma, "fetch_source_manifest", return_value=None), redirect_stdout(io.StringIO()):
            files = ma.update_file_list(_update_args(str(self.source)), self.source, self.target)
        self.assertEqual(files, list(dict.fromkeys(ma.TEMPLATE_MANAGED_FILES)))

    def test_fallback_says_why(self) -> None:
        base = self.commit_source({"make_ai.py": STUB_WITHOUT_MANIFEST})
        self.track(base)
        code, out, err = self.run_update(_update_args(str(self.source), dry_run=True))
        self.assertIn("predates the `_manifest` command", out)

    def test_unsafe_manifest_paths_are_dropped(self) -> None:
        bad = {"template_managed_files": ["ok.md", "../escape.md", "/abs.md", "C:/win.md", "a/../../b", 7]}
        self.commit_source({"make_ai.py": STUB_WITH_MANIFEST.replace("{MANIFEST}", repr(bad))})
        err = io.StringIO()
        with redirect_stderr(err):
            manifest = ma.fetch_source_manifest(self.source)
        self.assertEqual(manifest["template_managed_files"], ["ok.md"])
        self.assertIn("../escape.md", err.getvalue())

    def test_legal_and_skill_lists_come_from_the_source(self) -> None:
        listed = {"template_managed_files": ["a.md"], "adoption_legal_files": ["LEGAL.md"], "update_skill_files": [".claude/skills/x/SKILL.md"]}
        self.commit_source({"make_ai.py": STUB_WITH_MANIFEST.replace("{MANIFEST}", repr(listed))})
        (self.target / "CLAUDE.md").write_text("# x\n", encoding="utf-8")
        files = ma.update_file_list(_update_args(str(self.source), include_legal=True), self.source, self.target)
        self.assertEqual(files, ["a.md", "LEGAL.md", ".claude/skills/x/SKILL.md"])


class TestRemoteSource(UpdateFixture):
    def test_url_detection(self) -> None:
        for url in ("https://github.com/o/r", "http://h/r.git", "ssh://git@h/r", "git://h/r", "file:///tmp/r", "git@github.com:o/r.git"):
            self.assertTrue(ma._is_remote_git_url(url), url)  # noqa: SLF001
        for path in ("C:\\dev\\OmniEngineering", "C:/dev/OmniEngineering", "../OmniEngineering", "/srv/omni", "-oProxyCommand=x@h:y"):
            self.assertFalse(ma._is_remote_git_url(path), path)  # noqa: SLF001

    def test_a_local_path_is_used_in_place(self) -> None:
        with ma.resolve_update_source(str(self.source)) as resolved:
            self.assertEqual(resolved, self.source.resolve())
        self.assertTrue(self.source.is_dir())

    def test_a_url_is_cloned_with_full_history_and_removed_afterwards(self) -> None:
        first = self.commit_source({"a.md": "1\n"})
        self.commit_source({"a.md": "2\n"})
        out = io.StringIO()
        with mock.patch.object(ma, "_is_remote_git_url", return_value=True), redirect_stdout(out):
            with ma.resolve_update_source(str(self.source)) as clone:
                self.assertIsNotNone(clone)
                self.assertEqual((clone / "a.md").read_text(encoding="utf-8"), "2\n")
                self.assertEqual(ma.git_show_file(clone, first, "a.md"), "1\n")  # the merge base is reachable
                kept = clone
        self.assertFalse(kept.exists())

    def test_a_failed_clone_reports_and_yields_none(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err), ma.resolve_update_source("file:///" + str(self.target / "missing").replace("\\", "/")) as clone:
            self.assertIsNone(clone)
        self.assertIn("Failed to clone update source", err.getvalue())

    def test_run_update_returns_1_when_the_clone_fails(self) -> None:
        with mock.patch.object(ma, "resolve_update_source") as resolve, redirect_stderr(io.StringIO()):
            resolve.return_value.__enter__.return_value = None
            self.assertEqual(ma.run_update(_update_args("https://example.invalid/r")), 1)

    def test_the_url_not_the_temporary_clone_is_recorded(self) -> None:
        base = self.commit_source({"make_ai.py": STUB_WITHOUT_MANIFEST})
        self.track(base)
        code, out, err = self.run_update(_update_args("https://example.invalid/omni"), recorded="https://example.invalid/omni")
        self.assertEqual(code, 0, out + err)
        recorded = json.loads((self.target / ma.OMNI_VERSION_FILE).read_text(encoding="utf-8"))
        self.assertEqual(recorded["source"], "https://example.invalid/omni")
        self.assertEqual(recorded["ref"], base)


if __name__ == "__main__":
    unittest.main()
