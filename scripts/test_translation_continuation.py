import io
import json
from contextlib import redirect_stdout
import tempfile
import unittest
from pathlib import Path

import translation_continuation as continuation


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def backlog(self, language, deferred, rejected=()):
        folder = self.root / f"validation-backlog-{language}"
        folder.mkdir()
        (folder / "validation-backlog.json").write_text(json.dumps(
            {"language": language, "selected": 250, "deferred": deferred, "pages": []}))
        if rejected:
            folder = self.root / f"translation-rejects-{language}"
            folder.mkdir()
            (folder / "translation-rejects.jsonl").write_text("".join(
                json.dumps({"language": language, "path": path, "leaf": "0001"}) + "\n" for path in rejected))

    def run_decision(self, languages, state="", limit=3):
        remaining, missing = continuation.read_remaining(self.root, languages)
        return continuation.decide(remaining, missing, state, limit)

    def test_wave_without_remaining_pages_is_complete(self):
        self.backlog("es", 0)
        self.backlog("tr", 0)
        decision = self.run_decision(["es", "tr"])
        self.assertEqual("complete", decision.action)

    def test_deferred_and_rejected_pages_start_a_run_for_those_languages_only(self):
        self.backlog("es", 0)
        self.backlog("tr", 213, rejected=["src/a.md", "src/a.md", "src/b.md"])
        self.backlog("ja", 0, rejected=["src/c.md"])
        decision = self.run_decision(["es", "ja", "tr"])
        self.assertEqual("continue", decision.action)
        self.assertEqual({"es": 0, "ja": 1, "tr": 215}, decision.remaining)
        self.assertEqual(["ja", "tr"], decision.languages)
        self.assertEqual("1:216", decision.next_state)

    def test_follow_up_continues_only_while_the_backlog_shrinks(self):
        self.backlog("tr", 100)
        self.assertEqual("2:100", self.run_decision(["tr"], state="1:216").next_state)
        self.assertEqual("fail", self.run_decision(["tr"], state="1:100").action)
        self.assertEqual("fail", self.run_decision(["tr"], state="1:90").action)

    def test_chain_stops_red_at_the_configured_limit(self):
        self.backlog("tr", 5)
        self.assertEqual("continue", self.run_decision(["tr"], state="2:50", limit=3).action)
        decision = self.run_decision(["tr"], state="3:50", limit=3)
        self.assertEqual("fail", decision.action)
        self.assertIn("limit 3", decision.reason)

    def test_limit_is_capped_and_zero_disables_follow_ups(self):
        self.backlog("tr", 5)
        self.assertEqual("fail", self.run_decision(["tr"], state="5:50", limit=99).action)
        self.assertEqual("fail", self.run_decision(["tr"], limit=0).action)

    def test_missing_backlog_fails_without_starting_a_run(self):
        self.backlog("es", 0)
        decision = self.run_decision(["es", "tr"])
        self.assertEqual("fail", decision.action)
        self.assertIn("tr", decision.reason)

    def test_single_artifact_extracted_without_its_folder_is_found(self):
        (self.root / "validation-backlog.json").write_text(json.dumps(
            {"language": "hi", "selected": 3, "deferred": 2, "pages": []}))
        (self.root / "translation-rejects.jsonl").write_text(
            json.dumps({"language": "hi", "path": "src/a.md", "leaf": "0001"}) + "\n")
        decision = self.run_decision(["hi"])
        self.assertEqual({"hi": 3}, decision.remaining)
        self.assertEqual("continue", decision.action)

    def test_invalid_state_is_rejected(self):
        self.backlog("tr", 5)
        for state in ("x", "1", "1:-2", "1:2:3"):
            with self.assertRaises(ValueError):
                self.run_decision(["tr"], state=state)

    def test_main_writes_outputs_and_summary(self):
        self.backlog("tr", 7)
        output = self.root / "out"
        summary = self.root / "summary"
        printed = io.StringIO()
        with redirect_stdout(printed):
            continuation.main(["--artifacts", str(self.root), "--languages", "tr", "--state", "0",
                               "--output", str(output), "--summary", str(summary)])
        # Captured so the ::warning line does not become an annotation on the CI run.
        self.assertIn("::warning title=Translation backlog continues::", printed.getvalue())
        self.assertEqual("action=continue\nnext_state=1:7\nlanguages=tr\n", output.read_text())
        self.assertIn("| tr | 7 |", summary.read_text())

    def test_only_another_active_push_wave_replaces_the_follow_up(self):
        runs = [
            {"id": 10, "event": "workflow_dispatch", "status": "in_progress"},  # this run
            {"id": 11, "event": "workflow_dispatch", "status": "queued"},  # retry or subset
            {"id": 12, "event": "push", "status": "completed"},
        ]
        self.assertIsNone(continuation.covering_run(runs, 10))
        runs.append({"id": 13, "event": "push", "status": "queued"})
        self.assertEqual(13, continuation.covering_run(runs, 10)["id"])
        self.assertIsNone(continuation.covering_run([{"id": 10, "event": "push", "status": "in_progress"}], 10))

    def test_main_prints_the_covering_push_wave(self):
        runs = self.root / "runs.json"
        runs.write_text(json.dumps([{"id": 11, "event": "workflow_dispatch", "status": "queued"},
                                    {"id": 12, "event": "push", "status": "waiting"}]))
        output = io.StringIO()
        with redirect_stdout(output):
            continuation.main(["--covering-runs", str(runs), "--run-id", "10"])
        self.assertEqual("12", output.getvalue().strip())


if __name__ == "__main__":
    unittest.main()
