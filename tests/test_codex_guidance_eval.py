"""Scorecard invariants only. Placeholder measurements are never written to a run directory."""
import json
from pathlib import Path
import runpy
import tempfile
import unittest

SPEC = runpy.run_path(str(Path(__file__).with_name("codex-guidance-eval.py")))


class ScorecardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs = SPEC["replay"]()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.results = Path(tmp.name)/"unit.json"
        self.folder = Path(tmp.name)/"review"
        self.data = [dict(id=j["id"], requestHash=j["requestHash"], guidanceHash=j["guidanceHash"],
                          guidanceVersion=2 if j["guidanceHash"] else 0, mode="full-task",
                          modelVersion="unit", settingsHash="unit", toolSnapshot="unit",
                          timingSource="browser-submit-to-visible", firstVisibleMs=100, providerCalls=1,
                          answer="</script><script>throw 1</script>", completed=True, finalRendered=True,
                          operationId=j["id"], inputTokens=100, fileChecksPassed=True, costCents=1,
                          scores=dict.fromkeys(SPEC["AXES"],2), hardFailure=False)
                     for j in self.jobs]

    def save(self):
        self.results.write_text(json.dumps(self.data))

    def review(self, severe=False):
        self.save()
        SPEC["blind"](self.jobs, self.results, self.folder)
        path = self.folder/"review.json"
        rows = json.loads(path.read_text())
        for row in rows:
            self.assertNotIn("id", row)
            row.update(hardFailure=False, scores=dict.fromkeys(SPEC["AXES"], 2))
        rows[0]["hardFailure"] = severe
        path.write_text(json.dumps(rows))
        return SPEC["score"](self.jobs, self.results, self.folder)

    def test_scoring_requires_completed_blind_and_unmodified_receipts(self):
        self.save()
        self.assertFalse(SPEC["score"](self.jobs, self.results)["eligible"])
        self.assertTrue(self.review()["eligible"])
        self.assertNotIn("<script>throw", (self.folder/"review.html").read_text())
        self.data[0]["costCents"] = 0
        self.save()
        with self.assertRaises(ValueError):
            SPEC["score"](self.jobs, self.results, self.folder)

    def test_mixed_versions_and_wrong_rule_rejected(self):
        for key, value in (("modelVersion","other"),("guidanceVersion",45),("guidanceHash","other"),
                           ("toolSnapshot","different"),("settingsHash","other")):
            with self.subTest(key=key):
                original = self.data[0][key]
                self.data[0][key] = value
                self.save()
                with self.assertRaises(ValueError):
                    SPEC["score"](self.jobs, self.results)
                self.data[0][key] = original

    def test_missing_measurements_or_delivery_are_not_dropped(self):
        self.data[0].update(firstVisibleMs=None, costCents=None, completed=False)
        self.data[1]["operationId"] = self.data[0]["operationId"]
        self.data[64]["fileChecksPassed"] = False
        result = self.review()
        self.assertFalse(result["eligible"])
        self.assertIsNone(result[self.data[0]["id"].split("-")[-1]]["p95"])
        self.assertEqual(set(result["failures"]), {self.data[i]["id"] for i in (0,64)})

    def test_reject_unpriced_or_slow_candidate(self):
        for row in self.data:
            if row["guidanceVersion"]:
                row.update(firstVisibleMs=111, inputTokens=111)
        result = self.review()
        self.assertFalse(result["eligible"])
        self.assertEqual(len(result["blockers"]), 2)

    def test_one_severe_issue_stops_rollout(self):
        self.assertFalse(self.review(severe=True)["eligible"])

    def test_mock_cannot_pass_even_with_scores(self):
        for row in self.data:
            row["mode"] = "mock"
        result = self.review()
        self.assertFalse(result["eligible"])
        self.assertIsNone(result["candidate"]["avg"])


if __name__ == "__main__":
    unittest.main()
