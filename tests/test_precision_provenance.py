from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rasbot.precision.execution.provenance import capture
from rasbot.precision.hardware.atk_log_summary import inspect_workspace
from rasbot.precision.hardware.workspace_receipts import cancel_workspace, workspace_receipts


class ProvenanceTests(unittest.TestCase):
    def test_queue_with_only_completed_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".atk_queue"
            (root / "completed").mkdir(parents=True)
            (root / "completed/first.json").write_text(json.dumps(
                dict(job_id="first", status="completed", workspace=tmp)))
            observed = inspect_workspace(root, expected_workspace=tmp)
            self.assertEqual([j["job_id"] for j in observed["receipts"]], ["first"])
            self.assertEqual([j["job_id"] for j in workspace_receipts(root, tmp)], ["first"])
            self.assertEqual(cancel_workspace(root, tmp)["active"], [])

            (root / "jobs").mkdir()
            (root / "jobs/next.json").write_text(json.dumps(
                dict(job_id="next", status="pending", workspace=tmp, terminal_intent="cancel")))
            self.assertEqual(cancel_workspace(root, tmp)["active"], ["next"])

    def test_missing_queue_root_cannot_confirm_cancellation(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                cancel_workspace(Path(tmp) / ".atk_queue", tmp)

    def test_retry_moving_back_to_pending_during_scan_cannot_disappear(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for state in ("jobs", "running", "completed", "failed"):
                (root / state).mkdir()
            running = root / "running/retry.json"
            queued = root / "jobs/retry.json"
            original = Path.iterdir

            def retry_before_listing(folder):
                if folder == root / "running" and running.exists():
                    running.rename(queued)
                return original(folder)

            for scan in (lambda: workspace_receipts(root, tmp),
                         lambda: inspect_workspace(root, expected_workspace=tmp)["receipts"]):
                running.write_text(json.dumps(dict(job_id="retry", status="pending", workspace=tmp)))
                with patch.object(Path, "iterdir", retry_before_listing):
                    self.assertEqual([j["job_id"] for j in scan()], ["retry"])
                queued.unlink()

    def test_source_is_independent_of_report_and_job_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for state in ("jobs", "running", "completed", "failed"):
                (root / state).mkdir()
            for job, status, workspace in (("one", "completed", "/task"), ("retry", "failed", "/task"),
                                           ("other", "completed", "/task-2")):
                (root / status / (job + ".json")).write_text(json.dumps(dict(
                    job_id=job, status=status, workspace=workspace, submitted_at="2026-12-04T01:00:00",
                    started_at="2026-12-04T10:00:00+08:00", retry_count=1)))
            # Unassigned damaged files must not poison the later archive scan either.
            (root / "jobs/stray.json").write_text("{")
            route = dict(root="/queue", queue_role="npu", server="server")
            def query(cmd, script):
                return json.dumps(workspace_receipts(root, "/task")).encode()
            with patch("rasbot.precision.execution.provenance.Queue") as queue:
                queue.return_value.execute.side_effect = query
                source = capture("task", "v", route, "/task", root)
                self.assertEqual(source["status"], "verified")
                self.assertEqual([(j["job_id"], j["status"]) for j in source["jobs"]],
                                 [("one", "completed"), ("retry", "failed")])
                self.assertEqual((root/"receipt-one.json").read_bytes(), (root/"completed/one.json").read_bytes())
                self.assertFalse((root/"receipt-other.json").exists())
                self.assertNotIn("raw", source["jobs"][0])
                timing = source["jobs"][0]["timing"]
                self.assertEqual(set(timing), {"retry_count", "failure_origin",
                                               "submitted_at", "started_at", "finished_at"})
                self.assertEqual(timing["retry_count"], 1)
                self.assertEqual(timing["submitted_at"], datetime(2026, 12, 4, 1).astimezone(timezone.utc).isoformat())
                self.assertEqual(timing["started_at"], "2026-12-04T02:00:00+00:00")
                self.assertIsNone(timing["finished_at"])
                (root / "analysis.json").write_text("a different format")
                self.assertEqual(capture("task", "v", route, "/task", root), source)
                queue.return_value.execute.side_effect = None
                queue.return_value.execute.return_value = b"[]"
                self.assertEqual(capture("task", "v", route, "/empty", root)["status"], "not_found")
                queue.return_value.execute.side_effect = ConnectionError("offline")
                with self.assertRaises(OSError):
                    capture("task", "v", route, "/task", root)
