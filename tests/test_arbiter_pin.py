"""Tests for the Arbiter pin (REQ-067): one pinned commit in make_ai.py that install, sync and CI all
take; `omni arbiter update --ref` moves it; installs include the parser (`ast` extra); and doctor warns
when the installed Arbiter lacks it. Nothing real runs: subprocess.run and shutil.which are stubbed.
Stdlib only. Run with:

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import make_ai as ma  # noqa: E402

COMMIT = "a" * 40
OTHER = "b" * 40


class FakeCompleted:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def update_args(target: Path, **overrides) -> argparse.Namespace:
    values = dict(target=str(target), source=None, ref=None, keep_rule=True, squash=False,
                  force=False, skip_pip=True, dry_run=False)
    values.update(overrides)
    return argparse.Namespace(**values)


class TestThePinIsOnePlace(unittest.TestCase):
    def test_the_default_source_is_the_repository_at_a_full_commit(self):
        self.assertRegex(ma.ARBITER_PINNED_COMMIT, r"^[0-9a-f]{40}$")
        self.assertEqual(ma.ARBITER_DEFAULT_SOURCE, f"git+{ma.ARBITER_REPO_URL}@{ma.ARBITER_PINNED_COMMIT}")

    def test_installs_include_the_parser_and_the_mcp_server(self):
        self.assertEqual(set(ma.ARBITER_PIP_EXTRAS.split(",")), {"mcp", "ast"})
        self.assertEqual(ma._arbiter_pip_command(ma.ARBITER_DEFAULT_SOURCE)[-1],
                         f"arbiter-eval[mcp,ast] @ {ma.ARBITER_DEFAULT_SOURCE}")

    def test_ci_reads_the_pin_from_make_ai_and_names_no_commit_of_its_own(self):
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("m.ARBITER_DEFAULT_SOURCE", ci)
        self.assertIsNone(re.search(r"paukennick/arbiter@[0-9a-f]{7,}", ci), "a second pin in ci.yml would drift")
        self.assertNotIn(ma.ARBITER_PINNED_COMMIT, ci)


class TestArbiterRunsOnEveryCell(unittest.TestCase):
    """REQ-069: Arbiter supports Python 3.10 (its REQ-040), so no CI cell skips doctor or the gate."""

    def test_no_step_is_conditional_on_the_python_version(self):
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertNotIn("steps.arbiter.outputs.supported", ci)
        self.assertNotIn("skipped on this interpreter", ci)

    def test_adopt_help_says_a_plain_adopt_leaves_the_rule_out(self):
        text = (ROOT / "make_ai.py").read_text(encoding="utf-8")
        self.assertIn("Without it, adopt leaves completion.arbiter_gate out", text)


class TestGitRefs(unittest.TestCase):
    def test_a_ref_is_split_off_only_after_the_last_slash(self):
        self.assertEqual(ma._split_git_ref("git+https://h/o/r@abc"), ("git+https://h/o/r", "abc"))
        self.assertEqual(ma._split_git_ref("git+https://h/o/r"), ("git+https://h/o/r", None))
        self.assertEqual(ma._split_git_ref("git+ssh://git@h/o/r"), ("git+ssh://git@h/o/r", None))
        self.assertEqual(ma._split_git_ref("git+ssh://git@h/o/r@v1"), ("git+ssh://git@h/o/r", "v1"))
        self.assertEqual(ma._split_git_ref("../arbiter"), ("../arbiter", None))

    def test_a_subtree_pull_gets_the_plain_url_not_the_pip_ref(self):
        self.assertEqual(ma._arbiter_git_source(ma.ARBITER_DEFAULT_SOURCE), ma.ARBITER_REPO_URL)

    def test_source_at_replaces_an_existing_ref(self):
        self.assertEqual(ma.arbiter_source_at("git+https://h/r@old", "new"), "git+https://h/r@new")


class TestPipCommands(unittest.TestCase):
    """pip keeps a same-version arbiter-eval built from another commit, so moving the
    commit is a no-deps force-reinstall followed by a normal install (REQ-067)."""

    SOURCE = f"git+https://h/r@{COMMIT}"

    def test_another_installed_commit_gets_a_forced_reinstall_then_a_normal_install(self):
        with mock.patch.object(ma, "installed_arbiter_commit", return_value=OTHER):
            first, second = ma._arbiter_pip_commands(self.SOURCE, upgrade=True)
        base = ma._arbiter_pip_command(self.SOURCE)
        self.assertEqual(first, base + ["--force-reinstall", "--no-deps"])
        self.assertEqual(second, base)

    def test_the_same_commit_is_one_ordinary_run(self):
        with mock.patch.object(ma, "installed_arbiter_commit", return_value=COMMIT):
            self.assertEqual(ma._arbiter_pip_commands(self.SOURCE, upgrade=True),
                             [ma._arbiter_pip_command(self.SOURCE) + ["--upgrade"]])

    def test_an_unpinned_source_keeps_the_plain_upgrade(self):
        with mock.patch.object(ma, "installed_arbiter_commit", return_value=OTHER):
            self.assertEqual(ma._arbiter_pip_commands("git+https://h/r", upgrade=True),
                             [ma._arbiter_pip_command("git+https://h/r") + ["--upgrade"]])


class TestUpdateRef(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write_template_script(self, commit: str = COMMIT) -> Path:
        script = self.root / "make_ai.py"
        script.write_text(f'X = 1\nARBITER_PINNED_COMMIT = "{commit}"\nY = 2\n', encoding="utf-8")
        return script

    def run_update(self, **overrides) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(ma, "installed_arbiter_version", return_value="0.1.0"):
            code = ma.run_arbiter_update(update_args(self.root, **overrides))
        return code, out.getvalue(), err.getvalue()

    def test_ref_moves_the_template_pin_and_nothing_else(self):
        script = self.write_template_script()
        code, out, _ = self.run_update(ref=OTHER)
        self.assertEqual(code, 0, out)
        self.assertEqual(script.read_text(encoding="utf-8"), f'X = 1\nARBITER_PINNED_COMMIT = "{OTHER}"\nY = 2\n')
        self.assertIn(f"Source: git+{ma.ARBITER_REPO_URL}@{OTHER}", out)

    def test_dry_run_says_it_would_move_the_pin_and_writes_nothing(self):
        script = self.write_template_script()
        code, out, _ = self.run_update(ref=OTHER, dry_run=True)
        self.assertEqual(code, 0)
        self.assertIn("would move ARBITER_PINNED_COMMIT", out)
        self.assertIn(COMMIT, script.read_text(encoding="utf-8"))

    def test_an_adopter_records_the_ref_and_keeps_its_copy_of_make_ai(self):
        script = self.write_template_script()
        version = self.root / ".ai" / "omni-version.json"
        version.parent.mkdir()
        version.write_text(json.dumps({"ref": "x"}), encoding="utf-8")
        code, out, _ = self.run_update(ref=OTHER)
        self.assertEqual(code, 0, out)
        self.assertIn(COMMIT, script.read_text(encoding="utf-8"))
        recorded = json.loads(version.read_text(encoding="utf-8"))["arbiter"]["source"]
        self.assertEqual(recorded, f"git+{ma.ARBITER_REPO_URL}@{OTHER}")

    def test_a_short_ref_is_not_written_into_the_template(self):
        script = self.write_template_script()
        code, _, err = self.run_update(ref="main")
        self.assertEqual(code, 1)
        self.assertIn("not a full commit id", err)
        self.assertIn(COMMIT, script.read_text(encoding="utf-8"))

    def test_a_branch_is_frozen_to_the_commit_pip_installed(self):
        script = self.write_template_script()
        with mock.patch.object(ma, "_arbiter_run", return_value=(0, "")), \
                mock.patch.object(ma, "installed_arbiter_commit", return_value=OTHER):
            code, out, _ = self.run_update(ref="main", skip_pip=False)
        self.assertEqual(code, 0, out)
        self.assertIn(f"ref main resolved to {OTHER}", out)
        self.assertIn(OTHER, script.read_text(encoding="utf-8"))

    def test_ref_needs_a_git_source(self):
        code, _, err = self.run_update(ref=OTHER, source="arbiter-eval==0.1.0")
        self.assertEqual(code, 1)
        self.assertIn("needs a git+ source", err)


PROBES_WITHOUT_PARSER = """  PROBE              CHECKS  DIMENSIONS   STATUS
  secrets                16  security     ready
  ast_metrics             3  quality      skip \u2014 missing python package: tree_sitter_language_pack
  lang_python            30  security     skip \u2014 missing python package: tree_sitter_language_pack
