from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rasbot.precision.execution.provenance import capture
from rasbot.precision.hardware.workspace_receipts import workspace_receipts


class ProvenanceTests(unittest.TestCase):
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
