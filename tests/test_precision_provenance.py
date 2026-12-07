import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rasbot.precision.evaluation.provenance import verify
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
                    job_id=job, status=status, workspace=workspace)))
            route = dict(root="/queue", queue_role="npu", server="server")
            def query(cmd, script):
                return json.dumps(workspace_receipts(root, "/task")).encode()
            with patch("rasbot.precision.evaluation.provenance.Queue") as queue:
                queue.return_value.execute.side_effect = query
                source = verify("task", "v", route, "/task")
                self.assertEqual(source["status"], "verified")
                self.assertEqual([(j["job_id"], j["status"]) for j in source["jobs"]],
                                 [("one", "completed"), ("retry", "failed")])
                (root / "analysis.json").write_text("a different format")
                self.assertEqual(verify("task", "v", route, "/task"), source)
                queue.return_value.execute.side_effect = None
                queue.return_value.execute.return_value = b"[]"
                self.assertEqual(verify("task", "v", route, "/empty")["status"], "not_found")
                queue.return_value.execute.side_effect = ConnectionError("offline")
                with self.assertRaises(OSError):
                    verify("task", "v", route, "/task")
