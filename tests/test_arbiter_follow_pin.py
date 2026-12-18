"""Tests for following the Arbiter pin (REQ-068): an adopter whose Arbiter was recorded from Arbiter's
own repository at an older commit moves to the pin the current template carries -- through
`omni arbiter update` and `sync` with no --source, through `omni update` reinstalling afterwards, and
with a doctor warning while it lags. A local checkout, a fork or an explicit --source is left alone.
Nothing real runs: pip, subprocess.run and the installed-package lookups are stubbed. Stdlib only.
Run with:

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import make_ai as ma  # noqa: E402

OLD = "c" * 40
OLD_SOURCE = f"git+{ma.ARBITER_REPO_URL}@{OLD}"
FORK_SOURCE = f"git+https://github.com/someone/arbiter@{OLD}"


class FakeCompleted:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode, self.stdout, self.stderr = returncode, "", ""


def write_record(root: Path, source: str | None) -> Path:
    path = root / ".ai" / "omni-version.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict = {"ref": "x"}
    if source is not None:
        payload["arbiter"] = {"source": source, "version": "0.1.0"}
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class TestWhichSourcesFollowThePin(unittest.TestCase):
    def test_the_official_repository_at_an_older_commit_moves_to_the_pin(self):
        self.assertEqual(ma.arbiter_source_behind_pin(OLD_SOURCE), ma.ARBITER_DEFAULT_SOURCE)

    def test_the_official_repository_without_a_commit_moves_to_the_pin(self):
        self.assertEqual(ma.arbiter_source_behind_pin(f"git+{ma.ARBITER_REPO_URL}.git"), ma.ARBITER_DEFAULT_SOURCE)

    def test_the_pin_itself_stays(self):
        self.assertIsNone(ma.arbiter_source_behind_pin(ma.ARBITER_DEFAULT_SOURCE))

    def test_a_fork_a_checkout_and_a_package_spec_are_left_alone(self):
        for source in (FORK_SOURCE, "../arbiter", "arbiter-eval==0.1.0"):
            self.assertIsNone(ma.arbiter_source_behind_pin(source), source)


class TestArbiterUpdateFollowsThePin(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_update(self, **overrides) -> tuple[int, str, list]:
        values = dict(target=str(self.root), source=None, ref=None, keep_rule=True, squash=False,
                      force=False, skip_pip=False, dry_run=False)
        values.update(overrides)
        ran: list = []
        out = io.StringIO()

        def fake_run(command, cwd, timeout):
            ran.append(command)
            return 0, ""

        with redirect_stdout(out), redirect_stderr(io.StringIO()), \
                mock.patch.object(ma, "_arbiter_run", side_effect=fake_run), \
                mock.patch.object(ma, "installed_arbiter_commit", return_value=OLD), \
                mock.patch.object(ma, "installed_arbiter_version", return_value="0.1.0"):
            code = ma.run_arbiter_update(argparse.Namespace(**values))
        return code, out.getvalue(), ran

    def recorded_source(self) -> str:
        return json.loads((self.root / ".ai" / "omni-version.json").read_text(encoding="utf-8"))["arbiter"]["source"]

    def test_an_older_recorded_commit_is_reinstalled_at_the_pin_and_re_recorded(self):
        write_record(self.root, OLD_SOURCE)
        code, out, ran = self.run_update()
        self.assertEqual(code, 0, out)
        self.assertIn(f"Following the template pin: {OLD_SOURCE} -> {ma.ARBITER_DEFAULT_SOURCE}", out)
        self.assertEqual(len(ran), 2, ran)  # a commit move: --force-reinstall --no-deps, then a normal install
        self.assertIn("--force-reinstall", ran[0])
        self.assertTrue(any(ma.ARBITER_PINNED_COMMIT in part for part in ran[1]), ran[1])
        self.assertEqual(self.recorded_source(), ma.ARBITER_DEFAULT_SOURCE)

    def test_a_fork_is_reinstalled_from_the_fork(self):
        write_record(self.root, FORK_SOURCE)
        code, out, ran = self.run_update()
        self.assertEqual(code, 0, out)
        self.assertNotIn("Following the template pin", out)
        self.assertEqual(self.recorded_source(), FORK_SOURCE)

    def test_an_explicit_source_wins_over_the_pin(self):
        write_record(self.root, OLD_SOURCE)
        code, out, _ = self.run_update(source=OLD_SOURCE)
        self.assertEqual(code, 0, out)
        self.assertNotIn("Following the template pin", out)
        self.assertEqual(self.recorded_source(), OLD_SOURCE)


class TestArbiterSyncFollowsThePin(unittest.TestCase):
    def test_sync_in_pip_mode_follows_the_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_record(root, OLD_SOURCE)
            args = argparse.Namespace(target=str(root), source=None, branch="main", skip_baseline=True, dry_run=True)
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()), \
                    mock.patch.object(ma, "installed_arbiter_commit", return_value=OLD):
                ma.run_arbiter_sync(args)
        self.assertIn(f"Following the template pin: {OLD_SOURCE} -> {ma.ARBITER_DEFAULT_SOURCE}", out.getvalue())


class TestOmniUpdateReinstallsArbiter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "make_ai.py").write_text("# the updated template\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def after_update(self, dry_run: bool = False, returncode: int = 0) -> tuple[str, str, list]:
        calls: list = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs.get("cwd")))
            return FakeCompleted(returncode)

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(ma.subprocess, "run", side_effect=fake_run):
            ma._arbiter_after_update(self.root, dry_run)
        return out.getvalue(), err.getvalue(), calls

    def test_the_new_make_ai_runs_arbiter_update_keeping_the_rule(self):
        write_record(self.root, OLD_SOURCE)
        _, _, calls = self.after_update()
        self.assertEqual(len(calls), 1)
        command, cwd = calls[0]
        self.assertEqual(command[1:], [str(self.root / "make_ai.py"), "arbiter", "update", "--keep-rule"])
        self.assertEqual(Path(cwd), self.root)

    def test_a_dry_run_runs_nothing(self):
        write_record(self.root, OLD_SOURCE)
        out, _, calls = self.after_update(dry_run=True)
        self.assertEqual(calls, [])
        self.assertIn("would run `./omni arbiter update --keep-rule`", out)

    def test_no_recorded_arbiter_means_nothing_to_do(self):
        write_record(self.root, None)
        out, _, calls = self.after_update()
        self.assertEqual((out, calls), ("", []))

    def test_a_vendored_subtree_is_skipped(self):
        write_record(self.root, OLD_SOURCE)
        (self.root / "arbiter").mkdir()
        (self.root / "arbiter" / "pyproject.toml").write_text("", encoding="utf-8")
        out, _, calls = self.after_update()
        self.assertEqual(calls, [])
        self.assertIn("vendored arbiter/ subtree", out)

    def test_a_fork_is_left_alone(self):
        write_record(self.root, FORK_SOURCE)
        out, _, calls = self.after_update()
        self.assertEqual(calls, [])
        self.assertIn("left alone", out)

    def test_run_update_calls_it_unless_skipped_or_make_ai_conflicts(self):
        body = (ROOT / "make_ai.py").read_text(encoding="utf-8").split("def _run_update(", 1)[1].split("\ndef ", 1)[0]
        self.assertIn("_arbiter_after_update(target_root, dry_run=False)", body)
        self.assertIn("_arbiter_after_update(target_root, dry_run=True)", body)
        self.assertIn('"make_ai.py" in conflicts', body)
        self.assertIn("skip_arbiter", body)

    def test_a_failed_reinstall_names_the_rerun_and_raises_nothing(self):
        write_record(self.root, OLD_SOURCE)
        _, err, calls = self.after_update(returncode=1)
        self.assertEqual(len(calls), 1)
        self.assertIn("template update itself is complete", err)
        self.assertIn("./omni arbiter update --keep-rule", err)


class TestDoctorPinCheck(unittest.TestCase):
    def check(self, source: str | None) -> ma.DoctorReport:
        info = {"ref": "x"} if source is None else {"ref": "x", "arbiter": {"source": source}}
        report = ma.DoctorReport()
        with mock.patch.object(ma, "read_omni_version_file", return_value=info):
            ma.validate_arbiter_pin(report)
        return report

    def test_a_record_behind_the_pin_warns_with_the_fix(self):
        report = self.check(OLD_SOURCE)
        self.assertEqual(len(report.warnings), 1)
        self.assertIn("behind the template pin", report.warnings[0])
        self.assertIn(OLD[:12], report.warnings[0])
        self.assertIn("omni arbiter update --keep-rule", report.warnings[0])

    def test_a_record_at_the_pin_passes(self):
        report = self.check(ma.ARBITER_DEFAULT_SOURCE)
        self.assertEqual((report.warnings, len(report.passed)), ([], 1))

    def test_a_fork_or_no_record_is_not_compared(self):
        for source in (FORK_SOURCE, None):
            report = self.check(source)
            self.assertEqual((report.warnings, report.passed), ([], []), source)


if __name__ == "__main__":
    unittest.main()