"""
PROBES_WITH_PARSER = """  PROBE              CHECKS  DIMENSIONS   STATUS
  secrets                16  security     ready
  lang_python            30  security     ready
"""


class TestDoctorParserCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        rulepack = self.root / ma.COMPLETION_RULEPACK_PATH
        rulepack.parent.mkdir(parents=True)
        rulepack.write_text(json.dumps({"rules": [{"id": ma.ARBITER_GATE_RULE_ID}]}), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, stdout: str) -> ma.DoctorReport:
        report = ma.DoctorReport()
        with mock.patch.object(ma.shutil, "which", return_value="/usr/bin/arbiter"), \
                mock.patch.object(ma.subprocess, "run", return_value=FakeCompleted(0, stdout)):
            ma.validate_arbiter_parser(report, self.root)
        return report

    def test_missing_parser_is_a_warning_naming_the_probes_and_the_fix(self):
        report = self.check(PROBES_WITHOUT_PARSER)
        self.assertEqual(len(report.warnings), 1)
        self.assertIn("2 probe(s) skip (ast_metrics, lang_python)", report.warnings[0])
        self.assertIn("arbiter-eval[ast]", report.warnings[0])

    def test_installed_parser_passes(self):
        report = self.check(PROBES_WITH_PARSER)
        self.assertEqual(report.warnings, [])
        self.assertEqual(len(report.passed), 1)

    def test_no_gate_rule_means_no_check(self):
        (self.root / ma.COMPLETION_RULEPACK_PATH).write_text(json.dumps({"rules": []}), encoding="utf-8")
        report = self.check(PROBES_WITHOUT_PARSER)
        self.assertEqual((report.warnings, report.passed), ([], []))


if __name__ == "__main__":
    unittest.main()
