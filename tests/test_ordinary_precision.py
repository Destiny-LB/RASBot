from engine_fixture import mock_client
from rasbot.precision.execution.workflow import create_workflow
from hardware_fixture import configure_queue, mock_queue_probe
import json
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from rasbot.core import Store
from rasbot.precision.execution.workflow import PrecisionWorkflows


def _verified_atk_log(total=1, passed=1, failed=0, unavailable=0, error=0, missing=0):
    done = passed + failed
    executed = done + unavailable
    return {
        "status": "verified",
        "jobs": ["official"],
        "job_errors": [],
        "total_cases": total,
        "execution_success": executed,
        "accuracy_pass": passed,
        "accuracy_false": failed,
        "accuracy_unavailable": unavailable,
        "execution_error": error,
        "missing_log": missing,
        "ambiguous": 0,
        "non_deterministic": 0,
        "comparison_count": done,
        "all_cases_compared": (
            total > 0 and executed == total and error == 0 and missing == 0 and done > 0
        ),
    }


class OrdinaryPrecisionTests(unittest.TestCase):
    def setUp(self):
        mock_queue_probe(self)

    def test_precision_worker_leaves_other_agent_workflows_to_their_driver(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            version = store.version({'agent_id': 'other'})
            task = store.create('other', 'sample', version, workflow_record=lambda identity: {
                'id': identity, 'state': 'custom'})
            driver = PrecisionWorkflows(Mock(store=store), Mock())
            driver.tick_all()
            self.assertEqual(driver.workers, {})
            self.assertEqual(store.get(task)['state'], 'queued')

    def test_stop_queued_and_running(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            version = store.version({"agent_id": "precision"})
            driver = PrecisionWorkflows(Mock(store=store), Mock())
            queued = create_workflow(store, "precision", "sample", version)
            stale = driver.detail(queued)
            self.assertEqual(driver.stop(queued)["state"], "cancelled")
            driver.advance_once(stale)
            driver.save(stale)
            self.assertEqual(driver.detail(queued)["state"], "inconclusive")
            task = create_workflow(store, "precision", "sample", version)
            store.transition(task, "queued", "engine_running", {"session_id":"s", "engine_id":"opencode", "engine_url":"local"})
            record = driver.detail(task)
            Path(record["root"]).mkdir(parents=True)
            record.update(workspace=str(Path(tmp)/"workspace/sample"), queue_route=configure_queue(store.root))
            driver.save(record)
            client = driver.engine.client = mock_client()
            client.url = "local"
            client.session_context.side_effect = [
                [{"type":"assistant","id":"a"}], [{"type":"idle","id":"end"}]]
            (store.root / "hardware.json").unlink()
            self.assertEqual(driver.stop(task)["state"], "stopping")
            with patch("rasbot.precision.hardware.atk_queue.Queue") as queue:
                queue.return_value.execute.side_effect = [b'{"active":["active-job"]}', b'{"active":[]}']
                driver.advance_once(driver.detail(task))
                self.assertEqual(store.get(task)["state"], "stopping")
                driver.advance_once(driver.detail(task))
                queue.assert_called_with(record["queue_route"])
            self.assertEqual(store.get(task)["state"], "cancelled")
            self.assertEqual(driver.stop(task)["state"], "cancelled")
            client.interrupt_session.assert_called_once_with("s")

    def test_cancel_requires_workspace_evidence_not_a_matching_name(self):
        import sys
        from rasbot.precision.hardware import workspace_receipts
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / ".atk_queue/jobs"
            jobs.mkdir(parents=True)
            (root / ".atk_queue/running").mkdir()
            assigned = root / ".runs/rasbot-test"
            for name, ws in (("arbitrary-name", assigned), ("rasbot-test-extra", root / ".runs/rasbot-test-extra")):
                (jobs / (name + ".json")).write_text(json.dumps({
                    "job_id": name, "workspace": str(ws), "terminal_intent": "cancel"}))
            running = root / ".atk_queue/running/retry.json"
            running.write_text(json.dumps(dict(job_id="retry", workspace=str(assigned), terminal_intent="cancel")))
            # Force the worker's retry transition just after the first pending scan.
            hook = """
from pathlib import Path
original = Path.iterdir
def list_after_retry(folder):
    if folder.name == 'running':
        (folder / 'retry.json').rename(folder.parent / 'jobs/retry.json')
    return original(folder)
Path.iterdir = list_after_retry
"""
            (jobs / "unrelated.json").write_text("{")
            (jobs / "corrupt.json").write_text("{")
            (assigned / "02_atk_run/atk_input/.rasbot-submissions/corrupt").mkdir(parents=True)
            script = Path(workspace_receipts.__file__).read_bytes()
            output = subprocess.check_output([sys.executable, "-I", "-", "--cancel", str(assigned)],
                                             input=hook.encode() + script, cwd=root)
            result = json.loads(output)
            self.assertCountEqual(result["active"], ["arbitrary-name", "retry"])
            self.assertEqual(result["damaged_receipts"], ["corrupt"])
            self.assertEqual(result["unassigned_receipts"], ["unrelated"])

    def test_failed_attempt_is_recorded_without_assigning_a_role(self):
        from rasbot.precision.execution.driver import observe, assess_delivery
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "workspace/sample"
            report = ws / "03_report"
            report.mkdir(parents=True)
            run = dict(root=str(root), workspace=str(ws), trials=[{}])
            analysis = report / "analysis.json"
            (report / "precision_fault_report.md").write_text("Report")
            analysis.write_text('{"atk_observed":{"accuracy_pass":0,"accuracy_false":10,"total_cases":10,"execution_success":10,"execution_error":0,"accuracy_unavailable":0}}')
            (report / "job.json").write_text(json.dumps(dict(job_id="formal", status="failed")))
            result = observe(run)
            assess_delivery(run, result)
            self.assertEqual(result["delivery_issue"], "缺少可核验的 ATK 真机日志")
            (report / "job.json").write_text('{"job_id":"formal","status":"completed"}')
            focused = ws / "02_atk_run/receipts/focused"
            focused.mkdir(parents=True)
            (focused / "job.json").write_text('{"job_id":"followup","status":"failed"}')
            result = observe(run)
            result["atk_log_observed"] = _verified_atk_log(total=10, passed=0, failed=10)
            assess_delivery(run, result)
            self.assertNotIn("delivery_issue", result)
            self.assertEqual(result["failed_job_ids"], ["followup"])

    def test_failed_attempts_survive_job_names_and_report_selection(self):
        from rasbot.precision.execution.driver import assess_delivery, observe
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "workspace/sample"
            report = ws / "03_report"
            report.mkdir(parents=True)
            (report / "precision_fault_report.md").write_text("FAULT")
            run = dict(root=str(root), workspace=str(ws), trials=[{}])
            passed = _verified_atk_log()
            fault = _verified_atk_log(total=1000, passed=930, failed=70)
            for jobs, reported, expected_failed, log in (
                ([("first", "failed"), ("retry", "completed")], ["retry"], "first", passed),
                ([("focused-retry", "completed"), ("recheck", "failed")], ["focused-retry"], "recheck", passed),
                ([("batch-1", "completed"), ("recheck", "failed")], ["batch-1"], "recheck", passed),
                ([("original", "failed"), ("retry", "completed")], ["original", "retry"], "original", fault),
            ):
                with self.subTest(jobs=jobs, reported=reported):
                    analysis = {"verdict": {"status": "fault" if log["accuracy_false"] else "pass"},
                                "evidence": {"job_ids": reported}, "atk_observed": log}
                    (report / "analysis.json").write_text(json.dumps(analysis))
                    result = observe(run)
                    self.assertEqual(result["report_job_ids"], reported)
                    result["queue_receipts"] = [dict(job_id=job, status=status) for job, status in jobs]
                    result["atk_log_observed"] = log
                    assess_delivery(run, result)
                    self.assertNotIn("delivery_reason", result)
                    self.assertEqual(result["failed_job_ids"], [expected_failed])

    def test_trace_and_acceptance_use_same_queue_evidence(self):
        from rasbot.precision.execution.driver import assess_delivery, observe, queue_status
        from rasbot.precision.execution.workflow import workspace_trace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "workspace/sample"
            report = ws / "03_report"
            focused = report / "receipts/focused"
            focused.mkdir(parents=True)
            (report / "precision_fault_report.md").write_text("Report")
            (report / "analysis.json").write_text('{"atk_observed":{"accuracy_pass":1,"accuracy_false":0,"total_cases":1,"execution_success":1,"execution_error":0,"accuracy_unavailable":0}}')
            (focused / "submit.log").write_text("Job submitted: probe-1")
            run = dict(root=str(root), workspace=str(ws), trials=[{}])
            result = observe(run)
            with patch("rasbot.precision.hardware.atk_queue.Queue") as queue:
                queue.return_value.execute.return_value = b'{"job_id":"probe-1","status":"completed","focused":true}'
                queue_status({}, result)
            assess_delivery(run, result)
            self.assertEqual(result["delivery_issue"], "缺少可核验的 ATK 真机日志")
            (ws / "report").mkdir()
            (ws / "report/submit.txt").write_text("Job submitted: official")
            with patch("rasbot.precision.hardware.atk_queue.Queue") as queue:
                queue.return_value.execute.return_value = b'{"job_id":"official","status":"running","device_id":5}'
                live = workspace_trace(ws, active_route={"root": "/remote"})
            self.assertIn("真机作业开始执行", [stage["label"] for stage in live])
            (ws / "02_atk_run").mkdir()
            (ws / "02_atk_run/submit-focused.txt").write_text("Job submitted: probe-2")
            result = observe(run)
            self.assertIn("probe-2", result["jobs"])
            self.assertNotIn("focused", next(r for r in result["queue_receipts"] if r["job_id"] == "probe-2"))
            (report / "receipts/official.json").write_text('{"job_id":"official","status":"completed"}')
            result = observe(run)
            result["atk_log_observed"] = _verified_atk_log()
            # The authoritative workspace scan replaces local job hints.
            result["queue_receipts"] = [r for r in result["queue_receipts"] if r["job_id"] == "official"]
            assess_delivery(run, result)
            self.assertNotIn("delivery_reason", result)
            with patch("rasbot.precision.hardware.atk_queue.Queue") as queue:
                queue.return_value.execute.return_value = b'{"job_id":"official","status":"running"}'
                queue_status({}, result)
            official = next(r for r in result["queue_receipts"] if r["job_id"] == "official")
            self.assertEqual(official["status"], "completed")
            labels = [stage["label"] for stage in workspace_trace(ws, result)]
            self.assertIn("真机作业开始执行", labels)
            self.assertNotIn("聚焦诊断作业提交", labels)

    def test_reported_rounds_are_diagnostic_only(self):
        from rasbot.precision.execution.driver import assess_delivery, observe
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "workspace/sample"
            report = ws / "03_report"
            report.mkdir(parents=True)
            (report / "precision_fault_report.md").write_text("fault")
            (report / "job.json").write_text('{"job_id":"official","status":"completed"}')
            run = dict(root=str(root), workspace=str(ws), trials=[{}])
            counts = dict(accuracy_pass=0, accuracy_false=3, total_cases=3,
                          execution_success=3, execution_error=0, accuracy_unavailable=0)
            def evaluate(rounds, **extra):
                data = dict(atk_observed=counts, verdict={"status":"fault"}, rounds=rounds, **extra)
                (report / "analysis.json").write_text(json.dumps(data))
                result = observe(run)
                result["atk_log_observed"] = _verified_atk_log(total=3, passed=0, failed=3)
                assess_delivery(run, result)
                return result

            for details in ({"early": {"status": "failed"}}, {"x": {"queue_job_id": "unconfirmed"}},
                            {"y": {"planned": 100, "atk_observed": counts}}, ["custom"]):
                with self.subTest(details=details):
                    result = evaluate(details, focused_recheck={"total": 3, "success": 1})
                    self.assertEqual(result["delivery_status"], "verified")
                    self.assertNotIn("execution_rounds", result)
                    self.assertNotIn("unconfirmed", result["jobs"])
                    self.assertEqual(json.loads((report / "analysis.json").read_bytes())["rounds"], details)

    def test_hardware_milestones_are_independent_of_job_purpose_and_count(self):
        from rasbot.precision.execution.workflow import workspace_trace
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            receipts = [dict(job_id=str(i), focused=True, status=status)
                        for i, status in enumerate(("queued", "running", "completed", "failed"))]
            def labels():
                return [e["label"] for e in workspace_trace(ws, {"queue_receipts": receipts})]
            expected = ["真机作业已提交", "真机作业开始执行"]
            self.assertEqual(labels(), expected)
            receipts.append(dict(job_id="formal", status="running"))
            self.assertEqual(labels(), expected)
            for receipt in receipts:
                receipt.pop("focused", None)
                receipt["status"] = "completed"
            self.assertEqual(labels(), expected)
            receipts[:] = [dict(job_id="first", status="queued")]
            self.assertEqual(labels(), ["真机作业已提交"])

    def test_comparison_stage_only_shows_observed_records(self):
        from rasbot.precision.execution.workflow import workspace_trace
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            report = ws / "03_report/analysis.json"
            report.parent.mkdir()
            for raw, labels in (
                ('{"atk_observed":{"accuracy_pass":0,"accuracy_false":1,"total_cases":1,"execution_success":1,"execution_error":0,"accuracy_unavailable":0}}', ["已取得逐例比较记录"]),
                ('{"atk_observed":{"accuracy_pass":1,"accuracy_false":0,"total_cases":1,"execution_success":1,"execution_error":0,"accuracy_unavailable":0}}', ["已取得逐例比较记录"]),
                ('{"atk_observed":{"accuracy_pass":0,"accuracy_false":0,"total_cases":1,"execution_success":1,"execution_error":0,"accuracy_unavailable":0}}', []),
                ("{", []),
                ("{}", []),
            ):
                with self.subTest(raw=raw):
                    report.write_text(raw)
                    trace = workspace_trace(ws, {"comparison_count": 3, "delivery_issue": "缺少测试报告"})
                    self.assertEqual([e["label"] for e in trace], labels)

    def test_shared_report_and_comparison_gate(self):
        from rasbot.precision.execution.driver import observe, assess_delivery
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "workspace/sample"
            report = ws / "03_report"
            report.mkdir(parents=True)
            run = dict(root=str(root), workspace=str(ws), trials=[{}])
            receipt = report / "job.json"
            formal = dict(job_id="official", status="completed")
            receipt.write_text(json.dumps(formal))

            def evaluate(atk_log=None):
                result = observe(run)
                if atk_log is not None:
                    result["atk_log_observed"] = atk_log
                assess_delivery(run, result)
                return result

            ok_log = _verified_atk_log(total=1, passed=0, failed=1)
            analysis = report / "analysis.json"
            valid = json.dumps({"atk_observed": {"accuracy_pass": 0, "accuracy_false": 1, "total_cases": 1, "execution_success": 1, "execution_error": 0, "accuracy_unavailable": 0}})
            analysis.write_text(valid)
            self.assertIn("delivery_reason", evaluate(ok_log))
            for ext in ("md", "html"):
                artifact = report / ("precision_fault_report." + ext)
                artifact.write_text("Report")
                self.assertNotIn("delivery_reason", evaluate(ok_log))
                artifact.unlink()
            artifact.write_text("Report")
            receipt.write_text(json.dumps({**formal, "focused": True}))
            self.assertNotIn("delivery_reason", evaluate(ok_log))
            receipt.write_text(json.dumps(formal))
            # Missing or non-standard analysis.json still passes when ATK log is verified.
            analysis.unlink()
            self.assertNotIn("delivery_reason", evaluate(ok_log))
            for body in ("{", "null", "{}", '{"atk_observed":{"accuracy_pass":1}}'):
                analysis.write_text(body)
                self.assertNotIn("delivery_reason", evaluate(ok_log))
            # Without a valid comparison, report counts alone cannot establish delivery.
            analysis.write_text(valid)
            self.assertEqual(evaluate(None)["delivery_issue"], "缺少可核验的 ATK 真机日志")
            self.assertEqual(evaluate(_verified_atk_log(total=1, passed=0, failed=0, error=1))["delivery_issue"], "无有效精度比较")
            self.assertEqual(evaluate(_verified_atk_log(total=1, passed=0, failed=0, unavailable=1))["delivery_issue"], "无有效精度比较")
            blocked = json.loads(valid)
            blocked["verdict"] = {"status": "blocked", "summary": "标杆结果不可用"}
            analysis.write_text(json.dumps(blocked))
            noticed = evaluate(ok_log)
            self.assertEqual(noticed["delivery_status"], "verified")
            self.assertNotIn("delivery_issue", noticed)
            self.assertIn("标杆结果不可用", noticed["report_notice"])

    def test_workflow_waits_for_session_idle_without_resubmitting(self):
        from unittest.mock import patch
        from rasbot.precision.execution.driver import tick
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "workspace/sample"
            receipts = ws / "02_atk_run/receipts"
            receipts.mkdir(parents=True)
            (receipts / "job-id.txt").write_text("sample-job\n")
            trial = {"session_id": "original"}
            run = dict(root=str(root), workspace=str(ws), state="session_running",
                       id="task", trials=[trial], engine_url="engine", engine_id="opencode",
                       queue_route=configure_queue(root), remote_workspace_suffix=".runs/rasbot-task")
            driver = Mock()
            client = driver.engine.client = mock_client()
            client.url = "engine"
            driver.store.get.return_value = {"state": "engine_running", "result": {}}
            idle = {"type": "idle", "id": "idle1", "outcome": "succeeded"}
            ctx = [{"type": "assistant", "content": [{"type": "tool", "name": "shell",
                    "state": {"status": "in_progress"}}]}]
            client.session_context.return_value = ctx
            receipt = {"job_id": "sample-job", "status": "completed"}
            with patch("rasbot.precision.execution.driver.queue_status",
                       side_effect=lambda _, result, **kwargs: result.update(queue_receipts=[receipt])), \
                 patch("rasbot.precision.execution.driver.observe_atk_logs",
                       side_effect=lambda _, result, **kwargs: result.update(atk_log_observed=_verified_atk_log())):
                tick(driver, run)
                driver.complete_native.assert_not_called()
                (ws / "03_report").mkdir()
                (ws / "03_report/precision_fault_report.md").write_text("Report")
                (ws / "03_report/analysis.json").write_text('{"atk_observed":{"accuracy_pass":1,"accuracy_false":0,"total_cases":1,"execution_success":1,"execution_error":0,"accuracy_unavailable":0}}')
                ctx.append(idle)
                tick(driver, run)
                client.send_prompt.assert_not_called()
                self.assertEqual(driver.complete_native.call_args.kwargs["target"], "task_succeeded")

    def test_delivery_controls_terminal_state_and_cancel_wins(self):
        from rasbot.precision.execution.driver import tick
        cases = [
            ("succeeded", 0, 1, "validation_failed", False),
            ("succeeded", 1, 2, "task_succeeded", False),
            ("failed", 0, 1, "execution_failed", False),
            ("failed", 1, 1, "task_succeeded", False),
            ("succeeded", 1, 1, "stopping", True),
        ]
        for outcome, compared, total, expected, cancel in cases:
            with self.subTest(outcome=outcome, compared=compared, total=total, cancel=cancel), tempfile.TemporaryDirectory() as tmp:
                store = Store(tmp)
                tid = create_workflow(store, "precision", "sample", store.version({"agent_id": "precision"}))
                engine = Mock()
                engine.client = mock_client()
                engine.client.url = "local"
                engine.client.session_context.return_value = [{"type": "user"}, {"type": "idle", "outcome": outcome}]
                driver = PrecisionWorkflows(Mock(store=store, repo=Path(tmp)), engine)
                run = driver.detail(tid)
                ws = Path(run["root"]) / "workspace/sample"
                report = ws / "03_report"
                report.mkdir(parents=True)
                (report / "precision_fault_report.md").write_text("Report")
                (report / "analysis.json").write_text(json.dumps({
                    "verdict": {"status": "fault" if compared == total else "blocked"},
                    "atk_observed": {"accuracy_pass": 0, "accuracy_false": compared,
                        "total_cases": total, "execution_success": compared,
                        "execution_error": total-compared, "accuracy_unavailable": 0}}))
                run.update(state="session_running", workspace=str(ws), engine_url="local", engine_id="opencode",
                           queue_route={"root": "/remote"})
                run["trials"][0]["session_id"] = "session"
                driver.save(run)
                store.transition(tid, "queued", "engine_running", {})
                def collect(config, result, **kwargs):
                    result["queue_receipts"] = [{"job_id": "job", "status": "completed"}]
                    if cancel:
                        driver.stop(tid)
                def collect_logs(config, result, **kwargs):
                    result["atk_log_observed"] = _verified_atk_log(
                        total=total, passed=0, failed=compared, error=total - compared
                    )
                with patch("rasbot.precision.execution.driver.queue_status", side_effect=collect), \
                     patch("rasbot.precision.execution.driver.observe_atk_logs", side_effect=collect_logs):
                    tick(driver, run)
                task = store.get(tid)
                self.assertEqual(task["state"], expected)
                self.assertIn("state.validating", [e["kind"] for e in task["events"]])
                if not cancel:
                    self.assertEqual(task["result"]["session_outcome"], outcome)
                    if expected.endswith("failed"):
                        self.assertTrue(task["result"]["reason_code"])

    def test_streamed_paths_split_inside_utf8_name(self):
        from rasbot.precision.execution.driver import _git_names
        name = "x" * (64 * 1024 - 1) + "精"
        data = (name + "\0second path\0").encode()
        self.assertEqual(list(_git_names(io.BytesIO(data))), [name, "second path"])

    def test_long_fixed_path_private_in_execution_tree(self):
        from rasbot.precision.execution.driver import _io_path, adopted_execution_tree
        from rasbot.precision.package import CORE
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            relative = Path("tasks", "other-operator", "a" * 80, "b" * 80 + ".json")
            source = repo / relative
            _io_path(source.parent).mkdir(parents=True)
            _io_path(source).write_bytes(b"original")
            sibling = repo / "tasks/other-operator-extra"
            sibling.mkdir()
            (sibling / "input.json").touch()
            (repo / "tasks/requirements.md").touch()
            tree = repo.parent / ("r" * 80) / "execution"
            self.assertGreater(len(str(tree / relative)), 260)
            try:
                self.assertEqual(adopted_execution_tree(repo, tree, dict.fromkeys(CORE, "# snapshot"), "other-operator"), tree)
                self.assertFalse((tree / "tasks/other-operator-extra").exists())
                self.assertTrue((tree / "tasks/requirements.md").is_file())
                target = _io_path(tree / relative)
                self.assertEqual(target.read_bytes(), b"original")
                target.write_bytes(b"private")
                self.assertEqual(_io_path(source).read_bytes(), b"original")
            finally:
                if _io_path(tree).exists():
                    import shutil
                    shutil.rmtree(_io_path(tree))

    def test_skill_prompt_and_required_report(self):
        for has_report in (True, False):
            with self.subTest(has_report=has_report), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp).resolve() / "repo"
                (repo / "scripts").mkdir(parents=True)
                (repo / "scripts/create_workspace.py").write_text(
                    "from pathlib import Path\nimport sys\n"
                    "root = Path(sys.argv[sys.argv.index('--workspace-root')+1]) / 'sample--01'\n"
                    "root.mkdir(); print(root)\n")
                store = Store(Path(tmp) / "data")
                from rasbot.runtime import Runtime
                from rasbot.precision.package import CORE
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
                for name in CORE:
                    path = repo / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if not path.exists():
                        path.write_text("# baseline")
                if has_report:
                    (repo / "prompts/sample.md").write_text("original prompt")
                else:
                    (repo / "prompts/generate_prompt__repo_version_DS_aclnnName.py").unlink()
                    (repo / "prompts/prompt_template.md").unlink()
                (repo / "tasks/sample").mkdir(parents=True)
                (repo / "tasks/sample/input").write_text("fixed")
                runtime = Runtime(store, repo)
                version = runtime.baseline_for('precision')
                with self.assertRaisesRegex(ValueError, "平台设置"):
                    runtime.create("precision", "sample")
                configure_queue(store.root)
                tid = runtime.create("precision", "sample")
                self.assertEqual(store.get(tid)["version"], version)
                (repo / "scripts/create_workspace.py").write_text("raise RuntimeError('unfrozen')")
                from rasbot.task_management.sessions import Service
                client = mock_client()
                engine = Service(runtime, client)
                client.url = "local"
                client.open_session.return_value = "test"
                client.session_context.return_value = [
                    {"type":"user"}, {"type":"assistant","text":"sample--01"}, {"type":"idle","outcome":"succeeded"}]
                driver = PrecisionWorkflows(runtime, engine)
                with patch("rasbot.precision.execution.driver.observe_atk_logs",
                           side_effect=lambda _, res, **kw: res.update(atk_log_observed=_verified_atk_log(total=1, passed=0, failed=1)) if has_report else None):
                    driver.advance_once(driver.detail(tid))
                self.assertEqual(store.get(tid)["state"], "engine_running", driver.detail(tid).get("reason"))
                self.assertEqual(client.open_session.call_args.args[0], str(store.root / "runs" / tid / "execution"))
                sid, sent = client.send_prompt.call_args.args
                self.assertEqual(sid, "test")
                self.assertEqual(sent, "请对 tasks/sample 下的算子执行精度测试。"
                                       "本次工作区与运行配置见 ../task-context.md，提交 ATK 作业时优先遵循其中的平台提交入口。"
                                       "请在本轮中跟进尚在运行的测试作业，等结果收齐并写好报告后再结束本轮；若任务已无法继续，请说明原因。")
                context = (store.root / "runs" / tid / "task-context.md").read_text(encoding="utf8")
                from rasbot.precision.hardware import ssh_command
                for expected in (str(Path(ssh_command.__file__).resolve()), "jump", "--server test-npu",
                                 "submit_job.py", f".runs/rasbot-{tid}/02_atk_run/atk_run_config.json"):
                    self.assertIn(expected, context)
                ws = store.root / "runs" / tid / "workspace/sample--01"
                self.assertIn(str(ws), context)
                self.assertFalse((repo / ".runs/sample--01").exists())
                if has_report:
                    report = ws / "03_report"
                    (report / "python_deps").mkdir(parents=True)
                    (report / "python_deps/yaml").write_text("temporary")
                    (report / "analysis.json").write_text(json.dumps({"verdict":{"status":"fault"},"atk_observed":{"accuracy_pass":0,"accuracy_false":1,"total_cases":1,"execution_success":1,"execution_error":0,"accuracy_unavailable":0}}))
                    (report / "job.json").write_text('{"job_id":"formal","status":"completed"}')
                    (report / "precision_fault_report.html").write_text("partial report")
                with patch("rasbot.precision.execution.driver.observe_atk_logs",
                           side_effect=lambda _, res, **kw: res.update(atk_log_observed=_verified_atk_log(total=1, passed=0, failed=1)) if has_report else None):
                    driver.advance_once(driver.detail(tid))
                task = store.get(tid)
                self.assertEqual(task["state"], "task_succeeded" if has_report else "validation_failed")
                self.assertEqual(task["result"]["delivery_status"], "verified" if has_report else "insufficient")
                self.assertEqual("error" in task["result"], not has_report)
                from rasbot.task_management.analysis import analyze_task
                diagnosis = analyze_task(task)['diagnosis']
                if has_report:
                    self.assertIsNone(diagnosis['validation_reason'])
                else:
                    self.assertTrue(task['result']['delivery_reason'])
                    self.assertEqual(diagnosis['validation_reason'], task['result']['delivery_reason'])
                self.assertEqual(task["workflow_state"], "task_succeeded" if has_report else "inconclusive")
                snapshots = [e["payload"]["artifact"] for e in task["events"] if e["kind"] == "panel.snapshot"]
                self.assertEqual(len(snapshots), 1)
                self.assertEqual(json.loads(Path(snapshots[0]).read_bytes()), client.session_context.return_value)
                kinds = [e["kind"] for e in task["events"]]
                self.assertEqual(kinds.count("state." + task["state"]), 1)
                self.assertEqual([c[0] for c in client.method_calls],
                                 ["prepare_workspace", "open_session", "send_prompt", "session_context"])
                client.prepare_workspace.assert_called_once_with(store.root / "runs" / tid / "execution")
                self.assertEqual("report_url" in driver.detail(tid), has_report)
                if has_report:
                    self.assertNotIn("report_verdict", task["result"])
                    self.assertNotIn("observed", store.get(tid)["result"])
                    self.assertEqual(json.loads((report / "analysis.json").read_bytes())["verdict"]["status"], "fault")
                    self.assertFalse((store.root / "runs" / tid / "report").exists())
                    self.assertEqual(Path(driver.detail(tid)["trials"][0]["report_path"]).parent, report)

    def test_adopted_version_pinned_at_creation_and_executed_after_rollback(self):
        from rasbot.runtime import Runtime
        from rasbot.precision.package import CORE
        from rasbot.evolution.runner import Evolution
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "original"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            files = {name: "# original" for name in CORE}
            files.update({"prompts/sample.md": "fixed task facts", "tasks/sample/data": "fixed",
                          "scripts/common/removed.py": "# original auxiliary"})
            for name, text in files.items():
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=test", "-c",
                            "user.email=test@invalid", "commit", "-qm", "fixture"], check=True)
            store = Store(Path(tmp) / "data")
            runtime = Runtime(store, repo)
            engine = Mock()
            engine.client = mock_client()
            engine.client.url = "local"
            engine.client.open_session.return_value = "example"
            configure_queue(store.root)
            original = runtime.create("precision", "sample")
            candidate_files = {name: "# candidate" for name in CORE}
            candidate_files["scripts/common/new.py"] = "# added"
            candidate_files["scripts/create_workspace.py"] = (
                "from pathlib import Path\nimport sys\n"
                "p=Path(sys.argv[sys.argv.index('--workspace-root')+1])/'candidate-ws'\n"
                "p.mkdir(); print(p)\n")
            base = runtime.baseline_for('precision')
            candidate = store.version({"agent_id": "precision", "execution_files": candidate_files}, base)
            self.assertEqual(store.get(original)["version"], base)
            store.transition(original, 'queued', 'cancelled', {})
            evolution = Evolution(runtime, engine)
            with store.connect() as c:
                c.execute("INSERT INTO evolution_runs VALUES(?,?,?)", ('evolution-task', '{}', 'now'))
            evolution.save(dict(id="evolution-task", agent_id="precision", state="succeeded", baseline=base,
                                candidate=candidate, timeline=[], trials=[], evaluator_id="test", created="now",
                                policy={"decision_policy":"precision-qeg","hardware":{"protocol":"native-cycle"}},
                                decision=dict(basis='native-dfj-redlines', decision_policy='precision-qeg',
                                         state='succeeded', g=1, red_lines=[])))
            self.assertEqual(runtime.adopted(), base)
            from rasbot.version_management.adoption import adopt
            adopt(runtime, "precision", candidate, base, "evolution-task")
            tid = runtime.create("precision", "sample")
            self.assertEqual(store.get(tid)["version"], candidate)
            from rasbot.version_management.adoption import rollback
            with self.assertRaisesRegex(ValueError, '未结束'):
                rollback(store, 'precision', candidate, 1)
            (repo / "prompts/sample.md").unlink()
            (repo / "prompts/generate_prompt__repo_version_DS_aclnnName.py").unlink()
            driver = PrecisionWorkflows(runtime, engine)
            driver.advance_once(driver.detail(tid))
            tree = Path(driver.detail(tid)["execution_directory"])
            self.assertNotIn("prompts/", engine.client.send_prompt.call_args.args[1])
            self.assertEqual(engine.client.open_session.call_args.args[0], str(tree))
            self.assertEqual((tree/"tasks/sample/data").read_text(), "fixed")
            self.assertEqual((tree/"openskill/00_prepare_task.md").read_text(), "# candidate")
            self.assertTrue((tree/"scripts/common/new.py").is_file())
            self.assertFalse((tree/"scripts/common/removed.py").exists())
            self.assertTrue((repo/"scripts/common/removed.py").is_file())
            self.assertFalse((repo/"scripts/common/new.py").exists())
            with store.connect() as db:
                pending = db.execute("SELECT id,state FROM tasks WHERE domain='precision'").fetchall()
            for task_id,state in pending:
                store.transition(task_id,state,'cancelled',{})
            rollback(store, 'precision', candidate, 1)
            self.assertEqual(store.get(tid)['version'], candidate)
            self.assertEqual(store.get(runtime.create("precision", "sample"))["version"], base)
