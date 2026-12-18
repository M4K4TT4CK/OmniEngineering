"""REQ-063: Arbiter's adjudications (`.arbiter/knowledge.json`) as attributes on the graph's finding nodes.

Reuses the REQ-043 findings fixture (hand-built code layer, minimal report.json). Stdlib only:

    python3 -m unittest tests.test_graph_verdicts -v
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import omni_graph as og  # noqa: E402
import omni_mcp as mcp  # noqa: E402
from test_graph_findings import FindingsFixture  # noqa: E402
from test_graph_layers import write  # noqa: E402

KNOWLEDGE = {
    "schema_version": 2,
    "adjudicated": {
        "f:aaa111": {"verdict": "true_positive", "reviewer": "alice", "at": "2026-12-01T10:00:00+00:00",
                     "entry_point": "review-interactive", "note": "real key, rotated"},
        "f:bbb222": "false_positive:generated code",  # schema 1: a bare string, no attribution
        "f:ddd444": {"verdict": "false_positive", "reviewer": "bob", "at": "2026-12-02T00:00:00+00:00", "entry_point": "feedback"},
        "f:zzz999": {"verdict": "true_positive", "reviewer": "carol"},  # not in the report
        "f:ccc333": {"verdict": "maybe", "reviewer": "dave"},  # not a verdict Arbiter records
    },
}


class VerdictFixture(FindingsFixture):
    def write_knowledge(self, data: object) -> None:
        write(self.root / og.ARBITER_KNOWLEDGE_PATH, data if isinstance(data, str) else json.dumps(data))


class TestVerdictAttributes(VerdictFixture):
    def setUp(self) -> None:
        super().setUp()
        self.write_knowledge(KNOWLEDGE)
        self.build()

    def test_a_schema_2_verdict_is_copied_onto_its_finding(self) -> None:
        attrs = self.graph.nodes["finding:f:aaa111"].attrs
        self.assertEqual(attrs["verdict"], "true_positive")
        self.assertEqual(attrs["verdict_reviewer"], "alice")
        self.assertEqual(attrs["verdict_at"], "2026-12-01T10:00:00+00:00")
        self.assertEqual(attrs["verdict_entry_point"], "review-interactive")
        self.assertEqual(attrs["verdict_note"], "real key, rotated")

    def test_a_schema_1_string_reads_as_unattributed(self) -> None:
        attrs = self.graph.nodes["finding:f:bbb222"].attrs
        self.assertEqual((attrs["verdict"], attrs["verdict_reviewer"], attrs["verdict_note"]), ("false_positive", "unattributed", "generated code"))
        self.assertNotIn("verdict_at", attrs)  # empty values are left out

    def test_unknown_verdicts_and_unadjudicated_findings_carry_nothing(self) -> None:
        for key in og._VERDICT_ATTR_KEYS:  # noqa: SLF001
            self.assertNotIn(key, self.graph.nodes["finding:f:ccc333"].attrs)

    def test_suppressed_findings_stay_out_even_with_a_verdict(self) -> None:
        self.assertNotIn("finding:f:ddd444", self.graph.nodes)
        self.assertNotIn("finding:f:zzz999", self.graph.nodes)
        self.assertEqual(self.finding_ids(), {"finding:f:aaa111", "finding:f:bbb222", "finding:f:ccc333"})

    def test_why_findings_and_the_mcp_tool_show_the_verdict(self) -> None:
        section = og.why(self.path, "f:aaa111")["sections"]["finding"][0]
        self.assertEqual((section["verdict"], section["verdict_reviewer"]), ("true_positive", "alice"))
        items = {f["name"]: f for g in og.findings(self.path)["directories"] for f in g["findings"]}
        self.assertEqual(items["f:bbb222"]["verdict"], "false_positive")
        self.assertNotIn("verdict", items["f:ccc333"])
        via_tool = mcp.dispatch("graph_findings", {"graph": str(self.path), "severity": "high"})
        self.assertEqual(via_tool["directories"][0]["findings"][0]["verdict"], "true_positive")

    def test_the_text_tree_prints_the_verdict(self) -> None:
        text = og.render_findings_tree(og.findings(self.path, severity="high"))
        self.assertIn("verdict  true_positive by alice at 2026-12-01T10:00:00+00:00: real key, rotated", text)


class TestVerdictInputs(VerdictFixture):
    def test_no_knowledge_file_means_no_verdicts(self) -> None:
        self.assertEqual(og.load_finding_verdicts(self.root), {})
        self.build()
        self.assertNotIn("verdict", self.graph.nodes["finding:f:aaa111"].attrs)

    def test_a_corrupt_knowledge_file_is_a_note_not_a_crash(self) -> None:
        self.write_knowledge("{not json")
        self.build()
        self.assertIn("finding:f:aaa111", self.graph.nodes)
        self.assertTrue(any(og.ARBITER_KNOWLEDGE_PATH in note for note in self.graph.notes), self.graph.notes)

    def test_the_knowledge_file_is_a_staleness_input(self) -> None:
        self.assertIn(og.ARBITER_KNOWLEDGE_PATH, og.build_inputs(self.root)["files"])

    def test_the_viewer_renders_the_verdict(self) -> None:
        viewer = (ROOT / ".ai/graph-viewer/viewer.html").read_text(encoding="utf-8")
        self.assertIn("a.verdict_reviewer", viewer)
        self.assertIn("a.verdict_note", viewer)


if __name__ == "__main__":
    unittest.main()
