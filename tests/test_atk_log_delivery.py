from datetime import datetime, timedelta, timezone
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from engine_fixture import mock_client
from hardware_fixture import configure_queue, mock_queue_probe
from rasbot.core import Store
from rasbot.precision.execution.driver import assess_delivery, observe, tick
from rasbot.precision.execution.workflow import PrecisionWorkflows, create_workflow, workspace_trace
from rasbot.precision.hardware.atk_log_summary import summarize_jobs
from rasbot.precision.hardware import atk_log_summary, queue_probe, submit_snapshot


def _atk_row(case_id, verdict):
    return (
        f"| id_{case_id} | float32 |\n"
        f"| gpu_out | 1.0 | {verdict} |\n"
        f"[INFO] done id_{case_id}\n"
    )


def _after_file(path, seconds=60):
    stat = path.stat()
    stamp = max(stat.st_ctime, stat.st_mtime) + seconds
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


def _write_atk_xlsx(path, rows):
    """Build a minimal ATK-compatible xlsx with inlineStr cells."""
    def cell(col, row_idx, text):
        escaped = str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return f'<c r="{col}{row_idx}" t="inlineStr"><is><t>{escaped}</t></is></c>'

    xml_rows = [
        f'<row r="1">{cell("A", 1, "编号")}{cell("B", 1, "精度详情")}{cell("C", 1, "运行结果")}</row>'
    ]
    for idx, (cid, detail, status) in enumerate(rows, start=2):
        xml_rows.append(
            f'<row r="{idx}">{cell("A", idx, cid)}{cell("B", idx, detail)}{cell("C", idx, status)}</row>'
        )
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData>' + "".join(xml_rows) + '</sheetData></worksheet>'
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/worksheets/sheet1.xml", sheet_xml)


def _write_remote_job(remote_ws, suite_rel, output_index, ids, log_text, *, invalid_ids=(), failed_ids=()):
    suite_path = remote_ws / suite_rel
    suite_path.parent.mkdir(parents=True, exist_ok=True)
    suite_path.write_text(json.dumps([{"id": i, "inputs": []} for i in ids]), encoding="utf-8")
    out_dir = remote_ws / f"02_atk_run/atk_output/job-{output_index}/atk_output"
    log_path = out_dir / "log/atk.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(log_text, encoding="utf-8")
    if invalid_ids is not None:
        xlsx_rows = []
        for cid in ids:
            if cid in failed_ids:
                xlsx_rows.append((cid, "", "FAILED"))
            elif cid in invalid_ids:
                detail = "{'gpu_@172.17.0.1:19010': [{'filename': 'output_0.pt', 'result': True, 'error_info': 'The benchmark output contains nan/inf value, this test case is invalid.'}]}"
                xlsx_rows.append((cid, detail, "SUCCESS"))
            else:
                detail = "{'gpu_@172.17.0.1:19010': [{'filename': 'output_0.pt', 'result': True, 'error_info': ''}]}"
                xlsx_rows.append((cid, detail, "SUCCESS"))
        _write_atk_xlsx(out_dir / "report/test_suite.atk_reports_test.xlsx", xlsx_rows)
    return _after_file(suite_path)


