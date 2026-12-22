"""Offline recovery of verified ATK measurements without changing blind-review inputs."""
import json
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from rasbot.core import Store, _io_path
from rasbot.precision.benchmark import judgment, observations, scatter_defects
from rasbot.precision.evaluation import verification
from rasbot.precision.execution import archive, native_metrics, reports
from rasbot.precision.execution.backfill import backfill_nonfinite


class NonfiniteArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = self.store = Store(tmp.name)
        version = store.version({})
        task_id = self.task_id = store.create("precision", reports.SLUG, version)
        folder = self.folder = archive.evidence_directory(store, task_id)
        folder.mkdir(parents=True)
        ws = folder.parent / "workspace" / "scatter"
        jobs = ["first", "second"]
        row = dict(id=7, aclnn_name="aclnnScatterAdd", inputs=[
            dict(name="self", dtype="fp32", shape=[8], range_values=[0, 0]),
            dict(name="dim", range_values=0),
            dict(name="index", dtype="int32", shape=[2], range_values=[0, 0]),
            dict(name="src", dtype="fp32", shape=[2], range_values=[1, 1])])
        for index, job in enumerate(jobs):
            receipt = dict(job_id=job, output_index=index, status="completed")
            (folder / f"receipt-{job}.json").write_text(json.dumps(receipt))
            (folder / f"log-{job}.txt").write_text(f"| id_7 |\n| cpu_ref | test | {bool(index)} |\n")
            (folder / f"metrics-{job}.json").write_text("{}")
        output = _io_path(ws) / "02_atk_run/atk_output/job-0/atk_output/test"
        (output / "log").mkdir(parents=True)
        (output / "report").mkdir()
        self.log = output / "log/atk.log"
        self.log.write_bytes((folder / "log-first.txt").read_bytes())
        self.book = output / "report/result.xlsx"
        error = "golden=normal, benchmark=nan, npu=negative_inf"
        detail = str(dict(gpu=[dict(result=False, error_info=error)]))
        with zipfile.ZipFile(self.book, "w") as z:
            z.writestr("xl/workbook.xml", '<book xmlns:r="rel"><sheet name="statistic" r:id="s"/></book>')
            z.writestr("xl/_rels/workbook.xml.rels", '<links><link Id="s" Target="sheet.xml"/></links>')
            z.writestr("xl/sheet.xml", '<doc xmlns="x"><row><c r="A1">编号</c><c r="B1">精度详情</c></row>'
                       f'<row><c r="A2">7</c><c r="B2">{detail}</c></row></doc>')
        self.hashes = {"first": archive.digest(self.book)}
        (folder / "executed-suite.json").write_text(json.dumps({job: [row] for job in jobs}))
        (folder / "shared-inputs.sha256").write_text("shared")
        (folder / reports.ARCHIVE).write_text(json.dumps(dict(issues=[], analysis={}, texts={})))
        self.files = {p.name: archive.digest(p) for p in folder.iterdir()}
        manifest = folder / "manifest.json"
        source = dict(task_id=task_id, version=version, status="verified",
                      jobs=[dict(job_id=j, status="completed") for j in jobs])
        record = dict(task_id=task_id, version=version, slug=reports.SLUG, provenance=source,
                      files=self.files, jobs=jobs, status="complete", protected={},
                      suite_jobs={j: dict(submission_verified=True) for j in jobs},
                      workspace_hashes={}, report_sha256=self.files[reports.ARCHIVE], report_status="UNKNOWN")
        (ws / "config").write_bytes(b"config")
        record["workspace_hashes"]["config"] = archive.digest(ws / "config")
        manifest.write_text(json.dumps(record))
        result = dict(workspace=str(ws), evidence_archive=dict(status="complete", sha256=archive.digest(manifest)))
        with store.connect() as db:
            db.execute("UPDATE tasks SET state='task_succeeded',result=? WHERE id=?", (json.dumps(result), task_id))
        self.trial = dict(task_id=task_id, slug=reports.SLUG, role="candidate", review=dict(state="failed"))
        self.trial["evaluation_result"] = verification.load_cell(store, self.trial, store.get(task_id))
        self.run = dict(candidate=version, state="inconclusive", trials=[self.trial])
        with store.connect() as db:
            for name in ("a", "b"):
                db.execute("INSERT INTO evolution_runs(id,body,created) VALUES(?,?,'now')", (name, json.dumps(self.run)))

    def repair(self):
        return backfill_nonfinite(self.store, self.task_id, self.hashes)

    def test_backfill_is_pinned_by_job_and_survives_reload_without_the_workbook(self):
        def attempts(trial):
            return observations.measure("scatteradd", trial)["samples"][7]

        old = attempts(self.trial)[0]
        self.assertIn("F2", scatter_defects.classify(old["row"], old)[1])
        current = native_metrics.collect(self.book.parent)["7"]
        sha = self.repair()
        self.book.unlink()
        self.assertEqual(self.repair(), sha)
        self.assertFalse(attempts(self.trial)[0]["metrics"])  # No unpinned fallback.
        with self.store.connect() as db:
            for row in db.execute("SELECT body FROM evolution_runs"):
                trial = json.loads(row[0])["trials"][0]
                self.assertEqual(trial["nonfinite_sha256"], sha)
                verification.verify_cell(SimpleNamespace(store=self.store), self.run, trial)
                self.assertEqual(judgment.binding(trial, {}), judgment.binding(self.trial, {}))
                first, second = attempts(trial)
                self.assertEqual(first["metrics"], current)
                self.assertEqual(scatter_defects.classify(first["row"], first), (None, ()))
                self.assertFalse(second["metrics"])
        verification.load_cell(self.store, self.trial, self.store.get(self.task_id))
        self.assertEqual(attempts(self.trial)[0]["metrics"], current)
        raw, _, _ = observations.comparisons_for("scatteradd", self.trial)
        self.assertTrue(all(not a["metrics"] for group in raw.values() for a in group))
        for name, expected in self.files.items():
            self.assertEqual(archive.digest(self.folder / name), expected)

    def test_wrong_job_workbook_or_log_cannot_supply_evidence(self):
        with self.assertRaisesRegex(ValueError, "不属于"):
            backfill_nonfinite(self.store, self.task_id, {"foreign": "0" * 64})
        with self.assertRaisesRegex(ValueError, "工作簿指纹"):
            backfill_nonfinite(self.store, self.task_id, {"first": "0" * 64})
        self.log.write_bytes(b"another job")
        with self.assertRaisesRegex(ValueError, "日志"):
            self.repair()
        self.assertNotIn("nonfinite_sha256", self.store.get(self.task_id)["result"]["evidence_archive"])

    def test_active_reference_blocks_update_of_all_runs(self):
        with self.store.connect() as db:
            db.execute("UPDATE evolution_runs SET body=json_set(body,'$.state','native_review') WHERE id='b'")
        with self.assertRaisesRegex(ValueError, "正在参与演进"):
            self.repair()
        with self.store.connect() as db:
            self.assertFalse(any("nonfinite_sha256" in row[0] for row in db.execute("SELECT body FROM evolution_runs")))
        self.assertNotIn("nonfinite_sha256", self.store.get(self.task_id)["result"]["evidence_archive"])

    def test_missing_numeric_violation_cannot_be_hidden_by_a_nonfinite_mismatch(self):
        metrics = native_metrics.collect(self.book.parent)["7"]
        metrics.append(dict(metric="均方根误差比例", value=3, threshold=1.2))
        with patch.object(native_metrics, "violations", return_value=metrics):
            with self.assertRaisesRegex(ValueError, "未归档的其他超阈指标"):
                self.repair()
        self.assertNotIn("nonfinite_sha256", self.store.get(self.task_id)["result"]["evidence_archive"])

    def test_tampered_or_unbound_supplement_is_rejected(self):
        sha = self.repair()
        with self.assertRaisesRegex(ValueError, "与任务指纹不符"):
            verification.verify_cell(SimpleNamespace(store=self.store), self.run, self.trial)
        self.trial["nonfinite_sha256"] = sha
        (self.folder / f"nonfinite-{sha}.json").write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "补充指标指纹不符"):
            observations.measure("scatteradd", self.trial)
        with self.assertRaisesRegex(ValueError, "补充指标指纹不符"):
            self.repair()
