from engine_fixture import mock_client
from rasbot.precision.execution.workflow import create_workflow
from hardware_fixture import configure_queue, mock_queue_probe
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from rasbot.precision.evaluation import protocol as native
from rasbot.precision.execution import archive
from rasbot.precision.evaluation import verification
from rasbot.core import Store


class NativeTests(unittest.TestCase):
    def setUp(self):
        self.probe = mock_queue_probe(self)

    def test_submit_uses_task_binding_for_every_suite(self):
        import shlex
        from rasbot.precision.hardware.submit_job import submit
        with tempfile.TemporaryDirectory() as tmp, patch("rasbot.precision.hardware.submit_job.Queue") as queue:
            store = Store(tmp)
            route = dict(root="/srv/queue checkout", server="test-npu")
            tid = store.create("precision", "sample", store.version({}), workflow_record=lambda tid: dict(
                root=str(store.root / "runs" / tid), queue_route=route, remote_workspace_suffix=".runs/" + tid))
            directory = store.root / "runs" / tid
            directory.mkdir(parents=True)
            store.transition(tid, "queued", "engine_running", {})
            suite = "02_atk_run/atk_input/focused suite.json"
            submit(directory, suite, "focused-01", 0)
            queue.assert_called_once_with(route)
            cmd, script = queue.return_value.execute.call_args.args
            from rasbot.precision.hardware import submit_snapshot
            self.assertEqual(script, Path(submit_snapshot.__file__).read_bytes())
            bound = route["root"] + "/.runs/" + tid
            self.assertEqual(shlex.split(cmd)[-5:], [bound, suite, "focused-01", "test-npu", "0"])
            for wrong_suite in ("sample--01/" + suite, bound + "/" + suite, "02_atk_run/atk_input/../other.json"):
                with self.assertRaisesRegex(ValueError, "用例路径"):
                    submit(directory, wrong_suite, "focused-02")
            store.transition(tid, "engine_running", "cancelled", {})
            with self.assertRaisesRegex(ValueError, "未在执行"):
                submit(directory, suite, "late-job")
            queue.return_value.execute.assert_called_once()

    def test_queue_seal_excludes_delayed_submits_for_only_the_stopped_workspace(self):
        from rasbot.precision.hardware import submit_snapshot
        import sys
        lock = Mock(LOCK_SH=1, LOCK_EX=2, LOCK_NB=4)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {"fcntl": lock}), \
             patch.object(submit_snapshot, "Path", return_value=Path(tmp)), \
             patch.object(submit_snapshot, "submit") as submit, patch("builtins.print") as output:
            lock.flock.side_effect = BlockingIOError()
            submit_snapshot.dispatch(["--seal", "/task"])
            output.assert_called_with("busy")
            lock.flock.side_effect = None
            submit_snapshot.dispatch(["--seal", "/task"])
            output.assert_called_with("sealed")
            with self.assertRaisesRegex(ValueError, "不能继续提交"):
                submit_snapshot.dispatch(["/task", "suite", "late", "server"])
            submit.assert_not_called()
            submit_snapshot.dispatch(["/other", "suite", "new", "server"])
            self.assertEqual(submit.call_count, 1)
            self.assertTrue(submit.call_args.kwargs["pass_fds"])

    def test_precision_root_preserves_existing_task_versions(self):
        from rasbot.runtime import Runtime
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            snapshot = store.version(dict(name="baseline", agent_id="precision", execution_files={}))
            task = store.create("precision", "a", snapshot)
            self.assertEqual(Runtime(store).adopted(), snapshot)
            self.assertEqual(store.get(task)["version"], snapshot)
            with store.connect() as c:
                self.assertEqual([tuple(row) for row in c.execute("SELECT id,parent FROM versions")],
                                 [(snapshot, None)])

    def test_precision_requires_hardware_even_for_an_explicit_version(self):
        from rasbot.runtime import Runtime
        from rasbot.evolution.runner import Evolution
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            runtime = Runtime(store)
            with self.assertRaisesRegex(ValueError, '在平台设置中连接精度测试环境'):
                runtime.create('precision', 'diagnosis', store.version({}), evolution_trial=True)
            with self.assertRaisesRegex(ValueError, '在平台设置中连接精度测试环境'):
                Evolution(runtime, None).create([], ['diagnosis', 'holdout'], evolution_goal='Improve diagnostic coverage')
            configure_queue(store.root)
            self.probe.side_effect = ValueError("队列无可用 worker")
            with self.assertRaisesRegex(ValueError, 'worker'):
                runtime.create('precision', 'diagnosis')
            with self.assertRaisesRegex(ValueError, 'worker'):
                Evolution(runtime, None).create([], ['diagnosis', 'holdout'], evolution_goal='Improve diagnostic coverage')

    def test_tasks_follow_native_adopted_version_at_creation(self):
        from rasbot.runtime import Runtime
        from rasbot.evolution.runner import Evolution
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            configure_queue(store.root)
            from rasbot.agents import AgentRegistry
            from rasbot.precision.agent import PrecisionAgent
            agent = PrecisionAgent(Path(tmp))
            registry = AgentRegistry([agent])
            agent.catalog = Mock()
            agent.eligible = Mock(return_value=True)
            agent.catalog.return_value = ["a", "b"]
            runtime = Runtime(store, registry=registry)
            evolution = Evolution(runtime, None)
            initial = store.version({"execution_files": {"skill.md": "base"}, "agent_id": "precision"})
            with self.assertRaisesRegex(ValueError, "绑定"):
                runtime.create("precision", "a", evolution_trial=True)
            first = runtime.create("precision", "a")
            self.assertEqual(runtime.adopted(), initial)
            self.assertEqual(runtime.adopted(), runtime.baseline_for('precision'))
            candidate = store.version({"execution_files": {"skill.md": "changed"}, "agent_id": "precision"}, initial)
            def finish(identity, **fields):
                with store.connect() as c:
                    c.execute("INSERT INTO evolution_runs VALUES(?,?,?)", (identity, "{}", "now"))
                return evolution.save(dict(agent_id="precision", id=identity, baseline=initial,
                                           candidate=candidate, state="succeeded", **fields))
            self.assertEqual(finish("invalid")["state"], "inconclusive")
            with store.connect() as c:
                store.event(c, first, "panel.user_message", {})
            def valid(identity, trials):
                return finish(identity, trials=trials, policy={"decision_policy": "precision-qeg"},
                              decision=dict(basis='native-dfj-redlines', decision_policy='precision-qeg',
                                         state='succeeded', g=1, red_lines=[]))
            self.assertEqual(valid("raced", [{"task_id": first}])["state"], "inconclusive")
            self.assertEqual(valid("complete", [])["state"], "succeeded")
            self.assertEqual(runtime.adopted(), initial)
            from rasbot.version_management.adoption import adopt
            with self.assertRaisesRegex(ValueError, '未结束'):
                adopt(runtime, 'precision', candidate, initial, 'complete')
            store.transition(first, 'queued', 'task_succeeded', {})
            adopt(runtime, 'precision', candidate, initial, 'complete')
            second = runtime.create("precision", "b")
            self.assertEqual(store.get(first)["version"], initial)
            self.assertEqual(store.get(second)["version"], candidate)
            self.assertEqual(runtime.adopted(), candidate)

    def test_snapshot_uses_actual_worktree_and_pinned_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "openskill").mkdir()
            skill = repo / "openskill/01_generate_test_rules.md"
            skill.write_bytes(b"first\r\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            skill.write_bytes(b"working-tree revision\r\n")
            (repo / "helper.py").write_bytes(b"print(123)\n")
            from rasbot.runtime import Runtime
            import json
            rt = Runtime(Store(root / "store"), repo)
            version = rt.baseline_for('precision')
            skill.write_bytes(b"another revision")
            body = rt.store.versions.load(version)
            self.assertEqual(body["execution_files"], {"openskill/01_generate_test_rules.md": "working-tree revision\r\n"})
            self.assertEqual(Runtime(rt.store, repo).baseline_for('precision'), version)

    def test_shared_executor_trajectory_reads_latest_snapshot_once(self):
        from rasbot.evolution.runner import trajectory
        import json
        with tempfile.TemporaryDirectory() as tmp:
            events = []
            for n in (1, 2):
                path = Path(tmp) / str(n)
                msg = {"type":"assistant","tokens":{"output":n},"model":{"id":"pinned"},
                       "content":[{"type":"tool","name":"shell","state":{"status":"completed"}}]}
                path.write_text(json.dumps([msg] * n))
                events.append({"kind":"panel.snapshot","payload":{"artifact":str(path)}})
            trace = trajectory({"id":"task","slug":"sample","state":"task_succeeded","events":events,
                                "result":{"native_workspace":tmp}})
            self.assertNotIn("tool_outcomes", trace)
            self.assertEqual(trace["token_usage"], [{"output": 2}, {"output": 2}])
            from rasbot.task_management.analysis import diagnose
            diagnosis = diagnose({"state":"task_succeeded", "events":events, "result":{"native_workspace":tmp}})
            self.assertEqual(diagnosis["context_status"], "available")

    def test_comparison_keeps_fixed_inputs_and_executes_each_versions_sources(self):
        from rasbot.precision.package import CORE
        from rasbot.precision.execution.driver import adopted_execution_tree
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            fixed = repo / "tasks/sample/02_atk_run/atk_run_config.json"
            fixed.parent.mkdir(parents=True)
            fixed.write_text('{"max_cases": 10}')
            frozen = native.freeze_trial_inputs(repo, root, "sample").parent / "sample"
            (frozen / "unexpected.py").touch()
            baseline = dict.fromkeys(CORE, "# baseline")
            baseline["scripts/common/old.py"] = "# old"
            candidate = dict.fromkeys(CORE, "# candidate")
            candidate["scripts/common/new.py"] = "# new"
            for role, files in [("baseline", baseline), ("candidate", candidate)]:
                tree = adopted_execution_tree(repo, root / role, files, "sample", frozen)
                self.assertEqual((tree / fixed.relative_to(repo)).read_bytes(), fixed.read_bytes())
                self.assertFalse((tree / "unexpected.py").exists())
                actual = {p.relative_to(tree).as_posix(): p.read_text() for p in tree.rglob("*")
                          if p.is_file() and not p.is_relative_to(tree / "tasks")}
                self.assertEqual(actual, files)
                fixed.write_text('{"max_cases": 20}')

    def test_pair_uses_shared_session_entry_and_pinned_model_after_lost_ack(self):
        from rasbot.precision.package import CORE
        from rasbot.precision.execution.workflow import PrecisionWorkflows
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            for name in ["prompts/sample.md", "tasks/sample/input"]:
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture")
            store = Store(root / "data")
            configure_queue(store.root)
            frozen = native.freeze_trial_inputs(repo, root / "independent-inputs", "sample").parent / "sample"
            engine = Mock()
            engine.client = mock_client()
            engine.client.url = "local"
            flow = PrecisionWorkflows(SimpleNamespace(repo=repo, store=store), engine)
            model = {"id": "trial", "providerID": "test"}
            for role in ("baseline", "candidate"):
                files = dict.fromkeys(CORE, "# " + role)
                files["scripts/create_workspace.py"] = (
                    "from pathlib import Path\nimport sys\n"
                    "p=Path(sys.argv[-1])/'sample--01';p.mkdir();print(p)")
                version = store.version({"execution_files": files})
                task = create_workflow(store, "precision", "sample", version,
                                    evolution_trial=True, experiment_id="test", workflow_model=model,
                                    execution_inputs=native.PrecisionExecutionInputs(
                                        str(frozen), "assigned/" + role))
                engine.client.reset_mock()
                engine.client.open_session.return_value = "one"
                engine.client.send_prompt.side_effect = TimeoutError("lost response")
                engine.client.session_context.return_value = [{"type":"user"}]
                flow.advance_once(flow.detail(task))
                run = flow.detail(task)
                self.assertEqual(run["state"], "submission_unknown")
                self.assertTrue(run["preparation_started_at"].endswith("+00:00"))
                self.assertEqual(Path(run["execution_directory"]).parent, Path(run["root"]))
                self.assertEqual((Path(run["execution_directory"]) / "openskill/00_prepare_task.md").read_text(),
                                 "# " + role)
                engine.client.set_model.assert_called_once_with("one", model)
                self.assertIn("tasks/sample", engine.client.send_prompt.call_args.args[1])
                self.assertNotIn("prompts/", engine.client.send_prompt.call_args.args[1])
                context = (Path(run["root"])/"task-context.md").read_text(encoding="utf8")
                self.assertIn("/assigned/" + role, context)
                self.assertIn("submit_job.py", context)
                self.assertNotIn("verify_precision_report", context)
                self.assertNotIn("覆盖账本", context)
                flow.advance_once(run)
                engine.client.session_context.assert_called_once_with("one")
                engine.client.send_prompt.assert_called_once()

    def test_stale_stopping_trial_never_polls_engine(self):
        from rasbot.precision.execution.workflow import PrecisionWorkflows
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            tid = create_workflow(store, "precision", "sample", store.version({}), evolution_trial=True)
            store.transition(tid, "queued", "engine_running", {})
            driver = PrecisionWorkflows(Mock(store=store), Mock())
            stale = driver.detail(tid)
            driver.stop(tid, from_evolution=True)
            with patch("rasbot.precision.execution.driver.tick") as tick:
                driver.advance_once(stale)
            tick.assert_not_called()

    def test_execution_records_extra_session_input(self):
        from rasbot.precision.execution.driver import tick
        driver = Mock()
        driver.engine.client = mock_client()
        driver.engine.client.url = "local"
        driver.store.get.return_value = {"state":"engine_running", "result":{}}
        driver.engine.client.session_context.return_value = [{"type":"user"}, {"type":"assistant"},
            {"type":"user"}, {"type":"idle", "outcome":"succeeded"}]
        run = dict(id="task", root=".", queue_route={"root": "/remote"}, remote_workspace_suffix=".runs/rasbot-task",
                   trials=[{}], state="session_running", engine_url="local", engine_id="opencode")
        run["trials"][0]["session_id"] = "session"
        with patch("rasbot.precision.execution.driver.observe", return_value={}), \
             patch("rasbot.precision.execution.driver.observe_atk_logs"), patch("rasbot.precision.execution.driver.queue_status"):
            tick(driver, run)
        self.assertEqual(driver.complete_native.call_args.args[1]["session_user_messages"], 2)

    def test_evaluator_excludes_completed_execution_with_extra_session_input(self):
        from rasbot.precision.execution.workflow import execution_result, PrecisionWorkflows
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            version = store.version({})
            task = create_workflow(store, "precision", "sample", version, evolution_trial=True)
            driver = PrecisionWorkflows(SimpleNamespace(store=store), None)
            self.assertFalse(execution_result(store, task).finished)
            store.transition(task, "queued", "validating", {})
            driver.complete_native(driver.detail(task), {"session_user_messages": 2}, target="task_succeeded")
            execution = execution_result(store, task)
            self.assertTrue(execution.finished)
            self.assertEqual(execution.task["version"], version)
            self.assertNotIn("queue_route", execution.task)
            run = dict(state="native_cell", baseline=version,
                       benchmark=dict(schema="test",tasks=[dict(slug="sample",kind="independent",mandatory=False)]),
                       trials=[dict(task_id=task, slug="sample", role="baseline")])
            evo = Mock(store=store)
            evo.save.side_effect = lambda result, event, **kwargs: result
            with patch.object(verification, "load_cell") as poll:
                self.assertEqual(native.advance(evo, run)["state"], "inconclusive")
                poll.assert_not_called()
            self.assertIn("额外的用户消息", run["reason"])
            self.assertEqual(store.get(task)["state"], "task_succeeded")

    def test_delivery_disagreement_can_enter_independent_verification(self):
        from rasbot.precision.execution.workflow import PrecisionWorkflows
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            version = store.version({})
            task = create_workflow(store, "precision", "sample", version, evolution_trial=True)
            driver = PrecisionWorkflows(SimpleNamespace(store=store), None)
            store.transition(task, "queued", "validating", {})
            driver.complete_native(driver.detail(task), {"delivery_status": "insufficient",
                                   "jobs": ["official"]}, target="validation_failed")
            run = dict(state="native_cell", baseline=version,
                       trials=[dict(task_id=task, slug="sample", role="baseline")])
            evo = Mock(store=store)
            evo.save.side_effect = lambda value, event: value
            self.assertEqual(native.advance(evo, run)["state"], "native_evaluation")
            self.assertEqual(store.get(task)["state"], "validation_failed")

    def test_evaluation_decodes_formal_queue_evidence_and_checks_remote_binding(self):
        import hashlib
        import json
        from rasbot.precision.execution.driver import adopted_execution_tree
        from rasbot.precision.package import CORE
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            config = repo / "tasks/sample/02_atk_run/atk_run_config.json"
            config.parent.mkdir(parents=True)
            config.write_text('{"max_cases":1}')
            store = Store(root / "data")
            route = configure_queue(store.root)
            (store.root / "hardware.json").unlink()
            fixed = native.freeze_trial_inputs(repo, store.root / "evolution/pair", "sample").parent / "sample"
            versions = dict.fromkeys(CORE, "# baseline")
            tree = adopted_execution_tree(repo, root / "execution", versions, "sample", fixed)
            run = dict(jobs=["official", "first", "one", "two", "probe"], fixed_inputs=str(fixed), remote_workspace="/remote/.runs/rasbot-trial", id="trial", queue_route=route, harness=store.version({"execution_files": versions}),
                       execution_directory=str(tree), workspace=str(store.root / "runs/trial/workspace/sample"))
            ws = Path(run["workspace"])
            report = {"task": {"slug": "sample"}, "verdict": {"status": "pass"},
                      "atk_observed": {"total_cases": 1, "accuracy_pass": 1, "accuracy_false": 0},
                      "evidence": {"job_ids": ["official"]}}
            suite = [{"id": 1, "aclnn_name":"aclnnsample", "inputs": [{"dtype":"fp16", "shape":[1]}]}]
            for name, value in {"03_report/analysis.json": report, "02_atk_run/atk_run_config.json": {"max_cases": 1},
                                "01_generate/submission/test_suite.json": suite,
                                "02_atk_run/atk_input/test_suite.atk.json": suite}.items():
                artifact = ws / name
                artifact.parent.mkdir(parents=True, exist_ok=True)
                artifact.write_text(json.dumps(value))
            receipt = dict(job_id="official", workspace="/remote/.runs/rasbot-trial", output_index=0, submitted_at="2099-01-01T12:00:00",
                           status="completed", result_exit_code=0, test_suite_json="02_atk_run/atk_input/test_suite.atk.json")
            from rasbot.precision.hardware.submit_snapshot import freeze_suite
            original = ws / receipt["test_suite_json"]
            snapshot = freeze_suite(ws.resolve(), receipt["test_suite_json"], "official")
            receipt["test_suite_json"] = snapshot.relative_to(ws.resolve()).as_posix()
            trial = dict(task_id="trial", slug="sample", review=dict(state="failed"))
            def collect(responses):
                import shutil
                folder = archive.evidence_directory(store, "trial")
                if folder.exists():
                    shutil.rmtree(folder)
                folder.mkdir(parents=True)
                logs, jobs = [], []
                for raw in responses:
                    if raw.startswith(b"{"):
                        receipt_data = json.loads(raw)
                        job = receipt_data["job_id"]
                        jobs.append(dict(job_id=job, status=receipt_data["status"], raw=raw.decode()))
                    else:
                        logs.append(raw)
                with patch.object(archive.provenance, "Queue") as source:
                    source.return_value.execute.return_value = json.dumps(jobs).encode()
                    archive.provenance.capture("trial", run["harness"], route, run["remote_workspace"], folder)
                queue.return_value.read_remote.side_effect = [b'{"invalid":[],"failed":[]}\n' + log for log in logs]
                record = dict(task_id="trial", slug="sample")
                archive.collect_files(store, dict(run, jobs=[j["job_id"] for j in jobs],
                                                  failed_jobs=[j["job_id"] for j in jobs if j["status"] == "failed"]),
                                      record, folder)
                record["files"] = {p.name: archive.digest(p) for p in folder.iterdir()}
                return verification.bind_archive(folder, ws, record, trial)

            with patch.object(archive, "Queue") as queue:
                import shlex
                from rasbot.precision.hardware.atk_log_summary import read_at_submission
                def execute(cmd, data=None):
                    if cmd.startswith('PATH="$PWD/.venv/bin:$PATH" python3 -I - '):
                        if shlex.split(cmd)[-1] == "input" or b"def statistic_rows(" in (data or b""):
                            return b"{}"
                        _, relative, submitted, job_id = shlex.split(cmd)[-4:]
                        return read_at_submission(ws, relative, submitted, job_id)
                    return b"queue tool fingerprint"
                queue.return_value.execute.side_effect = execute
                responses_for_task = [json.dumps(receipt).encode(), b"| id_1 |\n| cpu_ref | test | True |\n"]
                result = collect(responses_for_task)
                self.assertTrue(result["validation"]["passed"])
                self.assertEqual(trial["suite_jobs"]["official"]["sha256"],
                                 hashlib.sha256((ws / receipt["test_suite_json"]).read_bytes()).hexdigest())
                # A receipt-bound snapshot remains verifiable after the workspace is synced again.
                frozen = dict(receipt, submitted_at="2000-01-01T12:00:00")
                original.write_bytes(b"[]")
                self.assertTrue(collect([json.dumps(frozen).encode(), responses_for_task[1]])["validation"]["passed"])
                self.assertEqual(trial["suite_jobs"]["official"]["sha256"], snapshot.parent.name)
                self.assertEqual(json.loads(Path(trial["verified_input"]).read_bytes())["official"], suite)
                original.write_bytes(snapshot.read_bytes())
                # The report claims a pass. A genuine mismatch is evidence for the benchmark.
                from rasbot.precision.benchmark.observations import measure
                report["s3_analysis"] = {"failure_groups": []}
                (ws / "03_report/analysis.json").write_text(json.dumps(report))
                queue.return_value.execute.reset_mock()
                responses_for_task = [json.dumps(receipt).encode(), b"| id_1 |\n| cpu_ref | test | False |\n"]
                result = collect(responses_for_task)
                self.assertTrue(result["validation"]["passed"])
                observed = measure("sample", trial)
                self.assertEqual(observed["failed"], {1})
                # A present-day file cannot establish the input for a past submission.
                stale = dict(receipt, test_suite_json=original.relative_to(ws).as_posix())
                responses_for_task = [json.dumps(stale).encode(), b"original log"]
                collect(responses_for_task)
                self.assertEqual((Path(trial["verified_input"]).parent / "log-official.txt").read_bytes(), b"original log")
                with self.assertRaisesRegex(ValueError, "official.*提交时的用例"):
                    measure("sample", trial)
                failed = dict(receipt, job_id="first", status="failed", result_exit_code=1, submitted_at=None, output_index=None)
                report["evidence"]["job_ids"] = ["first", "official"]
                report_path = ws / "03_report/analysis.json"
                report_path.write_text(json.dumps(report))
                responses_for_task = [json.dumps(failed).encode(), json.dumps(receipt).encode(),
                                                               b"| id_1 |\n| cpu_ref | test | True |\n"]
                self.assertTrue(collect(responses_for_task)["validation"]["passed"])
                self.assertTrue((store.root / "runs/trial/evidence/receipt-first.json").is_file())
                self.assertEqual(measure("sample", trial)["passed"], {1})
                # Native provenance can identify a failed attempt omitted from the report.
                report["evidence"]["job_ids"] = ["official"]
                report_path.write_text(json.dumps(report))
                later = dict(receipt, submitted_at='2099-01-01T12:00:00', started_at='2099-01-01T12:05:00')
                earlier = dict(failed, output_index=1, submitted_at='2099-01-01T10:00:00', finished_at='2099-01-01T11:00:00')
                responses_for_task = [json.dumps(later).encode(), b"| id_1 |\n| cpu_ref | test | True |\n",
                                                            json.dumps(earlier).encode(), b"case id_1: timeout\n"]
                collect(responses_for_task)
                observation = measure('sample', trial)
                self.assertEqual(observation['passed'], {1})
                self.assertEqual(observation['failed'], set())
                self.assertIn('log-first.txt', trial['evaluation_hashes'])
                report["evidence"]["job_ids"] = ["first"]
                report_path.write_text(json.dumps(report))
                responses_for_task = [json.dumps(failed).encode()]
                collect(responses_for_task)
                with self.assertRaisesRegex(ValueError, "没有可核验的有效精度比较"):
                    measure("sample", trial)
                report["evidence"]["job_ids"] = ["official"]
                report_path.write_text(json.dumps(report))
                receipt["workspace"] = "/remote/.runs/unrelated"
                responses_for_task = [json.dumps(receipt).encode()]
                with self.assertRaisesRegex(ValueError, "receipt mismatch"):
                    collect(responses_for_task)

                # Two batches without a canonical combined ATK input.
                receipt["workspace"] = run["remote_workspace"]
                original.unlink()
                # Two cases run even though the source default is one and the workspace suggests nine.
                (ws / "02_atk_run/atk_run_config.json").write_text('{"max_cases":9}')
                template = ws / "01_generate/submission/test_suite.template.json"
                template.write_text('{"private_template":true}')
                report.update(s3_analysis=dict(failure_groups=[]),
                              atk_observed=dict(total_cases=2,accuracy_pass=2,accuracy_false=0),
                              evidence=dict(job_ids=["one","two"]))
                report_path.write_text(json.dumps(report))
                rules=[dict(suite[0],id=n, inputs=[{"dtype":"fp16", "shape":[n]}]) for n in (1,2)]
                (ws/"01_generate/submission/test_suite.json").unlink()
                evidence=[]
                for name, row in zip(("one","two"),rules):
                    path="02_atk_run/atk_input/"+name+".json"
                    (ws/path).write_text(json.dumps([row]))
                    path = freeze_suite(ws.resolve(), path, name).relative_to(ws.resolve()).as_posix()
                    evidence.extend([json.dumps(dict(receipt,job_id=name,test_suite_json=path)).encode(),
                                     f"| id_{row['id']} |\n| cpu_ref | test | True |\n".encode()])
                responses_for_task=evidence
                result=collect(responses_for_task)
                self.assertEqual(json.loads(Path(result["verified_input"]).read_bytes()), {"one": [rules[0]], "two": [rules[1]]})
                from rasbot.precision.execution.evidence import generation_integrity
                self.assertEqual(generation_integrity(result)["status"],"verified")
                self.assertEqual(measure("sample",trial)["case_count"],2)
                Path(result["verified_input"]).write_bytes(b"[]")
                self.assertEqual(generation_integrity(result)["status"],"invalid")
                responses_for_task=evidence[:3]+[evidence[1]]
                partial = collect(responses_for_task)
                self.assertTrue(partial["validation"]["passed"])
                self.assertEqual(measure("sample", trial)["passed"], {1})

                # A focused job can reuse a case ID with a different input and no usable log.
                report["evidence"] = dict(job_ids=["one", "probe"], formal_job_ids=["one"])
                report_path.write_text(json.dumps(report))
                (ws / "01_generate/submission/test_suite.json").write_text(json.dumps([rules[0]]))
                probe = dict(receipt, job_id="probe", test_suite_json="02_atk_run/atk_input/probe.json",
                             focused=True)
                probe_row = dict(rules[1], id=1, inputs=[{"dtype": "fp32", "shape": [2]}])
                (ws / probe["test_suite_json"]).write_text(json.dumps([probe_row]))
                probe["test_suite_json"] = freeze_suite(ws.resolve(), probe["test_suite_json"], "probe").relative_to(ws.resolve()).as_posix()
                responses = evidence[:2] + [json.dumps(probe).encode(), b""]
                for declared in (["one"], ["probe"], None):
                    if declared is None:
                        del report["evidence"]["formal_job_ids"]
                    else:
                        report["evidence"]["formal_job_ids"] = declared
                    report_path.write_text(json.dumps(report))
                    responses_for_task = list(responses)
                    result = collect(responses_for_task)
                    self.assertTrue(result["validation"]["passed"])
                    archived = json.loads(Path(result["verified_input"]).read_bytes())
                    available = {"one": [rules[0]], "probe": [probe_row]}
                    self.assertEqual(archived, available)
                    self.assertIn("receipt-probe.json", trial["evaluation_hashes"])
                    self.assertEqual(measure("sample", trial)["case_count"], 1)

    def test_task_completion_never_calls_independent_evaluator(self):
        from rasbot.precision.execution.driver import tick
        driver = Mock()
        driver.engine.client = mock_client()
        driver.engine.client.url = "local"
        driver.engine.client.session_context.return_value = [{"type":"idle", "outcome":"succeeded"}]
        driver.store.get.return_value = {"state":"engine_running", "result":{}}
        run = dict(id="trial", root=".", trials=[dict(session_id="s", report_path="report.md")],
                   state="session_running", engine_url="local", engine_id="opencode", evolution_trial=True,
                   queue_route={"root": "/remote"}, remote_workspace_suffix=".runs/rasbot-trial")
        run["preparation_started_at"] = "2026-12-04T01:00:00+00:00"
        observed = dict(queue_receipts=[dict(job_id="real",status="completed")])
        log_obs = dict(status="verified", jobs=["real"], job_errors=[], total_cases=1, execution_success=1,
                       accuracy_pass=1, accuracy_false=0, accuracy_unavailable=0, execution_error=0,
                       missing_log=0, ambiguous=0, non_deterministic=0, comparison_count=1, all_cases_compared=True)
        with patch("rasbot.precision.execution.driver.observe", return_value=observed), \
             patch("rasbot.precision.execution.driver.observe_atk_logs",
                   side_effect=lambda *_, **__: observed.update(atk_log_observed=log_obs)), \
             patch.object(archive, "retain", side_effect=OSError("disk full")) as retain, \
             patch.object(verification, "load_cell") as evaluate:
            tick(driver, run)
            retain.assert_called_once_with(driver.store, run)
            evaluate.assert_not_called()
        result = driver.complete_native.call_args.args[1]
        self.assertEqual(driver.complete_native.call_args.kwargs["target"], "task_succeeded")
        self.assertEqual(result["session_user_messages"], 0)
        self.assertEqual(result["evidence_archive"]["status"], "partial")
        self.assertIn("disk full", result["evidence_archive"]["reason"])
        self.assertEqual(result["task_timing"]["preparation_started_at"], run["preparation_started_at"])
        self.assertTrue(result["task_timing"]["delivery_checked_at"].endswith("+00:00"))

    def test_all_six_cells_launch_the_requested_version_as_native_workflows(self):
        from contextlib import nullcontext
        evo = Mock()
        evo.runtime.store.connect.return_value = nullcontext(object())
        run = dict(
            timeline=[], id="experiment", root=str(Path("evolution-task").resolve()), agent_id="precision", trials=[],
            slugs=["diag", "holdout", "other"],
            baseline="baseline-harness",
            candidate="candidate-harness",
            model={},
        )
        run["benchmark"] = {"tasks": [dict(slug=s, mandatory=i < 2) for i, s in enumerate(run["slugs"])]}
        for _ in range(6):
            native.enqueue(evo, run)
        calls = evo.runtime.create.call_args_list
        self.assertEqual([c.args[1:] for c in calls],
                         [(s, v) for s in run["slugs"] for v in ("baseline-harness", "candidate-harness")])
        self.assertTrue(all(c.kwargs["evolution_trial"] for c in calls))
        for call in calls:
            self.assertEqual(set(vars(call.kwargs["execution_inputs"])), {"fixed_inputs", "remote_workspace_suffix"})
        self.assertEqual(len({c.kwargs["request_id"] for c in calls}), 6)
        run["trials"] = []
        native.enqueue(evo, run)
        self.assertEqual(evo.runtime.create.call_args, calls[0])

    def test_parent_crash_reuses_one_model_bound_workflow(self):
        from rasbot.runtime import Runtime
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            configure_queue(store.root)
            from rasbot.agents import AgentRegistry
            from rasbot.precision.agent import PrecisionAgent
            agent = PrecisionAgent(Path(tmp))
            registry = AgentRegistry([agent])
            agent.catalog = Mock()
            agent.eligible = Mock(return_value=True)
            agent.catalog.return_value = ["a"]
            runtime = Runtime(store, registry=registry)
            version = store.version({"agent_id": "precision", "execution_files": {}})
            evo = Mock(runtime=runtime)
            run = dict(timeline=[], id="evolution-task", root=str(store.root / "evolution/evolution-task"), agent_id="precision", trials=[], slugs=["a"], baseline=version, model={"id":"model"})
            run["benchmark"] = {"tasks": [dict(slug="a", mandatory=False)]}
            evo.save.side_effect = RuntimeError("parent write failed")
            with self.assertRaises(RuntimeError):
                native.enqueue(evo, run)
            self.assertEqual(run["trials"], [])
            with store.connect() as db:
                for table in ("tasks", "task_workflows", "events"):
                    self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
            evo.save.side_effect = None
            native.enqueue(evo, run)
            with self.assertRaisesRegex(ValueError, "binding changed"):
                native.enqueue(evo, dict(run, trials=[], model={"id":"other"}))
            with self.assertRaisesRegex(ValueError, "binding changed"):
                native.enqueue(evo, dict(run, trials=[], root=str(store.root / "another-evolution-task")))
            with self.assertRaisesRegex(ValueError, "binding changed"):
                runtime.create("precision", "a", request_id=run["trials"][0]["task_id"])
            with store.connect() as c:
                import json
                rows = c.execute("SELECT task_id,body FROM task_workflows").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0][0], run["trials"][0]["task_id"])
                self.assertEqual(json.loads(rows[0][1])["model"], run["model"])

    def test_inconsistent_task_state_cannot_start_evaluation(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            version = store.version({})
            tid = create_workflow(store, "precision", "a", version, evolution_trial=True)
            with store.connect() as c:
                c.execute("UPDATE task_workflows SET body=? WHERE task_id=?",
                          (json.dumps(dict(state="task_succeeded", root=tmp, trials=[{}])), tid))
            evo = Mock(store=store)
            evo.save.side_effect = lambda run, event, **kwargs: run
            run = dict(state="native_cell", baseline=version,
                       benchmark=dict(schema="test",tasks=[dict(slug="a",kind="independent",mandatory=False)]), trials=[dict(task_id=tid, slug="a", role="baseline")])
            self.assertEqual(native.advance(evo, run)["state"], "inconclusive")
            self.assertIn("未完成", run["reason"])

    def test_missing_archive_leaves_original_task_completed_without_remote_fallback(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            version = store.version({})
            tid = create_workflow(store, "precision", "sample", version, evolution_trial=True)
            root = store.root / "runs" / tid
            root.mkdir(parents=True)
            flow = dict(id=tid, state="task_succeeded", root=str(root), trials=[{}])
            store.transition(tid, "queued", "task_succeeded", {"session_outcome":"succeeded",
                                                          "delivery_status":"insufficient"})
            with store.connect() as c:
                c.execute("UPDATE task_workflows SET active=0,body=? WHERE task_id=?", (json.dumps(flow), tid))
            evo = Mock(store=store)
            evo.save.side_effect = lambda r, event, **kwargs: r
            run = dict(state="native_cell", baseline=version,
                       benchmark=dict(schema="test",tasks=[dict(slug="sample",kind="independent",mandatory=False)]), trials=[dict(task_id=tid,role="baseline",slug="sample")])
            before=store.get(tid)
            self.assertEqual(native.advance(evo,run)["state"], "native_evaluation")
            with patch.object(archive.provenance, "Queue") as queue:
                native.advance(evo, run)
                queue.assert_not_called()
            self.assertEqual(run["state"], "inconclusive")
            self.assertEqual(before, store.get(tid))
            self.assertIn("缺少任务原始证据", run["reason"])
            self.assertEqual(run["trials"][0]["evaluation"]["state"], "failed")
            self.assertFalse((root / "evidence").exists())
            self.assertFalse((root / "evaluation").exists())

    def test_cancel_wins_during_final_collection(self):
        from rasbot.precision.execution.workflow import PrecisionWorkflows
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            tid = create_workflow(store, "precision", "a", store.version({}), evolution_trial=True)
            flow = PrecisionWorkflows(SimpleNamespace(store=store), Mock())
            store.transition(tid, "queued", "engine_running", {})
            run = flow.detail(tid)
            run["trials"][0]["report_path"] = str(Path(tmp) / "analysis.json")
            store.transition(tid, "engine_running", "cancelled", {})
            flow.complete_native(run, {"unexpected": True}, target="task_succeeded")
            self.assertEqual(store.get(tid)["state"], "cancelled")
            self.assertEqual(flow.detail(tid)["state"], "inconclusive")
            self.assertEqual(flow.detail(tid)["trials"], run["trials"])

    def test_completed_task_and_workflow_are_idempotent(self):
        from rasbot.precision.execution.workflow import PrecisionWorkflows
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            tid = create_workflow(store, "precision", "a", store.version({}), evolution_trial=True)
            flow = PrecisionWorkflows(SimpleNamespace(store=store), Mock())
            store.transition(tid, "queued", "engine_running", {})
            run = flow.detail(tid)
            stale = flow.detail(tid)
            run["trials"][0]["report_path"] = str(Path(tmp) / "analysis.json")
            store.transition(tid, "engine_running", "validating", {})
            flow.complete_native(run, {"proof": "original"}, target="task_succeeded")
            flow.complete_native(stale, {"proof": "duplicate"}, target="task_succeeded")
            self.assertEqual(flow.detail(tid)["state"], "task_succeeded")
            self.assertEqual(store.get(tid)["result"], {"proof": "original"})