class AtkLogDeliveryTests(unittest.TestCase):
    def setUp(self):
        mock_queue_probe(self)

    def test_submit_freezes_each_round_before_workspace_resync(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            suite = "02_atk_run/atk_input/test_suite.atk.json"
            (ws / suite).parent.mkdir(parents=True)
            (ws / "02_atk_run/atk_run_config.json").write_text("{}")
            receipts = []
            for index, job in enumerate(("round-1", "final")):
                _write_remote_job(ws, suite, index, [index], _atk_row(index, True))
                with patch.object(submit_snapshot.subprocess, "run") as run:
                    submit_snapshot.submit(str(ws), suite, job, "test-npu", "0")
                command = run.call_args.args[0]
                self.assertEqual(command[:-1], ["atk-queue", "submit", "--queue-dir", ".atk_queue",
                                                 "--server", "test-npu", "--job-id", job, "--retries", "0",
                                                 "--", str(ws)])
                snapshot = Path(command[-1])
                self.assertNotEqual(snapshot, ws / suite)
                self.assertEqual(snapshot.read_bytes(), (ws / suite).read_bytes())
                receipts.append(dict(job_id=job, workspace=str(ws), output_index=index,
                                     submitted_at=_after_file(snapshot),
                                     test_suite_json=snapshot.relative_to(ws).as_posix()))
            (ws / suite).write_bytes(b"[]")
            first = receipts[0]
            path = ws / first["test_suite_json"]
            path.chmod(0o644)
            later = datetime.fromisoformat(first["submitted_at"]).timestamp() + 120
            os.utime(path, (later, later))
            result = summarize_jobs(receipts, expected_workspace=str(ws))
            self.assertTrue(result["all_cases_compared"], result)
            self.assertEqual(result["comparison_count"], 2)
            raw = atk_log_summary.read_at_submission(ws, first["test_suite_json"], first["submitted_at"], "round-1")
            self.assertEqual(json.loads(raw)[0]["id"], 0)
            swapped = summarize_jobs([dict(first, job_id="other")], expected_workspace=str(ws))
            self.assertFalse(swapped["all_cases_compared"])
            path.write_bytes(b'[{"id": 0, "inputs": [1]}]')
            self.assertIn("SHA-256", summarize_jobs(receipts, expected_workspace=str(ws))["job_errors"][0])
            path.unlink()
            self.assertFalse(summarize_jobs(receipts, expected_workspace=str(ws))["all_cases_compared"])

    def test_repeated_submission_preserves_snapshot_and_original_filename(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            suite = "02_atk_run/atk_input/round.probe.atk.json"
            (ws / suite).parent.mkdir(parents=True)
            (ws / "02_atk_run/atk_run_config.json").write_text("{}")
            (ws / suite).write_bytes(b'[{"id": 1}]')
            frozen = submit_snapshot.freeze_suite(ws, suite, "job")
            self.assertEqual(frozen.name, "round.probe.atk.json")
            self.assertFalse(frozen.stat().st_mode & stat.S_IWUSR)
            original = frozen.stat()
            self.assertEqual(submit_snapshot.freeze_suite(ws, suite, "job"), frozen)
            self.assertTrue(os.path.samestat(original, frozen.stat()))
            self.assertFalse(frozen.stat().st_mode & stat.S_IWUSR)
            self.assertEqual(list(frozen.parent.iterdir()), [frozen])
            (ws / suite).write_bytes(b'[{"id": 2}]')
            self.assertNotEqual(submit_snapshot.freeze_suite(ws, suite, "job"), frozen)
            self.assertEqual(frozen.read_bytes(), b'[{"id": 1}]')
            with self.assertRaises(ValueError):
                submit_snapshot.freeze_suite(ws, suite, "../escape")

    def test_submission_never_replaces_a_corrupted_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            suite = "02_atk_run/atk_input/test_suite.atk.json"
            (ws / suite).parent.mkdir(parents=True)
            (ws / "02_atk_run/atk_run_config.json").write_text("{}")
            (ws / suite).write_bytes(b'[{"id": 1}]')
            frozen = submit_snapshot.freeze_suite(ws, suite, "job")
            frozen.chmod(0o644)
            frozen.write_bytes(b"[]")
            with self.assertRaisesRegex(ValueError, "已有用例快照"):
                submit_snapshot.freeze_suite(ws, suite, "job")
            self.assertEqual(frozen.read_bytes(), b"[]")
            self.assertEqual(list(frozen.parent.iterdir()), [frozen])

    def test_queue_probe_checks_snapshot_binding_regardless_of_filename(self):
        prefix = "02_atk_run/atk_input/.rasbot-submissions/job/" + "a" * 64 + "/"
        job = dict(job_id="job", server="npu", status="completed", result_exit_code=0)
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "glob", return_value=[Path(tmp) / "job.json"]):
            for suite, expected in ((prefix + "test_suite.atk.json", True),
                                    ("02_atk_run/atk_input/test_suite.atk.json", True),
                                    (prefix + "probe.atk.json", True),
                                    (prefix.replace("/job/", "/other/") + "test_suite.atk.json", False),
                                    (["malformed"], False)):
                (Path(tmp) / "job.json").write_text(json.dumps(dict(job, test_suite_json=suite)))
                self.assertEqual(queue_probe.has_completed_suite("npu"), expected)

    def test_atk_log_summary_parses_batches_errors_retries_invalid_and_pilot_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            suite_a = "02_atk_run/atk_input/batch_a.atk.json"
            suite_b = "02_atk_run/atk_input/batch_b.atk.json"
            sub_a = _write_remote_job(ws, suite_a, 0, [1, 2], _atk_row(1, True) + _atk_row(2, False))
            sub_b = _write_remote_job(ws, suite_b, 1, [3], _atk_row(3, True))
            summary = summarize_jobs([
                dict(job_id="job-a", workspace=str(ws), test_suite_json=suite_a, output_index=0,
                     result_exit_code=0, submitted_at=sub_a),
                dict(job_id="job-b", workspace=str(ws), test_suite_json=suite_b, output_index=1,
                     result_exit_code=0, submitted_at=sub_b),
            ], expected_workspace=str(ws))
            self.assertTrue(summary["all_cases_compared"])
            self.assertEqual(summary["total_cases"], 3)
            self.assertEqual(summary["accuracy_pass"], 2)
            self.assertEqual(summary["accuracy_false"], 1)
            self.assertEqual(summary["accuracy_unavailable"], 0)
            self.assertEqual(summary["execution_error"], 0)
            self.assertEqual(summary["missing_log"], 0)

            # Explicit execution_error and missing log line fail verification.
            suite_err = "02_atk_run/atk_input/err.atk.json"
            sub_err = _write_remote_job(ws, suite_err, 2, [10, 11, 12],
                                        _atk_row(10, True) + "case id_11: execution_error\n", invalid_ids=None)
            err_summary = summarize_jobs([
                dict(job_id="job-err", workspace=str(ws), test_suite_json=suite_err, output_index=2,
                     result_exit_code=0, submitted_at=sub_err),
            ], expected_workspace=str(ws))
            self.assertFalse(err_summary["all_cases_compared"])
            self.assertEqual(err_summary["execution_success"], 1)
            self.assertEqual(err_summary["execution_error"], 1)
            self.assertEqual(err_summary["missing_log"], 1)

            # Later retry resolves earlier execution_error/missing cases.
            suite_retry = "02_atk_run/atk_input/retry.atk.json"
            sub_retry = _write_remote_job(ws, suite_retry, 3, [11, 12], _atk_row(11, True) + _atk_row(12, True))
            retried = summarize_jobs([
                dict(job_id="job-err", workspace=str(ws), test_suite_json=suite_err, output_index=2,
                     submitted_at=sub_err, finished_at="2026-12-11T01:00:00+00:00"),
                dict(job_id="job-retry", workspace=str(ws), test_suite_json=suite_retry, output_index=3,
                     submitted_at=sub_retry, finished_at="2026-12-11T01:05:00+00:00"),
            ], expected_workspace=str(ws))
            self.assertTrue(retried["all_cases_compared"])
            self.assertEqual(retried["accuracy_pass"], 3)

            # Pilot and formal jobs reusing the same numeric ID with different specs do not collide.
            suite_pilot = "02_atk_run/atk_input/pilot.atk.json"
            pilot_path = ws / suite_pilot
            pilot_path.write_text(json.dumps([{"id": 1, "inputs": [{"dtype": "complex64"}]}]), encoding="utf-8")
            sub_pilot = _after_file(pilot_path)
            pilot_log = ws / "02_atk_run/atk_output/job-4/atk_output/atk.log"
            pilot_log.parent.mkdir(parents=True, exist_ok=True)
            pilot_log.write_text(_atk_row(1, False), encoding="utf-8")
            pilot_and_formal = summarize_jobs([
                dict(job_id="job-pilot", workspace=str(ws), test_suite_json=suite_pilot, output_index=4, submitted_at=sub_pilot),
                dict(job_id="job-a", workspace=str(ws), test_suite_json=suite_a, output_index=0, submitted_at=sub_a),
            ], expected_workspace=str(ws))
            self.assertTrue(pilot_and_formal["all_cases_compared"])
            self.assertEqual(pilot_and_formal["total_cases"], 3)
            self.assertEqual(pilot_and_formal["non_deterministic"], 0)

            # Repeat run with non-deterministic verdict on the same spec still counts as completed comparison.
            suite_repeat = "02_atk_run/atk_input/repeat.atk.json"
            sub_repeat = _write_remote_job(ws, suite_repeat, 5, [1], _atk_row(1, False))
            flaky = summarize_jobs([
                dict(job_id="job-a", workspace=str(ws), test_suite_json=suite_a, output_index=0, submitted_at=sub_a),
                dict(job_id="job-repeat", workspace=str(ws), test_suite_json=suite_repeat, output_index=5, submitted_at=sub_repeat),
            ], expected_workspace=str(ws))
            self.assertTrue(flaky["all_cases_compared"])
            self.assertEqual(flaky["non_deterministic"], 1)
            self.assertEqual(flaky["accuracy_false"], 2)

            # Non-zero exit code and path traversal are rejected.
            bad = summarize_jobs([
                dict(job_id="bad-exit", workspace=str(ws), test_suite_json=suite_a, output_index=0,
                     result_exit_code=1, submitted_at=sub_a),
                dict(job_id="bad-path", workspace=str(ws), test_suite_json="../escape.json", output_index=0,
                     submitted_at=sub_a),
            ], expected_workspace=str(ws))
            self.assertFalse(bad["all_cases_compared"])
            self.assertEqual(len(bad["job_errors"]), 2)

    def test_opp_run_failure_and_xlsx_failed_classify_as_execution_error(self):
        """Reproduces 6f27c82d: unsupported dtype causes 'run opp failed' + empty '-' table + xlsx FAILED."""
        with tempfile.TemporaryDirectory() as tmp:
            empty_table = (
                "| id_7 | pyaclnn_0_input_bytes | accuracy |\n"
                "| pyaclnn_0 | None | - |\n"
                "| gpu_@172.17.0.1:19010 | None | - |\n"
                "[INFO] done id_7\n"
            )
            empty_table_xlsx_only = empty_table.replace("id_7", "id_8")
            log = (
                _atk_row(1, True)
                + _atk_row(6, True)
                + "[15:22:04,664] [ERROR] [device_run_0] [opp_tasks.py:276] case 7 run opp failed:\n"
                + empty_table
                + empty_table_xlsx_only
            )
            task, _ = self._run_tick(
                tmp, analysis_content=None, has_report=True, local_receipt=True,
                suite_rel="02_atk_run/atk_input/test_suite.atk.json",
                log_text=log, ids=(1, 6, 7, 8), invalid_ids=(6,), failed_ids=(7, 8),
            )
            self.assertEqual(task["state"], "task_succeeded")
            res = task["result"]
            self.assertEqual(res["delivery_status"], "verified")
            obs = res["atk_log_observed"]
            self.assertEqual(obs["accuracy_pass"], 1)
            self.assertEqual(obs["accuracy_unavailable"], 1)
            self.assertEqual(obs["execution_error"], 2)
            self.assertEqual(obs["ambiguous"], 0)
            self.assertEqual(res["comparison_count"], 1)

    def test_overwritten_suite_after_submission_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            suite_rel = "02_atk_run/atk_input/test_suite.atk.json"
            # Original batch had 2 cases, log only ran case 1.
            submitted_at = _write_remote_job(ws, suite_rel, 0, [1, 2], _atk_row(1, True), invalid_ids=None)
            first = summarize_jobs([
                dict(job_id="job-old", workspace=str(ws), test_suite_json=suite_rel, output_index=0,
                     result_exit_code=0, submitted_at=submitted_at),
            ], expected_workspace=str(ws))
            self.assertFalse(first["all_cases_compared"])

            # Overwrite same filename with only case 1 AFTER submission timestamp.
            suite_path = ws / suite_rel
            suite_path.write_text(json.dumps([{"id": 1, "inputs": []}]), encoding="utf-8")
            after_ts = datetime.fromisoformat(submitted_at).timestamp() + 120
            os.utime(suite_path, (after_ts, after_ts))
            tampered = summarize_jobs([
                dict(job_id="job-old", workspace=str(ws), test_suite_json=suite_rel, output_index=0,
                     result_exit_code=0, submitted_at=submitted_at),
            ], expected_workspace=str(ws))
            self.assertFalse(tampered["all_cases_compared"])
            self.assertTrue(any("提交后已被修改" in err for err in tampered["job_errors"]))

            # Missing submitted_at is also rejected.
            no_ts = summarize_jobs([
                dict(job_id="job-no-ts", workspace=str(ws), test_suite_json=suite_rel, output_index=0,
                     result_exit_code=0),
            ], expected_workspace=str(ws))
            self.assertFalse(no_ts["all_cases_compared"])
            self.assertTrue(any("submitted_at" in err for err in no_ts["job_errors"]))

    def test_workspace_ownership_rejects_foreign_task_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            own_ws = root / ".runs/rasbot-own"
            other_ws = root / ".runs/rasbot-other"
            suite_rel = "02_atk_run/atk_input/test_suite.atk.json"
            sub_other = _write_remote_job(other_ws, suite_rel, 0, [1, 2], _atk_row(1, True) + _atk_row(2, True))
            spec = dict(job_id="foreign-job", workspace=str(other_ws), test_suite_json=suite_rel,
                        output_index=0, result_exit_code=0, submitted_at=sub_other)

            # Mismatched expected_workspace must be rejected.
            rejected = summarize_jobs([spec], expected_workspace=str(own_ws))
            self.assertFalse(rejected["all_cases_compared"])
            self.assertTrue(any("不属于当前任务" in err for err in rejected["job_errors"]))

            # Legacy mode (no expected_workspace) requires matching .workspace_origin.json.
            no_origin = summarize_jobs([spec], local_workspace=str(root / "local-own"))
            self.assertFalse(no_origin["all_cases_compared"])
            (other_ws / ".workspace_origin.json").write_text(
                json.dumps({"workspace_root": str(root / "local-other")}), encoding="utf-8"
            )
            wrong_origin = summarize_jobs([spec], local_workspace=str(root / "local-own"))
            self.assertFalse(wrong_origin["all_cases_compared"])
            right_origin = summarize_jobs([spec], local_workspace=str(root / "local-other"))
            self.assertTrue(right_origin["all_cases_compared"])

    def test_report_job_references_do_not_override_task_evidence(self):
        for status in ("running", "queued", "failed", "completed"):
            result = dict(formal_job_ids=["job-b", "unknown"],
                          queue_receipts=[dict(job_id="job-a", status="completed", focused=True),
                                          dict(job_id="job-b", status=status)],
                          atk_log_observed=dict(status="verified", jobs=["job-a"], comparison_count=1,
                                                all_cases_compared=False))
            assess_delivery({"trials": [{"report_path": "report.html"}]}, result)
            self.assertEqual(result["delivery_status"], "verified")

    def _run_tick(self, tmp, *, analysis_content, has_report, suite_rel, log_text,
                  job_id="job-1000", ids=(1, 2, 3), invalid_ids=(), failed_ids=(), exit_code=0, local_receipt=False,
                  log_error=None, foreign_workspace=False, extra_queue_receipts=()):
        store = Store(Path(tmp) / "data")
        route = configure_queue(store.root)
        remote_root = Path(tmp).resolve() / "remote-root"
        route["root"] = str(remote_root)
        queue_dir = remote_root / ".atk_queue"
        for folder in ("jobs", "running", "completed", "failed"):
            (queue_dir / folder).mkdir(parents=True, exist_ok=True)
        tid = create_workflow(store, "precision", "ops-math-v910-aclnnLog1p",
                              store.version({"agent_id": "precision"}))
        engine = Mock()
        engine.client = mock_client()
        engine.client.url = "local"
        engine.client.session_context.return_value = [{"type": "user"}, {"type": "idle", "outcome": "succeeded"}]
        driver = PrecisionWorkflows(Mock(store=store, repo=Path(tmp)), engine)
        run = driver.detail(tid)
        self.assertEqual(run["remote_workspace_suffix"], f".runs/rasbot-{tid}")
        assigned_ws = remote_root / run["remote_workspace_suffix"]
        remote_ws = (remote_root / ".runs/rasbot-other") if foreign_workspace else assigned_ws
        ws = Path(run["root"]) / "workspace/log1p--01"
        report = ws / "03_report"
        report.mkdir(parents=True)
        if has_report:
            (report / "precision_fault_report.html").write_text("<html>Pass</html>", encoding="utf-8")
        if analysis_content is not None:
            (report / "analysis.json").write_text(analysis_content, encoding="utf-8")
        if local_receipt:
            receipts = ws / "02_atk_run/receipts"
            receipts.mkdir(parents=True)
            (receipts / "job-id.txt").write_text(job_id + "\n", encoding="utf-8")
        submitted_at = _write_remote_job(remote_ws, suite_rel, 0, list(ids), log_text,
                                         invalid_ids=invalid_ids, failed_ids=failed_ids)
        remote_receipt = {
            "job_id": job_id,
            "status": "completed",
            "workspace": str(remote_ws),
            "test_suite_json": suite_rel,
            "output_index": 0,
            "result_exit_code": exit_code,
            "submitted_at": submitted_at,
        }
        (queue_dir / "completed" / f"{job_id}.json").write_text(json.dumps(remote_receipt), encoding="utf-8")
        for state_dir, extra in extra_queue_receipts:
            rec = dict(extra)
            rec.setdefault("workspace", str(assigned_ws))
            (queue_dir / state_dir / f"{rec['job_id']}.json").write_text(json.dumps(rec), encoding="utf-8")
        run.update(state="session_running", workspace=str(ws), engine_url="local", engine_id="opencode", queue_route=route)
        run["trials"][0]["session_id"] = "session"
        driver.save(run)
        store.transition(tid, "queued", "engine_running", {})

        def fake_read_remote(cmd, timeout=60, *, data=None, cancelled=None, require_output=False):
            if data is not None:
                if log_error is not None:
                    raise log_error
                return subprocess.check_output([sys.executable, "-I", "-"], input=data, cwd=remote_root)
            return json.dumps(remote_receipt).encode("utf-8")

        with patch("rasbot.precision.hardware.atk_queue.Queue.read_remote", side_effect=fake_read_remote):
            tick(driver, run)
        return store.get(tid), ws

    def test_atk_invalid_nan_cases_pass_with_honest_breakdown_under_option_a(self):
        """Reproduces 66040f7e: 100% executed cleanly, 2 valid pass + 1 ATK-invalid (NaN/Inf)."""
        with tempfile.TemporaryDirectory() as tmp:
            analysis = json.dumps({
                "schema_version": "precision_analysis.v2",
                "verdict": {"status": "pass", "comparison_trustworthy": True},
                "evidence": {"job_ids": ["job-1000"]},
                "atk_observed": {
                    "total_cases": 3, "execution_success": 3, "execution_error": 0,
                    "accuracy_pass": 2, "accuracy_false": 0, "accuracy_unavailable": 1,
                },
            })
            log = _atk_row(1, True) + _atk_row(2, True) + _atk_row(3, True)
            task, ws = self._run_tick(
                tmp, analysis_content=analysis, has_report=True,
                suite_rel="02_atk_run/atk_input/test_suite.atk.json",
                log_text=log, ids=(1, 2, 3), invalid_ids=(3,),
            )
            self.assertEqual(task["state"], "task_succeeded")
            res = task["result"]
            self.assertEqual(res["delivery_status"], "verified")
            self.assertEqual(res["comparison_source"], "atk_log")
            self.assertEqual(res["comparison_count"], 2)
            self.assertEqual(res["atk_log_observed"]["accuracy_pass"], 2)
            self.assertEqual(res["atk_log_observed"]["accuracy_unavailable"], 1)
            self.assertEqual(res["atk_log_observed"]["execution_success"], 3)
            self.assertIn("已取得逐例比较记录", [e["label"] for e in workspace_trace(ws, res)])

    def test_tick_rejects_foreign_task_job_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = _atk_row(1, True) + _atk_row(2, True) + _atk_row(3, True)
            task, _ = self._run_tick(
                tmp, analysis_content=None, has_report=True, local_receipt=True,
                suite_rel="02_atk_run/atk_input/test_suite.atk.json",
                log_text=log, foreign_workspace=True,
            )
            self.assertEqual(task["state"], "validation_failed")
            self.assertEqual(task["result"]["delivery_issue"], "缺少可核验的 ATK 执行回执")
            self.assertEqual(task["result"]["queue_receipts"], [])

    def test_unreported_running_job_and_noisy_job_ids_do_not_veto_final_delivery(self):
        for analysis in (
            json.dumps({"evidence": {"job_ids": ["job-1000"]}}),
            json.dumps({"evidence": {"job_ids": ["job-1000"], "formal_job_ids": ["job-1000"]}}),
        ):
            with self.subTest(analysis=analysis), tempfile.TemporaryDirectory() as tmp:
                log = _atk_row(1, True) + _atk_row(2, True) + _atk_row(3, True)
                # A concurrent exploration is visible but does not enter the final comparison.
                task, _ = self._run_tick(
                    tmp, analysis_content=analysis, has_report=True,
                    suite_rel="02_atk_run/atk_input/test_suite.atk.json", log_text=log,
                    extra_queue_receipts=[("running", {"job_id": "job-b", "status": "running",
                                                       "test_suite_json": "02_atk_run/atk_input/batch2.atk.json"})],
                )
                self.assertEqual(task["state"], "task_succeeded")
                self.assertIn("job-b", task["result"]["jobs"])
                self.assertEqual(task["result"]["atk_log_observed"]["jobs"], ["job-1000"])

        with tempfile.TemporaryDirectory() as tmp:
            # Like historical Cumsum (45f6e0dd): LLM included folder alias 'job-0' in job_ids,
            # but workspace queue scan verifies the real completed job cleanly -> MUST pass.
            log = _atk_row(1, True) + _atk_row(2, True) + _atk_row(3, True)
            noisy = json.dumps({"evidence": {"job_ids": ["job-1000", "job-0"]}})
            task, _ = self._run_tick(
                tmp, analysis_content=noisy, has_report=True,
                suite_rel="02_atk_run/atk_input/test_suite.atk.json", log_text=log,
            )
            self.assertEqual(task["state"], "task_succeeded")
            self.assertEqual(task["result"]["queue_discovery"], "workspace")
            self.assertEqual(task["result"]["jobs"], ["job-1000"])

    def test_exploration_without_evidence_does_not_veto_final_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            rounds = {"experiment": {"queue_job_id": "before", "status": "failed"}}
            analysis = dict(rounds=rounds, evidence=dict(job_ids=["before", "job-1000", "after"]))
            extras = [("completed", dict(job_id=name, status="completed", output_index=index,
                                        submitted_at="2026-01-01", test_suite_json="02_atk_run/atk_input/lost.json"))
                      for name, index in (("before", 1), ("after", 2))]
            task, _ = self._run_tick(tmp, analysis_content=json.dumps(analysis), has_report=True,
                                     suite_rel="02_atk_run/atk_input/custom.json",
                                     log_text=_atk_row(1, False), ids=(1,), extra_queue_receipts=extras)
            self.assertEqual(task["state"], "task_succeeded")
            self.assertEqual(set(task["result"]["jobs"]), {"before", "after", "job-1000"})
            self.assertEqual(task["result"]["atk_log_observed"]["jobs"], ["job-1000"])
            self.assertEqual(task["result"]["atk_log_observed"]["accuracy_false"], 1)

    def test_archived_output_matches_live_log_and_xlsx(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            log = _atk_row(1, True) + _atk_row(2, True) + "case id_3: execution_error\n"
            _write_remote_job(ws, "02_atk_run/atk_input/a.json", 0, [1, 2, 3], log,
                              invalid_ids=[2], failed_ids=[3])
            raw = subprocess.check_output([sys.executable, "-I", "-", "output", str(ws), "0"],
                                          input=Path(atk_log_summary.__file__).read_bytes())
            header, content = raw.split(b"\n", 1)
            markers = json.loads(header)
            self.assertEqual(markers, {"invalid": [2], "failed": [3]})
            self.assertEqual(atk_log_summary.comparisons(content, [1, 2, 3], markers["invalid"], markers["failed"]),
                             {1: True, 2: "accuracy_unavailable", 3: "execution_error"})

    def test_terminal_failure_can_still_supply_a_comparison(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            path = "02_atk_run/atk_input/partial.json"
            stamp = _write_remote_job(ws, path, 0, [1, 2], _atk_row(1, False))
            receipt = dict(job_id="partial", status="failed", result_exit_code=1, workspace=str(ws),
                           test_suite_json=path, output_index=0, submitted_at=stamp)
            summary = summarize_jobs([receipt], expected_workspace=str(ws))
            result = dict(queue_receipts=[receipt], atk_log_observed=summary)
            assess_delivery(dict(trials=[dict(report_path="report.md")]), result)
            self.assertEqual(result["delivery_status"], "verified")
            self.assertEqual(result["comparison_count"], 1)
            self.assertEqual(result["failed_job_ids"], ["partial"])

    def test_task_summary_retains_conflicting_rechecks_and_missing_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            queue = ws / ".atk_queue"
            (queue / "completed").mkdir(parents=True)
            for index, (job, ids, log) in enumerate((
                ("old", [1, 2], _atk_row(1, False) + _atk_row(2, True)),
                ("focused", [1, 3], _atk_row(1, True)),
                ("probe01", [2], _atk_row(2, True)),
            )):
                path = f"02_atk_run/atk_input/{job}.json"
                stamp = _write_remote_job(ws, path, index, ids, log)
                receipt = dict(job_id=job, status="completed", workspace=str(ws), output_index=index,
                               submitted_at=stamp, test_suite_json=path, result_exit_code=0)
                (queue / "completed" / (job + ".json")).write_text(json.dumps(receipt))
            summary = atk_log_summary.inspect_workspace(queue, expected_workspace=str(ws))["summary"]
            self.assertEqual(set(summary["jobs"]), {"focused", "probe01", "old"})
            self.assertEqual(summary["comparison_count"], 2)
            self.assertEqual(summary["non_deterministic"], 1)
            self.assertEqual(summary["accuracy_false"], 1)
            self.assertEqual(summary["missing_log"], 1)
            self.assertEqual(summary["job_errors"], [])

    def test_invalid_job_declarations_do_not_control_acceptance(self):
        for declared in ([], ["job-1000", "job-1000"], "job-1000", [""], ["other"]):
            with self.subTest(declared=declared), tempfile.TemporaryDirectory() as tmp:
                task, _ = self._run_tick(
                    tmp, analysis_content=json.dumps({"evidence": {"formal_job_ids": declared}}),
                    has_report=True, suite_rel="02_atk_run/atk_input/test_suite.atk.json",
                    ids=(1,), log_text=_atk_row(1, True))
                self.assertEqual(task["state"], "task_succeeded")

    def test_formal_declaration_is_independent_of_filenames_and_job_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            # An unselected job with missing evidence cannot veto the declared delivery.
            log = _atk_row(1, True) + _atk_row(2, True) + _atk_row(3, True)
            probe_suite = "02_atk_run/atk_input/test_suite.bf16_probe.atk.json"
            task, _ = self._run_tick(
                tmp, analysis_content=json.dumps({"evidence": {"formal_job_ids": ["job-1000"]}}), has_report=True,
                suite_rel="02_atk_run/atk_input/test_suite.atk.json", log_text=log,
                extra_queue_receipts=[("completed", {
                    "job_id": "job-bf16-probe",
                    "status": "completed",
                    "test_suite_json": probe_suite,
                    "output_index": 1,
                    "result_exit_code": 0,
                })],
            )
            self.assertEqual(task["state"], "task_succeeded")
            self.assertEqual(task["result"]["atk_log_observed"]["jobs"], ["job-1000"])
            self.assertEqual(task["result"]["atk_log_observed"]["total_cases"], 3)

        with tempfile.TemporaryDirectory() as tmp:
            # A path containing probe is valid for a declared formal submission.
            log = _atk_row(1, True) + _atk_row(2, True)
            task, _ = self._run_tick(
                tmp, analysis_content=json.dumps({"evidence": {"formal_job_ids": ["job-1000"]}}), has_report=True,
                suite_rel="02_atk_run/atk_input/test_suite.bf16_probe.atk.json",
                log_text=log, ids=(1, 2),
            )
            self.assertEqual(task["state"], "task_succeeded")
            self.assertNotIn("formal_job_ids", task["result"])
            self.assertEqual(task["result"]["comparison_count"], 2)

    def test_blocked_report_notice_does_not_veto_verified_atk_evidence(self):
        """Report 'blocked' is surfaced as report_notice, including when other submissions are still active."""
        blocked_analysis = json.dumps({
            "verdict": {
                "status": "blocked",
                "comparison_trustworthy": False,
                "reason_code": "BF16_CONTRACT_RUNTIME_MISMATCH",
                "summary": "1000 formal cases passed; runtime rejects bf16",
            },
            "evidence": {"job_ids": ["job-1000"]},
        })
        with tempfile.TemporaryDirectory() as tmp:
            log = _atk_row(1, True) + _atk_row(2, True) + _atk_row(3, True)
            task, _ = self._run_tick(
                tmp, analysis_content=blocked_analysis, has_report=True,
                suite_rel="02_atk_run/atk_input/test_suite.atk.json", log_text=log,
            )
            self.assertEqual(task["state"], "task_succeeded")
            res = task["result"]
            self.assertEqual(res["delivery_status"], "verified")
            self.assertIn("报告声明精度比较受阻", res["report_notice"])
            self.assertIn("runtime rejects bf16", res["report_notice"])
            self.assertEqual(res["report_reason_code"], "BF16_CONTRACT_RUNTIME_MISMATCH")

        # Additional references cannot veto a verified comparison.
        blocked_analysis = json.dumps({"evidence": {"job_ids": ["job-1000", "job-syncing"],
                                                    "formal_job_ids": ["job-1000", "job-syncing"]}})
        with tempfile.TemporaryDirectory() as tmp:
            log = _atk_row(1, True) + _atk_row(2, True) + _atk_row(3, True)
            task, _ = self._run_tick(
                tmp, analysis_content=blocked_analysis, has_report=True,
                suite_rel="02_atk_run/atk_input/test_suite.atk.json", log_text=log,
                extra_queue_receipts=[("running", {
                    "job_id": "job-syncing", "status": "running",
                    "test_suite_json": "02_atk_run/atk_input/batch2.atk.json",
                })],
            )
            self.assertEqual(task["state"], "task_succeeded")

    def test_diagnostic_probe_round_in_report_does_not_veto_formal_delivery(self):
        """Diagnostic/probe rounds linked to focused/probe receipts do not veto formal delivery."""
        log = _atk_row(1, True) + _atk_row(2, True) + _atk_row(3, True)
        probe_receipts = [
            ("completed", {
                "job_id": "job-bf16-probe",
                "status": "completed",
                "test_suite_json": "02_atk_run/atk_input/test_suite.bf16_probe.atk.json",
                "output_index": 1,
                "result_exit_code": 0,
            }),
            ("failed", {
                "job_id": "job-probe01",
                "status": "failed",
                "test_suite_json": "02_atk_run/atk_input/test_suite.probe01.atk.json",
                "cancel_reason": "user_requested",
            }),
        ]
        analysis = json.dumps({
            "verdict": {
                "status": "blocked",
                "comparison_trustworthy": False,
                "reason_code": "BF16_CONTRACT_RUNTIME_MISMATCH",
                "summary": "formal passed; bf16 probe rejected by runtime",
            },
            "evidence": {"job_ids": ["job-1000", "job-bf16-probe"]},
            "rounds": {
                "formal": {"queue_job_id": "job-1000", "status": "completed"},
                "bf16_probe": {"queue_job_id": "job-bf16-probe", "status": "blocked"},
                "probe01": {"queue_job_id": "job-probe01", "status": "failed"},
            },
        })
        with tempfile.TemporaryDirectory() as tmp:
            task, _ = self._run_tick(
                tmp, analysis_content=analysis, has_report=True,
                suite_rel="02_atk_run/atk_input/test_suite.atk.json", log_text=log,
                extra_queue_receipts=probe_receipts,
            )
            self.assertEqual(task["state"], "task_succeeded")
            res = task["result"]
            self.assertEqual(res["delivery_status"], "verified")
            self.assertIn("报告声明精度比较受阻", res["report_notice"])
            self.assertNotIn("execution_rounds", res)
            self.assertIn("job-probe01", res["failed_job_ids"])

        # The human-written timeline cannot override complete device evidence.
        for bad_round in (
            {"queue_job_id": "job-1000", "status": "blocked"},
            {"status": "blocked"},
        ):
            with self.subTest(bad_round=bad_round), tempfile.TemporaryDirectory() as tmp:
                bad_analysis = json.dumps({
                    "evidence": {"job_ids": ["job-1000"]},
                    "rounds": {"bf16_probe": bad_round},
                })
                task, _ = self._run_tick(
                    tmp, analysis_content=bad_analysis, has_report=True,
                    suite_rel="02_atk_run/atk_input/test_suite.atk.json", log_text=log,
                    extra_queue_receipts=probe_receipts,
                )
                self.assertEqual(task["state"], "task_succeeded")
                self.assertNotIn("execution_rounds", task["result"])

    def test_all_cases_invalid_fails_with_no_valid_comparison(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = _atk_row(1, True) + _atk_row(2, True)
            task, _ = self._run_tick(
                tmp, analysis_content=None, has_report=True, local_receipt=True,
                suite_rel="02_atk_run/atk_input/test_suite.atk.json",
                log_text=log, ids=(1, 2), invalid_ids=(1, 2),
            )
            self.assertEqual(task["state"], "validation_failed")
            self.assertEqual(task["result"]["delivery_issue"], "无有效精度比较")

    def test_custom_or_missing_analysis_json_succeeds_via_single_atk_gate(self):
        for content, expected_status in (
            (json.dumps({"schema": "custom", "jobs": [{"job_id": "job-1000"}], "verdict": {"overall": "Pass"}}), "invalid"),
            (None, "missing"),
        ):
            with self.subTest(expected_status=expected_status), tempfile.TemporaryDirectory() as tmp:
                log = _atk_row(1, True) + _atk_row(2, False) + _atk_row(3, True)
                task, ws = self._run_tick(
                    tmp, analysis_content=content, has_report=True, local_receipt=(content is None),
                    suite_rel="02_atk_run/atk_input/test_suite.atk.json", log_text=log,
                )
                self.assertEqual(task["state"], "task_succeeded")
                res = task["result"]
                self.assertEqual(res["delivery_status"], "verified")
                self.assertEqual(res["comparison_source"], "atk_log")
                self.assertEqual(res["comparison_count"], 3)
                self.assertIn("已取得逐例比较记录", [e["label"] for e in workspace_trace(ws, res)])

    def test_empty_report_cannot_establish_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "workspace/sample"
            report = ws / "03_report"
            report.mkdir(parents=True)
            (report / "precision_fault_report.html").write_text("   ")
            run = dict(root=str(root), workspace=str(ws), trials=[{}])
            self.assertEqual(observe(run)["collection"], "未发现报告")
            (report / "precision_fault_report.md").write_text("Result")
            self.assertEqual(observe(run)["collection"], "已收集报告")
            self.assertTrue(run["trials"][0]["report_path"].endswith(".md"))

    def test_missing_human_report_fails_even_when_atk_log_is_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = _atk_row(1, True) + _atk_row(2, True) + _atk_row(3, True)
            task, _ = self._run_tick(
                tmp, analysis_content=None, has_report=False, local_receipt=True,
                suite_rel="02_atk_run/atk_input/test_suite.atk.json", log_text=log,
            )
            self.assertEqual(task["state"], "validation_failed")
            self.assertEqual(task["result"]["delivery_issue"], "缺少测试报告")

    def test_partial_comparisons_are_accepted_without_trusting_inflated_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            inflated = json.dumps({
                "verdict": {"status": "pass"},
                "evidence": {"job_ids": ["job-1000"]},
                "atk_observed": {
                    "total_cases": 3, "execution_success": 3,
                    "accuracy_pass": 3, "accuracy_false": 0,
                    "execution_error": 0, "accuracy_unavailable": 0,
                },
            })
            log = _atk_row(1, True) + _atk_row(2, True) + "case id_3: execution_error\n"
            task, _ = self._run_tick(
                tmp, analysis_content=inflated, has_report=True,
                suite_rel="02_atk_run/atk_input/test_suite.atk.json", log_text=log, invalid_ids=None,
            )
            self.assertEqual(task["state"], "task_succeeded")
            self.assertEqual(task["result"]["comparison_count"], 2)
            self.assertEqual(task["result"]["atk_log_observed"]["execution_error"], 1)
            self.assertFalse(task["result"]["all_cases_compared"])
            self.assertFalse((Path(task["result"]["workspace"]) / "01_generate/submission/test_suite.json").exists())

    def test_no_fallback_to_analysis_json_when_atk_log_read_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            valid = json.dumps({
                "verdict": {"status": "pass"},
                "evidence": {"job_ids": ["job-1000"]},
                "atk_observed": {
                    "total_cases": 3, "execution_success": 3,
                    "accuracy_pass": 3, "accuracy_false": 0,
                    "execution_error": 0, "accuracy_unavailable": 0,
                },
            })
            log = _atk_row(1, True) + _atk_row(2, True) + _atk_row(3, True)
            task, _ = self._run_tick(
                tmp, analysis_content=valid, has_report=True,
                suite_rel="02_atk_run/atk_input/test_suite.atk.json", log_text=log,
                log_error=TimeoutError("ssh blip"),
            )
            self.assertEqual(task["state"], "validation_failed")
            self.assertEqual(task["result"]["delivery_issue"], "缺少可核验的 ATK 真机日志")
            self.assertIn("ssh blip", task["result"]["delivery_reason"])


if __name__ == "__main__":
    unittest.main()
