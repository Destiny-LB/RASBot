from datetime import datetime, timedelta, timezone
import json
import os
import shlex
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
from rasbot.precision.hardware.atk_log_summary import inspect_workspace, summarize_jobs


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


def _write_remote_job(remote_ws, suite_rel, output_index, ids, log_text, *, invalid_ids=()):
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
            if cid in invalid_ids:
                detail = "{'gpu_@172.17.0.1:19010': [{'filename': 'output_0.pt', 'result': True, 'error_info': 'The benchmark output contains nan/inf value, this test case is invalid.'}]}"
            else:
                detail = "{'gpu_@172.17.0.1:19010': [{'filename': 'output_0.pt', 'result': True, 'error_info': ''}]}"
            xlsx_rows.append((cid, detail, "SUCCESS"))
        _write_atk_xlsx(out_dir / "report/test_suite.atk_reports_test.xlsx", xlsx_rows)
    return _after_file(suite_path)


class AtkLogDeliveryTests(unittest.TestCase):
    def setUp(self):
        mock_queue_probe(self)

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

    def test_multiple_formal_jobs_require_every_declared_job_completed_and_none_running(self):
        run = {"trials": [{"report_path": "report.html"}]}
        ok_log = {
            "status": "verified", "jobs": ["job-a"], "job_errors": [],
            "total_cases": 2, "execution_success": 2, "accuracy_pass": 2, "accuracy_false": 0,
            "accuracy_unavailable": 0, "execution_error": 0, "missing_log": 0,
            "ambiguous": 0, "non_deterministic": 0, "comparison_count": 2, "all_cases_compared": True,
        }
        # Declared formal_job_ids=[A, B]: A completed, B still running -> MUST fail.
        for bad_state in ("running", "queued", "failed", None):
            receipts = [{"job_id": "job-a", "status": "completed"}]
            if bad_state is not None:
                receipts.append({"job_id": "job-b", "status": bad_state})
            result = {
                "formal_job_ids": ["job-a", "job-b"],
                "queue_receipts": receipts,
                "atk_log_observed": ok_log,
            }
            assess_delivery(run, result)
            self.assertEqual(result["delivery_status"], "insufficient", bad_state)
            self.assertEqual(result["delivery_issue"], "报告中的正式作业未完成", bad_state)
            self.assertIn("job-b", result["delivery_reason"], bad_state)

        # Even without formal_job_ids: A completed, B still running -> MUST fail.
        active_result = {
            "report_job_ids": ["job-a", "job-b"],
            "queue_receipts": [
                {"job_id": "job-a", "status": "completed"},
                {"job_id": "job-b", "status": "running"},
            ],
            "atk_log_observed": ok_log,
        }
        assess_delivery(run, active_result)
        self.assertEqual(active_result["delivery_status"], "insufficient")
        self.assertEqual(active_result["delivery_issue"], "报告中的正式作业未完成")
        self.assertIn("job-b", active_result["delivery_reason"])

        # Direct call without workspace discovery: report_job_ids=[A, B], only A has receipt -> MUST fail.
        missing_cited = {
            "report_job_ids": ["job-a", "job-b"],
            "queue_receipts": [{"job_id": "job-a", "status": "completed"}],
            "atk_log_observed": ok_log,
        }
        assess_delivery(run, missing_cited)
        self.assertEqual(missing_cited["delivery_status"], "insufficient")
        self.assertEqual(missing_cited["delivery_issue"], "报告中的正式作业未完成")
        self.assertIn("job-b", missing_cited["delivery_reason"])

        # Both A and B completed -> passes.
        done_result = {
            "formal_job_ids": ["job-a", "job-b"],
            "queue_receipts": [
                {"job_id": "job-a", "status": "completed"},
                {"job_id": "job-b", "status": "completed"},
            ],
            "atk_log_observed": ok_log,
        }
        assess_delivery(run, done_result)
        self.assertEqual(done_result["delivery_status"], "verified")

    def _run_tick(self, tmp, *, analysis_content, has_report, suite_rel, log_text,
                  job_id="job-1000", ids=(1, 2, 3), invalid_ids=(), exit_code=0, local_receipt=False,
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
        submitted_at = _write_remote_job(remote_ws, suite_rel, 0, list(ids), log_text, invalid_ids=invalid_ids)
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
            if "python3 -I -" in cmd:
                if log_error is not None:
                    raise log_error
                payload = json.loads(shlex.split(cmd)[-1])
                if payload.get("mode") == "workspace":
                    outcome = inspect_workspace(
                        queue_dir,
                        expected_workspace=payload.get("expected_workspace") or "",
                        local_workspace=payload.get("local_workspace") or "",
                        formal_job_ids=payload.get("formal_job_ids"),
                    )
                    return json.dumps(outcome, ensure_ascii=False).encode("utf-8")
                return json.dumps(
                    summarize_jobs(
                        payload["specs"],
                        expected_workspace=payload.get("expected_workspace") or "",
                        local_workspace=payload.get("local_workspace") or "",
                    ),
                    ensure_ascii=False,
                ).encode("utf-8")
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
            self.assertIn("1 例被 ATK 标为不可比较", res["delivery_notice"])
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
            self.assertEqual(task["result"]["delivery_issue"], "缺少可核验的 ATK 作业完成回执")
            self.assertEqual(task["result"]["queue_receipts"], [])

    def test_workspace_discovery_catches_unreported_running_job_and_tolerates_noisy_job_ids(self):
        for analysis in (
            json.dumps({"evidence": {"job_ids": ["job-1000"]}}),
            json.dumps({"evidence": {"job_ids": ["job-1000"], "formal_job_ids": ["job-1000"]}}),
        ):
            with self.subTest(analysis=analysis), tempfile.TemporaryDirectory() as tmp:
                log = _atk_row(1, True) + _atk_row(2, True) + _atk_row(3, True)
                # Even when formal_job_ids=[job-1000], still-running non-focused job-b in same workspace MUST block.
                task, _ = self._run_tick(
                    tmp, analysis_content=analysis, has_report=True,
                    suite_rel="02_atk_run/atk_input/test_suite.atk.json", log_text=log,
                    extra_queue_receipts=[("running", {"job_id": "job-b", "status": "running",
                                                       "test_suite_json": "02_atk_run/atk_input/batch2.atk.json"})],
                )
                self.assertEqual(task["state"], "validation_failed")
                self.assertEqual(task["result"]["delivery_issue"], "报告中的正式作业未完成")
                self.assertIn("job-b", task["result"]["delivery_reason"])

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

    def test_missing_human_report_fails_even_when_atk_log_is_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = _atk_row(1, True) + _atk_row(2, True) + _atk_row(3, True)
            task, _ = self._run_tick(
                tmp, analysis_content=None, has_report=False, local_receipt=True,
                suite_rel="02_atk_run/atk_input/test_suite.atk.json", log_text=log,
            )
            self.assertEqual(task["state"], "validation_failed")
            self.assertEqual(task["result"]["delivery_issue"], "缺少测试报告")

    def test_atk_log_rejects_inflated_analysis_json_with_real_errors(self):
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
                suite_rel="02_atk_run/atk_input/test_suite.atk.json", log_text=log,
            )
            self.assertEqual(task["state"], "validation_failed")
            self.assertEqual(task["result"]["delivery_status"], "insufficient")
            self.assertIn("执行错误 1 例", task["result"]["delivery_reason"])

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
