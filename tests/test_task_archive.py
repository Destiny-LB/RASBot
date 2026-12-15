"""Task evidence survives the round and is sufficient for offline verification."""
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from rasbot.core import Store
from rasbot.precision.evaluation import protocol, verification
from rasbot.precision.execution import archive
from rasbot.precision.execution.workflow import PrecisionWorkflows, create_workflow


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name).resolve())
        self.driver = PrecisionWorkflows(SimpleNamespace(store=self.store), None)
        self.version = self.store.version(dict(execution_files={}))

    def capture(self, frozen, *, missing_report=False, exploration=False, text_only=False):
        tid = create_workflow(self.store, "precision", "sample", self.version, evolution_trial=frozen)
        run = self.driver.detail(tid)
        root = Path(run["root"])
        workspace = root / "workspace/sample"
        tree = root / "execution"
        route = dict(root="/remote", queue_role="npu", server="target")
        run.update(workspace=str(workspace), execution_directory=str(tree), queue_route=route)
        suite = b'[{"id": 1}]'
        config = "02_atk_run/atk_run_config.json"
        for base in (workspace, tree / "tasks/sample"):
            for name in (config, "01_generate/interfaces/op.md"):
                path = base / name
                path.parent.mkdir(parents=True)
                path.write_bytes(b"{}")
        if not missing_report:
            path = workspace / "03_report/analysis.json"
            path.parent.mkdir(parents=True)
            if text_only:
                path.with_name("precision_fault_report.md").write_text("All comparisons passed")
            else:
                path.write_bytes(b'{"evidence":{"job_ids":["job"]}}')
        hashes = archive.input_hashes(tree, "sample")
        self.assertEqual(list(hashes), ["tasks/sample/01_generate/interfaces/op.md"])
        if frozen:
            fixed = self.store.root / "evolution/round/fixed/sample"
            asset = fixed / next(iter(hashes))
            asset.parent.mkdir(parents=True)
            asset.write_bytes(b"{}")
            fixed.with_suffix(".json").write_text(json.dumps(hashes))
            run["fixed_inputs"] = str(fixed)
        else:
            run["source_hashes"] = hashes
        receipt = dict(job_id="job", workspace="/remote/" + run["remote_workspace_suffix"],
                       submitted_at="2026-01-01", status="completed", result_exit_code=0,
                       output_index=0, test_suite_json="02_atk_run/atk_input/actual.json")
        self.store.transition(tid, "queued", "validating", {})
        with patch.object(archive.provenance, "Queue") as source, patch.object(archive, "Queue") as queue:
            records = [dict(job_id="job", status="completed", raw=json.dumps(receipt))]
            if exploration:
                other = dict(receipt, job_id="explore", output_index=1)
                records.append(dict(job_id="explore", status="completed", raw=json.dumps(other)))
                queue.return_value.read_remote.side_effect = [b'{"invalid":[],"failed":[]}\nraw log', OSError("missing exploration output")]
            source.return_value.execute.return_value = json.dumps(records).encode()
            queue.return_value.execute.side_effect = [b"queue", suite, b"", b"{}", b"{}"] + ([suite] if exploration else [])
            queue.return_value.read_remote.return_value = b'{"invalid":[],"failed":[]}\nraw log'
            stamp = archive.retain(self.store, run)
        self.driver.complete_native(run, dict(workspace=str(workspace), evidence_archive=stamp),
                                    target="task_succeeded")
        return self.store.get(tid), root

    def test_archive_keeps_exploration_receipt_without_requiring_its_log(self):
        task, root = self.capture(False, exploration=True)
        record = archive.read_manifest(root, task)
        self.assertEqual(record["status"], "complete")
        self.assertEqual(record["jobs"], ["job", "explore"])
        self.assertTrue(record["suite_jobs"]["explore"]["missing_log"])
        self.assertEqual([j["job_id"] for j in record["provenance"]["jobs"]], ["job", "explore"])
        self.assertIn("metrics-job.json", record["files"])
        self.assertIn("receipt-explore.json", record["files"])
        self.assertNotIn("log-explore.txt", record["files"])

    def test_ordinary_and_trial_share_evidence_and_replay_offline(self):
        shared = []
        for frozen in (False, True):
            task, root = self.capture(frozen)
            folder = root / "evidence"
            self.assertEqual(task["result"]["evidence_archive"]["status"], "complete")
            self.assertFalse((root / "evaluation").exists())
            record = archive.read_manifest(root, task)
            self.assertNotIn("evaluation_result", record)
            self.assertNotIn("validation", record)
            self.assertNotIn("decision", record)
            self.assertEqual((folder / "log-job.txt").read_bytes(), b"raw log")
            self.assertEqual(json.loads((folder / "executed-suite.json").read_bytes()), {"job": [{"id": 1}]})
            shared.append(record["files"]["shared-inputs.sha256"])
            if frozen:
                (self.store.root / "evolution/round").rename(self.store.root / "removed-round")
            trial = dict(slug="sample", task_id=task["id"], role="candidate")
            evo = SimpleNamespace(store=self.store)
            with patch.object(archive, "Queue") as queue, patch.object(archive.provenance, "Queue") as source:
                trial["evaluation_result"] = verification.load_cell(self.store, trial, task)
                verification.verify_cell(evo, dict(candidate=self.version), trial)
                source.assert_not_called()
                queue.assert_not_called()
            self.assertEqual(self.store.get(task["id"]), task)
            with self.assertRaisesRegex(ValueError, "版本不符"):
                verification.load_cell(self.store, trial, dict(task, version="other"))
            (folder / "log-job.txt").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "log-job"):
                verification.verify_cell(evo, dict(candidate=self.version), trial)
            (folder / "manifest.json").write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "清单指纹"):
                verification.load_cell(self.store, trial, task)
        self.assertEqual(*shared)

    def test_blind_review_can_use_a_frozen_narrative_without_json(self):
        from rasbot.precision.benchmark import judgment
        task, root = self.capture(False, text_only=True)
        trial = dict(slug="sample", task_id=task["id"], role="candidate")
        trial["evaluation_result"] = verification.load_cell(self.store, trial, task)
        (root / "workspace/sample/03_report/precision_fault_report.md").write_text("replaced")
        verification.verify_cell(SimpleNamespace(store=self.store), dict(candidate=self.version), trial)
        _, docs = judgment.sources(trial)
        self.assertEqual(docs["precision_fault_report.md"], "All comparisons passed")

    def test_partial_archive_retains_receipts_and_does_not_pass_verification(self):
        task, root = self.capture(False, missing_report=True)
        self.assertEqual(task["state"], "task_succeeded")
        self.assertEqual(task["result"]["evidence_archive"]["status"], "partial")
        self.assertTrue((root / "evidence/receipt-job.json").is_file())
        self.assertEqual((root / "evidence/log-job.txt").read_bytes(), b"raw log")
        self.assertTrue((root / "evidence/executed-suite.json").is_file())
        trial = dict(slug="sample", task_id=task["id"])
        with self.assertRaisesRegex(ValueError, "analysis.json"):
            verification.load_cell(self.store, trial, task)
        self.assertEqual(trial["provenance"]["status"], "verified")

    def test_damaged_archive_stops_before_dispatching_next_task(self):
        task, root = self.capture(False)
        (root / "evidence/log-job.txt").unlink()
        trial = dict(slug="sample", task_id=task["id"], role="baseline")
        run = dict(state="native_cell", trials=[trial], baseline=self.version, slugs=["sample"],
                   benchmark=dict(schema="test", tasks=[dict(slug="sample", kind="independent", mandatory=False)]))
        evo = SimpleNamespace(store=self.store, save=lambda run, *args, **kwargs: run)
        with patch.object(protocol, "enqueue") as enqueue:
            self.assertEqual(protocol.advance(evo, run)["state"], "native_evaluation")
            self.assertEqual(protocol.advance(evo, run)["state"], "inconclusive")
            enqueue.assert_not_called()
        self.assertIn("log-job.txt", trial["verification_error"])
        self.assertEqual(trial["evaluation"]["state"], "failed")
        self.assertEqual(self.store.get(task["id"]), task)
