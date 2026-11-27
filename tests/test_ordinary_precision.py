from hardware_fixture import configure_queue, mock_queue_probe
import json
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from rasbot.core import Store
from rasbot.precision_workflow import PrecisionWorkflows


class OrdinaryPrecisionTests(unittest.TestCase):
    def setUp(self):
        mock_queue_probe(self)

    def test_stop_queued_and_running(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            version = store.version({"agent_id": "precision"})
            driver = PrecisionWorkflows(Mock(store=store), Mock())
            queued = store.create("precision", "sample", version, workflow=True)
            stale = driver.detail(queued)
            self.assertEqual(driver.stop(queued)["state"], "cancelled")
            driver.advance_once(stale)
            driver.save(stale)
            self.assertEqual(driver.detail(queued)["state"], "inconclusive")
            task = store.create("precision", "sample", version, workflow=True)
            store.transition(task, "queued", "engine_running", {"session_id":"s", "engine_url":"local"})
            record = driver.detail(task)
            record.update(workspace=str(Path(tmp)/"workspace/sample"), queue_route=configure_queue(store.root))
            driver.save(record)
            client = driver.engine.client
            client.url = "local"
            client.session_path.return_value = "/session/s"
            client.request.side_effect = [{"data":[{"type":"assistant","id":"a"}]}, {},
                                          {"data":[{"type":"idle","id":"end"}]}]
            (store.root / "hardware.json").unlink()
            self.assertEqual(driver.stop(task)["state"], "stopping")
            with patch("rasbot.hardware.Queue") as queue:
                queue.return_value.execute.side_effect = [b'["active-job"]', b"[]"]
                driver.advance_once(driver.detail(task))
                self.assertEqual(store.get(task)["state"], "stopping")
                driver.advance_once(driver.detail(task))
                queue.assert_called_with(record["queue_route"])
            self.assertEqual(store.get(task)["state"], "cancelled")
            self.assertEqual(driver.stop(task)["state"], "cancelled")
            self.assertEqual(client.request.call_args_list[1].args, ("POST","/session/s/interrupt",{}))

    def test_formal_failure_blocks_and_focused_failure_is_diagnostic(self):
        from rasbot.ordinary_precision import observe, classify_execution
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "workspace/sample"
            report = ws / "03_report"
            report.mkdir(parents=True)
            run = dict(root=str(root), workspace=str(ws), trials=[{}])
            analysis = report / "analysis.json"
            (report / "precision_fault_report.md").write_text("Report")
            analysis.write_text('{"atk_observed":{"accuracy_pass":0,"accuracy_false":10}}')
            (report / "job.json").write_text(json.dumps(dict(job_id="formal", status="failed")))
            result = observe(run)
            classify_execution(run, result, "succeeded")
            self.assertEqual(result["failure_category"], "真机作业失败")
            (report / "job.json").write_text('{"job_id":"formal","status":"completed"}')
            focused = ws / "02_atk_run/receipts/focused"
            focused.mkdir(parents=True)
            (focused / "job.json").write_text('{"job_id":"followup","status":"failed"}')
            result = observe(run)
            classify_execution(run, result, "succeeded")
            self.assertNotIn("failure_category", result)
            self.assertEqual(result["diagnostic_failures"], ["followup"])

    def test_trace_and_acceptance_use_same_queue_evidence(self):
        from rasbot.ordinary_precision import classify_execution, observe, queue_status
        from rasbot.precision_workflow import workspace_trace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "workspace/sample"
            report = ws / "03_report"
            focused = report / "receipts/focused"
            focused.mkdir(parents=True)
            (report / "precision_fault_report.md").write_text("Report")
            (report / "analysis.json").write_text('{"atk_observed":{"accuracy_pass":1,"accuracy_false":0}}')
            (focused / "submit.log").write_text("Job submitted: probe-1")
            run = dict(root=str(root), workspace=str(ws), trials=[{}])
            result = observe(run)
            with patch("rasbot.hardware.Queue") as queue:
                queue.return_value.execute.return_value = b'{"job_id":"probe-1","status":"completed"}'
                queue_status({}, result)
            classify_execution(run, result, "succeeded")
            self.assertEqual(result["failure_category"], "缺少正式 ATK 作业完成回执")
            (ws / "report").mkdir()
            (ws / "report/submit.txt").write_text("Job submitted: official")
            with patch("rasbot.hardware.Queue") as queue:
                queue.return_value.execute.return_value = b'{"job_id":"official","status":"running","device_id":5}'
                live = workspace_trace(ws, active_route={"root": "/remote"})
            self.assertIn("真机执行中", [stage["label"] for stage in live])
            (ws / "02_atk_run").mkdir()
            (ws / "02_atk_run/submit-focused.txt").write_text("Job submitted: probe-2")
            result = observe(run)
            self.assertIn("probe-2", result["jobs"])
            self.assertTrue(next(r for r in result["queue_receipts"] if r["job_id"] == "probe-2")["focused"])
            (report / "receipts/official.json").write_text('{"job_id":"official","status":"completed"}')
            result = observe(run)
            classify_execution(run, result, "succeeded")
            self.assertNotIn("error", result)
            with patch("rasbot.hardware.Queue") as queue:
                queue.return_value.execute.return_value = b'{"job_id":"official","status":"running"}'
                queue_status({}, result)
            official = next(r for r in result["queue_receipts"] if r["job_id"] == "official")
            self.assertEqual(official["status"], "completed")
            labels = [stage["label"] for stage in workspace_trace(ws, result)]
            self.assertIn("真机执行成功", labels)
            self.assertIn("聚焦诊断作业提交", labels)

    def test_shared_report_and_comparison_gate(self):
        from rasbot.ordinary_precision import observe, classify_execution
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "workspace/sample"
            report = ws / "03_report"
            report.mkdir(parents=True)
            run = dict(root=str(root), workspace=str(ws), trials=[{}])
            receipt = report / "job.json"
            formal = dict(job_id="official", status="completed")
            receipt.write_text(json.dumps(formal))

            def evaluate():
                result = observe(run)
                classify_execution(run, result, "succeeded")
                return result

            analysis = report / "analysis.json"
            valid = json.dumps({"atk_observed": {"accuracy_pass": 0, "accuracy_false": 1}})
            analysis.write_text(valid)
            self.assertIn("error", evaluate())
            for ext in ("md", "html"):
                artifact = report / ("precision_fault_report." + ext)
                artifact.write_text("Report")
                self.assertNotIn("error", evaluate())
                artifact.unlink()
            artifact.write_text("Report")
            receipt.write_text(json.dumps({**formal, "focused": True}))
            self.assertIn("error", evaluate())
            receipt.write_text(json.dumps(formal))
            analysis.unlink()
            self.assertIn("error", evaluate())
            for body in ("{", "null", "{}", '{"atk_observed":{"accuracy_pass":1}}'):
                analysis.write_text(body)
                self.assertIn("error", evaluate())
            blocked = json.loads(valid)
            blocked["verdict"] = {"status": "blocked", "summary": "标杆结果不可用"}
            analysis.write_text(json.dumps(blocked))
            self.assertEqual(evaluate()["failure_category"], "精度比较受阻")
            for value in (0, -1, True, 1.5, "1"):
                analysis.write_text(json.dumps({"atk_observed": {"accuracy_pass": value, "accuracy_false": 0}}))
                self.assertIn("error", evaluate())

    def test_background_shell_resumes_without_platform_prompt(self):
        from unittest.mock import patch
        from rasbot.ordinary_precision import tick
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "workspace/sample"
            receipts = ws / "02_atk_run/receipts"
            receipts.mkdir(parents=True)
            (receipts / "job-id.txt").write_text("sample-job\n")
            trial = {"session_id": "original"}
            run = dict(root=str(root), workspace=str(ws), state="session_running",
                       id="task", trials=[trial], engine_url="engine", queue_route=configure_queue(root))
            driver = Mock()
            client = driver.engine.client
            client.url = "engine"
            client.session_path.return_value = "/session/original"
            driver.store.get.return_value = {"state": "engine_running", "result": {}}
            idle = {"type": "idle", "id": "idle1", "outcome": "succeeded"}
            ctx = [{"type": "assistant", "content": [{"type": "tool", "name": "shell",
                    "state": {"metadata": {"status": "running", "shellID": "sh1"}}}]} , idle]
            client.request.return_value = {"data": ctx}
            receipt = {"job_id": "sample-job", "status": "running"}
            with patch("rasbot.ordinary_precision.queue_status",
                       side_effect=lambda _, result: result.update(queue_receipts=[receipt])):
                tick(driver, run)
                self.assertEqual(run["state"], "waiting_background")
                receipt["status"] = "completed"
                tick(driver, run)
                tick(driver, run)
                posts = [c for c in client.request.call_args_list if c.args[0] == "POST"]
                self.assertEqual(posts, [])
                driver.complete_native.assert_not_called()
                (ws / "03_report").mkdir()
                (ws / "03_report/precision_fault_report.md").write_text("Report")
                (ws / "03_report/analysis.json").write_text('{"atk_observed":{"accuracy_pass":1,"accuracy_false":0}}')
                ctx.extend([{"type": "synthetic", "metadata": {"source": "shell",
                            "shellID": "sh1", "state": "completed"}}, dict(idle, id="idle2")])
                tick(driver, run)
                self.assertTrue(driver.complete_native.call_args.kwargs["succeeded"])

    def test_streamed_paths_split_inside_utf8_name(self):
        from rasbot.ordinary_precision import _git_names
        name = "x" * (64 * 1024 - 1) + "精"
        data = (name + "\0second path\0").encode()
        self.assertEqual(list(_git_names(io.BytesIO(data))), [name, "second path"])

    def test_long_fixed_path_private_in_execution_tree(self):
        from rasbot.ordinary_precision import _io_path, adopted_execution_tree
        from rasbot.precision_package import CORE
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            relative = Path("tasks", "other-operator", "a" * 80, "b" * 80 + ".json")
            source = repo / relative
            _io_path(source.parent).mkdir(parents=True)
            _io_path(source).write_bytes(b"original")
            sibling = repo / "tasks/other-operator-v2"
            sibling.mkdir()
            (sibling / "input.json").touch()
            (repo / "tasks/requirements.md").touch()
            tree = repo.parent / ("r" * 80) / "execution"
            self.assertGreater(len(str(tree / relative)), 260)
            try:
                self.assertEqual(adopted_execution_tree(repo, tree, dict.fromkeys(CORE, "# snapshot"), "other-operator"), tree)
                self.assertFalse((tree / "tasks/other-operator-v2").exists())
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
                from rasbot.precision_package import CORE
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
                for name in CORE:
                    path = repo / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if not path.exists():
                        path.write_text("# baseline")
                (repo / "prompts/sample.md").write_text("original prompt")
                (repo / "tasks/sample").mkdir(parents=True)
                (repo / "tasks/sample/input").write_text("fixed")
                runtime = Runtime(store, repo)
                version = runtime.baseline
                with self.assertRaisesRegex(ValueError, "平台设置"):
                    runtime.create("precision", "sample")
                configure_queue(store.root)
                tid = runtime.create("precision", "sample")
                self.assertEqual(store.get(tid)["version"], version)
                (repo / "scripts/create_workspace.py").write_text("raise RuntimeError('unfrozen')")
                engine = Mock()
                client = engine.client
                client.url = "local"
                client.session_path.return_value = "/api/session/test"
                client.request.side_effect = [
                    {"data": {"id": "test"}}, {},
                    {"data": [{"type": "user"}, {"type": "assistant", "text": "sample--01"},
                              {"type": "idle", "outcome": "succeeded"}]},
                ]
                driver = PrecisionWorkflows(runtime, engine)
                driver.advance_once(driver.detail(tid))
                self.assertEqual(store.get(tid)["state"], "engine_running", driver.detail(tid).get("reason"))
                calls = client.request.call_args_list
                self.assertEqual(calls[0].args[2]["location"]["directory"], str(store.root / "runs" / tid / "execution"))
                self.assertEqual(calls[1].args[:2], ("POST", "/api/session/test/prompt"))
                sent = calls[1].args[2]["text"]
                self.assertIn("tasks/sample", sent)
                self.assertIn("openskill 从 Step 1", sent)
                self.assertIn("../task-context.md", sent)
                self.assertNotIn("original prompt", sent)
                context = (store.root / "runs" / tid / "task-context.md").read_text(encoding="utf8")
                for expected in ("ssh_command.py", "jump", "--server test-npu"):
                    self.assertIn(expected, context)
                ws = store.root / "runs" / tid / "workspace/sample--01"
                self.assertIn(str(ws), context)
                self.assertFalse((repo / ".runs/sample--01").exists())
                if has_report:
                    report = ws / "03_report"
                    (report / "python_deps").mkdir(parents=True)
                    (report / "python_deps/yaml").write_text("temporary")
                    (report / "analysis.json").write_text(json.dumps({"verdict":{"status":"fault"},"atk_observed":{"accuracy_pass":0,"accuracy_false":1}}))
                    (report / "job.json").write_text('{"job_id":"formal","status":"completed"}')
                    (report / "precision_fault_report.html").write_text("partial report")
                driver.advance_once(driver.detail(tid))
                self.assertEqual(store.get(tid)["state"], "completed" if has_report else "engine_failed")
                self.assertEqual(client.request.call_count, 3)
                self.assertEqual("report_url" in driver.detail(tid), has_report)
                if has_report:
                    self.assertNotIn("verdict", store.get(tid)["result"])
                    self.assertNotIn("observed", store.get(tid)["result"])
                    self.assertEqual(json.loads((report / "analysis.json").read_bytes())["verdict"]["status"], "fault")
                    self.assertFalse((store.root / "runs" / tid / "report").exists())
                    self.assertEqual(Path(driver.detail(tid)["trials"][0]["report_path"]).parent, report)

    def test_adopted_version_pinned_at_creation_and_executed_after_rollback(self):
        from rasbot.runtime import Runtime
        from rasbot.precision_package import CORE
        from rasbot.evolution import Evolution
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
            engine.client.url = "local"
            engine.client.session_path.return_value = "/session/example"
            engine.client.request.side_effect = [{"data": {"id": "example"}}, {}]
            configure_queue(store.root)
            original = runtime.create("precision", "sample")
            overlay = {name: "# candidate" for name in CORE}
            overlay["scripts/common/new.py"] = "# added"
            overlay["scripts/create_workspace.py"] = (
                "from pathlib import Path\nimport sys\n"
                "p=Path(sys.argv[sys.argv.index('--workspace-root')+1])/'candidate-ws'\n"
                "p.mkdir(); print(p)\n")
            base = runtime.baseline
            candidate = store.version({"agent_id": "precision", "execution_files": overlay,
                                       "agent_instructions": "candidate guidance"}, base)
            self.assertEqual(store.get(runtime.create("precision","sample"))["version"], store.get(original)["version"])
            evolution = Evolution(runtime, engine)
            with store.connect() as c:
                c.execute("INSERT INTO evolution_runs VALUES(?,?,?)", ('round', '{}', 'now'))
            evolution.save(dict(id="round", agent_id="precision", state="promoted", baseline=base,
                                baseline_source=base, candidate=candidate, timeline=[], trials=[], proposal_parent=base, evaluator_id="test", created="now",
                                policy={"promotion_policy":"precision-suite","hardware":{"protocol":"native-cycle"}},
                                decision={"basis":"paired_native_suite"}), adopt=True)
            tid = runtime.create("precision", "sample")
            self.assertEqual(store.get(tid)["version"], candidate)
            evolution.rollback("round")
            after = runtime.create("precision", "sample")
            self.assertEqual(store.get(after)["version"], store.get(original)["version"])
            driver = PrecisionWorkflows(runtime, engine)
            driver.advance_once(driver.detail(tid))
            tree = Path(driver.detail(tid)["execution_directory"])
            self.assertEqual(engine.client.request.call_args_list[0].args[2]["location"]["directory"], str(tree))
            self.assertIn("candidate guidance", (tree.parent/"task-context.md").read_text(encoding="utf8"))
            self.assertEqual((tree/"tasks/sample/data").read_text(), "fixed")
            self.assertEqual((tree/"openskill/00_prepare_task.md").read_text(), "# candidate")
            self.assertTrue((tree/"scripts/common/new.py").is_file())
            self.assertFalse((tree/"scripts/common/removed.py").exists())
            self.assertTrue((repo/"scripts/common/removed.py").is_file())
            self.assertFalse((repo/"scripts/common/new.py").exists())
