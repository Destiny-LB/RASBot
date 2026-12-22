from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, RLock
import unittest
from unittest.mock import Mock, patch

from hardware_fixture import configure_queue, mock_queue_probe
from rasbot.core import Store
from rasbot.engines.acp_transport import RequestUnconfirmed, Transport
from rasbot.engines.claude import ClaudeClient
from rasbot.precision.execution.workflow import PrecisionWorkflows, create_workflow
from rasbot.precision.hardware.environment import Environment, ROLES
from rasbot.task_management.sessions import Service
from rasbot.settings import Settings


class PrecisionSessionLifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = Store(root / 'data')
        self.client = ClaudeClient(self.store.root)
        self.transport = self.client.transport = Mock()
        self.transport.process.poll.return_value = None
        self.transport.call.return_value = {'sessionId': 's', 'configOptions': [{'id': 'mode', 'currentValue': 'default'}]}
        self.driver = PrecisionWorkflows(Mock(store=self.store, repo=root), Mock(client=self.client))
        self.task = create_workflow(self.store, 'precision', 'sample', self.store.version({'execution_files': {}}))
        work = self.store.root / 'runs' / self.task / 'workspace' / 'sample'
        work.mkdir(parents=True)
        configure_queue(self.store.root)
        mock_queue_probe(self)
        self.scan = self.enter_patch("rasbot.precision.hardware.atk_queue.Queue.read_remote",
                                     return_value=b'{"status":"verified","receipts":[]}')
        self.enter_patch('rasbot.precision.execution.driver.adopted_execution_tree', return_value=root)
        self.enter_patch('rasbot.precision.execution.driver.prepare_workspace', return_value=work)

    def enter_patch(self, target, **kwargs):
        p = patch(target, **kwargs)
        value = p.start()
        self.addCleanup(p.stop)
        return value

    def advance(self):
        self.driver.advance_once(self.driver.detail(self.task))

    def test_restart_waits_for_ssh_before_start_and_after_engine_reply(self):
        from rasbot.precision.evaluation import protocol
        env = Environment(self.driver.runtime, self.driver.engine)
        env.public = Mock(return_value={"all_connected": True})
        self.advance()
        self.assertEqual(self.store.get(self.task)["state"], "queued")
        self.assertNotIn("preparation_started_at", self.driver.detail(self.task))
        self.transport.submit.assert_not_called()
        run = {"state": "evaluating"}
        self.assertIs(protocol.enqueue(self.driver, run), run)
        configure_queue(self.store.root)
        env.connection_id = "first"
        reply = self.transport.submit.return_value = Future()
        self.advance()
        env = Environment(self.driver.runtime, self.driver.engine)
        self.driver = PrecisionWorkflows(self.driver.runtime, self.driver.engine)
        self.advance()
        self.assertEqual(self.store.get(self.task)["state"], "engine_running")
        reply.set_result({"stopReason": "end_turn"})
        self.advance()
        self.assertEqual(self.store.get(self.task)["state"], "validating")
        self.scan.assert_not_called()
        configure_queue(self.store.root)
        env.public = Mock(return_value={"all_connected": True})
        env.connection_id = "second"
        self.advance()
        task = self.store.get(self.task)
        self.assertEqual(task["state"], "validation_failed")  # reachable but empty
        self.assertTrue(task["result"]["task_timing"]["interrupted"])
        self.transport.submit.assert_called_once()

    def finish_turn(self):
        reply = self.transport.submit.return_value = Future()
        self.advance()
        reply.set_result({"stopReason": "end_turn"})

    def finish_with_report(self):
        reply = self.transport.submit.return_value = Future()
        self.advance()
        ws = Path(self.driver.detail(self.task)["workspace"])
        (ws / "03_report").mkdir()
        (ws / "03_report/precision_fault_report.md").write_text("Report")
        reply.set_result({"stopReason": "end_turn"})
        self.scan.return_value = (b'{"status":"verified","receipts":[{"job_id":"a","status":"completed"}],'
                                  b'"summary":{"status":"verified","comparison_count":1}}')

    def test_disappearing_job_blocks_otherwise_valid_delivery(self):
        self.finish_with_report()
        retain = self.enter_patch("rasbot.precision.execution.archive.retain")
        self.scan.side_effect = [
            b'{"status":"verified","receipts":[{"job_id":"a","status":"completed"},{"job_id":"b","status":"running"}]}',
            self.scan.return_value,
        ]
        self.advance()
        self.driver = PrecisionWorkflows(self.driver.runtime, None)
        self.advance()
        task = self.store.get(self.task)
        self.assertEqual(task["state"], "validation_failed")
        self.assertEqual(task["result"]["jobs"], ["a", "b"])
        self.assertEqual(task["result"]["missing_job_ids"], ["b"])
        self.assertEqual(task["result"]["reason_code"], "missing_execution_receipt")
        self.assertEqual(task["result"]["evidence_archive"]["status"], "partial")
        retain.assert_not_called()

    def test_late_job_seen_only_during_archive_must_also_finish(self):
        from rasbot.precision.execution import archive
        self.finish_with_report()
        capture = self.enter_patch("rasbot.precision.execution.provenance.capture", return_value=dict(
            status="verified", jobs=[dict(job_id="a", status="completed"), dict(job_id="late", status="running")]))
        self.advance()
        self.assertEqual(self.store.get(self.task)["state"], "validating")
        self.assertNotIn("checked_delivery", self.driver.detail(self.task))
        self.advance()
        task = self.store.get(self.task)
        self.assertEqual(task["state"], "validation_failed")
        self.assertEqual(task["result"]["missing_job_ids"], ["late"])
        self.assertFalse(archive.evidence_directory(self.store, self.task).exists())
        capture.assert_called_once()

    def test_archive_reconnect_keeps_first_delivery_time_across_restart(self):
        from datetime import datetime, timedelta
        from rasbot.precision.execution import archive
        from rasbot.precision.benchmark.efficiency import task_duration
        self.finish_with_report()
        start = datetime.fromisoformat(self.driver.detail(self.task)["preparation_started_at"])
        checked = (start + timedelta(seconds=60)).isoformat()
        clock = self.enter_patch("rasbot.precision.execution.driver.now", return_value=checked)
        retain = self.enter_patch("rasbot.precision.execution.archive.retain",
                                  side_effect=[archive.HardwareDisconnected("offline"), {"status":"complete"}])
        self.advance()
        self.assertEqual(self.store.get(self.task)["state"], "validating")
        self.driver = PrecisionWorkflows(self.driver.runtime, None)
        clock.return_value = (start + timedelta(seconds=360)).isoformat()
        with patch("rasbot.precision.execution.driver.hardware_ready", return_value=False):
            self.advance()
        self.assertEqual(retain.call_count, 1)
        self.store.hardware_environment = Mock(connection_id="different")
        with patch("rasbot.precision.execution.driver.hardware_ready", return_value=True):
            self.advance()
        task = self.store.get(self.task)
        self.assertEqual(task["state"], "task_succeeded")
        timing = task["result"]["task_timing"]
        self.assertEqual(timing["delivery_checked_at"], checked)
        self.assertEqual(task_duration(task["result"]["queue_receipts"], timing)["effective_seconds"], 60)
        self.assertNotIn("checked_delivery", self.driver.detail(self.task))
        self.scan.assert_called_once()
        self.assertEqual(retain.call_count, 2)

    def test_wait_for_all_workspace_jobs_before_collecting_once(self):
        self.finish_with_report()
        retain = self.enter_patch("rasbot.precision.execution.archive.retain", return_value={"status":"complete"})
        for status in ("queued", "running", "completed"):
            if status == "running":
                self.transport.reader.is_alive.return_value = False
                self.driver = PrecisionWorkflows(self.driver.runtime, None)
            self.scan.return_value = (
                '{"status":"verified","receipts":[{"job_id":"a","status":"completed"},'
                '{"job_id":"b","status":"' + status + '"}],'
                '"summary":{"status":"verified","comparison_count":1}}').encode()
            self.advance()
            task = self.store.get(self.task)
            if status != "completed":
                self.assertEqual(task["state"], "validating")
                retain.assert_not_called()
        self.assertEqual(task["state"], "task_succeeded")
        self.assertEqual(task["result"]["jobs"], ["a", "b"])
        self.assertEqual(task["result"]["session_outcome"], "succeeded")
        self.assertEqual(task["result"]["session_user_messages"], 1)
        self.assertEqual(sum(e["kind"] == "panel.snapshot" for e in task["events"]), 1)
        self.assertEqual(self.scan.call_count, 3)
        self.assertNotIn("interrupted", task["result"]["task_timing"])
        self.assertEqual(sum(e["kind"] == "state.validating" for e in task["events"]), 1)
        retain.assert_called_once()
        self.transport.submit.assert_called_once()

    def test_cancel_after_engine_exit_waits_for_damaged_known_receipt(self):
        self.finish_turn()
        self.scan.return_value = b'{"status":"verified","receipts":[{"job_id":"mine","status":"running"}]}'
        self.advance()
        self.driver.stop(self.task)
        self.driver = PrecisionWorkflows(self.driver.runtime, None)
        self.enter_patch("rasbot.precision.hardware.atk_queue.Queue.execute", side_effect=[
            b'{"active":[],"unassigned_receipts":["mine"]}',
            b'{"active":[],"unassigned_receipts":["stray"]}',
        ])
        self.advance()
        self.assertEqual(self.store.get(self.task)["state"], "stopping")
        self.assertIn("mine", self.driver.detail(self.task)["stop_error"])
        self.advance()
        self.assertEqual(self.store.get(self.task)["state"], "cancelled")

    def test_seal_exception_still_cancels_known_jobs_and_cannot_confirm_stop(self):
        self.finish_turn()
        self.driver.stop(self.task)
        seal = self.enter_patch("rasbot.precision.execution.driver.submissions_finished",
                                side_effect=[RuntimeError("seal failed"), True, True])
        cancel = self.enter_patch("rasbot.precision.execution.driver.cancel_active_jobs",
                                  side_effect=[[], ["late"], []])
        self.advance()
        self.assertEqual(self.store.get(self.task)["state"], "stopping")
        self.assertIn("seal failed", self.driver.detail(self.task)["stop_error"])
        cancel.assert_called_once()
        self.advance()
        self.assertEqual(self.store.get(self.task)["state"], "stopping")
        self.advance()
        self.assertEqual(self.store.get(self.task)["state"], "cancelled")
        self.assertEqual((seal.call_count, cancel.call_count), (3, 3))

    def test_damaged_previously_seen_job_is_not_ignored_or_eligible_for_promotion(self):
        self.finish_turn()
        self.scan.side_effect = [
            b'{"status":"verified","receipts":[{"job_id":"mine","status":"running"}]}',
            b'{"status":"verified","receipts":[{"job_id":"other","status":"running"}],"unassigned_receipts":["mine"]}',
            b'{"status":"verified","receipts":[],"unassigned_receipts":["mine"]}',
        ]
        retain = self.enter_patch("rasbot.precision.execution.archive.retain")
        self.advance()
        self.assertEqual(self.store.get(self.task)["state"], "validating")
        self.advance()
        self.assertEqual(self.store.get(self.task)["state"], "validating")
        self.advance()
        task = self.store.get(self.task)
        self.assertEqual(task["state"], "validation_failed")
        self.assertEqual(task["result"]["reason_code"], "damaged_receipt")
        self.assertIn("mine", task["result"]["error"])
        self.assertEqual(task["result"]["evidence_archive"]["status"], "partial")
        retain.assert_not_called()

    def test_stop_waits_for_inflight_submission_and_drains_late_job(self):
        from rasbot.precision.hardware import submit_job
        self.finish_turn()
        root = Path(self.driver.detail(self.task)["root"])
        started, release = Event(), Event()
        def execute(command, script):
            if "--seal" in command:
                return b"sealed" if release.is_set() else b"busy"
            started.set()
            if not release.wait(5):
                raise AssertionError("stop did not run")
            raise TimeoutError("reply lost")
        self.enter_patch("rasbot.precision.hardware.submit_job.Queue.execute", side_effect=execute)
        cancel = self.enter_patch("rasbot.precision.execution.driver.cancel_active_jobs",
                                  side_effect=[[], ["late"], []])
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(submit_job.submit, root, "02_atk_run/atk_input/run.json", "late")
            try:
                self.assertTrue(started.wait(5))
                self.driver.stop(self.task)
                self.advance()
                self.assertEqual(self.store.get(self.task)["state"], "stopping")
                with self.assertRaisesRegex(ValueError, "未在执行"):
                    submit_job.submit(root, "02_atk_run/atk_input/run.json", "new")
            finally:
                release.set()
            with self.assertRaises(TimeoutError):
                pending.result()
        self.driver = PrecisionWorkflows(self.driver.runtime, self.driver.engine)
        self.advance()
        self.assertEqual(self.store.get(self.task)["state"], "stopping")
        self.assertFalse(list(root.glob(".atk-submit-*")))
        self.advance()
        self.assertEqual(self.store.get(self.task)["state"], "cancelled")
        self.assertEqual(cancel.call_count, 3)

    def test_lost_reply_with_late_progress_requires_confirmed_close(self):
        reply = self.transport.submit.return_value = Future()
        self.advance()
        reply.set_exception(ConnectionError("transport lost"))
        self.client.active.clear()
        def resumed(method, params):
            if method == "session/resume":
                self.client.journal("s", "update", dict(sessionUpdate="agent_message_chunk",
                                   content=dict(type="text", text="late")))
            return {"sessionId": "s", "configOptions": [{"id":"mode","currentValue":"default"}]}
        self.transport.call.side_effect = resumed
        self.driver.stop(self.task)
        self.enter_patch("rasbot.precision.execution.driver.cancel_active_jobs", return_value=[])
        self.advance()
        self.assertTrue(self.driver.detail(self.task)["close_uncertain_session"])
        self.assertEqual(self.store.get(self.task)["state"], "stopping")
        self.advance()
        self.assertTrue(self.client.session("s")[1])
        self.assertEqual(self.store.get(self.task)["state"], "cancelled")
        self.transport.write.assert_not_called()
        self.assertFalse(Settings(self.store).blocker())

    def test_worker_finishing_during_scheduling_cannot_reopen_terminal_task(self):
        self.finish_turn()
        stale = self.driver.detail(self.task)

        def finish_previous_worker():
            self.advance()
            return False

        worker = self.driver.workers[self.task] = Mock()
        worker.is_alive.side_effect = finish_previous_worker
        self.driver.tick_all()
        for thread in self.driver.workers.values():
            thread.join(5)
        self.driver.advance_once(stale)
        task = self.store.get(self.task)
        self.assertEqual(task['state'], 'validation_failed')
        self.assertEqual(sum(e['kind'] == 'state.validating' for e in task['events']), 1)
        self.assertFalse(Settings(self.store).blocker())

    def test_stop_between_session_binding_and_dispatch_prevents_prompt(self):
        transition = self.store.transition

        def stop_after_binding(tid, before, after, result):
            changed = transition(tid, before, after, result)
            if changed and after == 'engine_running':
                self.driver.stop(tid)
            return changed

        with patch.object(self.store, 'transition', side_effect=stop_after_binding):
            self.advance()
        self.transport.submit.assert_not_called()
        self.assertEqual(self.store.get(self.task)['state'], 'stopping')
        self.assertEqual(self.driver.detail(self.task)['state'], 'stopping')

    def test_stop_after_worker_check_cannot_transition_to_validation(self):
        self.finish_turn()
        get = self.store.get

        def stop_after_read(tid):
            task = get(tid)
            if task['state'] == 'engine_running':
                self.driver.stop(tid)
            return task

        with patch.object(self.store, 'get', side_effect=stop_after_read):
            self.advance()
        self.assertEqual(get(self.task)['state'], 'stopping')
        self.assertEqual(self.driver.detail(self.task)['state'], 'stopping')

    def test_mode_timeout_keeps_owner_for_delete_if_first_close_fails(self):
        self.transport.call.side_effect = [
            {'sessionId': 's'}, RequestUnconfirmed('session/set_config_option', Future()),
            ConnectionError('disconnected'), {},
        ]
        self.advance()
        task = self.store.get(self.task)
        self.assertEqual(task['state'], 'execution_failed')
        self.assertEqual([e['payload']['session_id'] for e in task['events'] if e['kind'] == 'session.created'], ['s'])
        self.assertFalse(self.client.session('s')[1])
        self.store.delete_task(self.task, self.client)
        self.transport.call.assert_called_with('session/close', {'sessionId': 's'})
        self.transport.submit.assert_not_called()
        with self.assertRaises(ValueError):
            self.client.session('s')

    def test_session_new_reply_after_delete_releases_remote_session(self):
        late = Future()
        self.transport.call.side_effect = [RequestUnconfirmed('session/new', late), {}]
        forgotten = Event()
        forget = self.client.forget
        def mark_done(sid):
            forget(sid)
            forgotten.set()
        self.client.forget = mark_done
        self.advance()
        self.store.delete_task(self.task, self.client)
        late.set_result({'sessionId': 's'})
        self.assertTrue(forgotten.wait(5))
        self.transport.call.assert_called_with('session/close', {'sessionId': 's'})
        self.transport.submit.assert_not_called()

    def test_uncertain_write_accepts_late_reply_without_resubmission(self):
        # Exercise the actual transport's request matching after a write error.
        wire = Transport.__new__(Transport)
        wire.lock, wire.pending, wire.counter = RLock(), {}, 0
        wire.write = Mock(side_effect=RuntimeError('write unconfirmed'))
        self.transport.submit.side_effect = wire.submit
        self.advance()
        self.advance()
        self.assertEqual(self.driver.detail(self.task)['state'], 'submission_unknown')
        self.assertEqual(self.store.get(self.task)['state'], 'engine_running')
        wire.pending[1].set_result({'stopReason': 'end_turn'})
        self.advance()
        # Confirmed finish with an empty workspace runs the normal validation path.
        self.assertEqual(self.store.get(self.task)['state'], 'validation_failed')
        self.assertEqual(self.store.get(self.task)['result']['session_outcome'], 'succeeded')
        self.transport.submit.assert_called_once()

    def test_user_stop_drains_queue_even_when_close_times_out(self):
        self.transport.submit.side_effect = RequestUnconfirmed('session/prompt', Future())
        self.advance()
        self.driver.stop(self.task)
        queue = self.enter_patch('rasbot.precision.hardware.atk_queue.Queue')
        queue.return_value.execute.side_effect = [b'{"active":["job"]}', b'{"active":[]}', b'{"active":[]}']
        self.advance()
        self.assertTrue(self.driver.detail(self.task)['close_uncertain_session'])
        late = Future()
        self.transport.call.side_effect = RequestUnconfirmed('session/close', late)
        self.advance()
        self.assertEqual(queue.return_value.execute.call_count, 2)
        self.assertEqual(self.store.get(self.task)['state'], 'stopping')
        late.set_result({})
        self.advance()
        self.assertEqual(self.store.get(self.task)['state'], 'cancelled')
        closes = [c for c in self.transport.call.call_args_list if c.args[0] == 'session/close']
        self.assertEqual(len(closes), 1)
        self.transport.submit.assert_called_once()

    def finish_with_late_progress(self):
        self.finish_turn()
        self.client.journal('s', 'update', {'sessionUpdate': 'agent_message_chunk',
                                            'content': {'type': 'text', 'text': 'late progress'}})

    def test_late_progress_after_reply_preserves_transcript_and_finishes_task(self):
        self.finish_with_late_progress()
        self.advance()
        self.assertEqual(self.store.get(self.task)['state'], 'validation_failed')
        self.assertEqual(self.client.context('s')[-1]['type'], 'assistant')

    def test_cancel_after_late_progress_still_drains_queue(self):
        self.finish_with_late_progress()
        self.driver.stop(self.task)
        queue = self.enter_patch('rasbot.precision.hardware.atk_queue.Queue')
        queue.return_value.execute.side_effect = [b'{"active":["active-job"]}', b'{"active":[]}']
        self.advance()
        self.assertEqual(self.store.get(self.task)['state'], 'stopping')
        self.advance()
        self.assertEqual(self.store.get(self.task)['state'], 'cancelled')
        self.transport.write.assert_not_called()

    def test_against_new_prompt_old_receipt_does_not_complete_task(self):
        first, second = Future(), Future()
        self.transport.submit.side_effect = [first, second]
        self.advance()
        first.set_result({'stopReason': 'end_turn'})
        self.client.send_prompt('s', 'follow-up')
        self.advance()
        self.assertEqual(self.store.get(self.task)['state'], 'engine_running')

    def test_panel_waits_for_previous_follow_up_receipt(self):
        initial, first, second = Future(), Future(), Future()
        self.transport.submit.side_effect = [initial, first, second]
        self.advance()
        initial.set_result({'stopReason':'end_turn'})
        self.advance()
        panel = Service(self.driver.runtime, self.client)
        panel.panel_send(self.task, 'A')
        self.assertFalse(panel.panel_view(self.task)['can_send'])
        with self.assertRaisesRegex(ValueError, '上一条消息'):
            panel.panel_send(self.task, 'B')
        self.assertEqual(self.transport.submit.call_count, 2)
        events = self.store.get(self.task)['events']
        self.assertEqual([e['payload']['text'] for e in events if e['kind']=='panel.user_message'], ['A'])
        first.set_result({'stopReason':'end_turn'})
        self.assertTrue(panel.panel_view(self.task)['can_send'])
        panel.panel_send(self.task, 'B')
        second.set_exception(RuntimeError('engine error'))
        self.assertEqual(self.client.prompt_status('s','B'), 'failed')
        self.assertEqual(self.client.prompt_status('s','A'), 'succeeded')

    def test_definitely_unsent_prompt_finishes_the_workflow(self):
        wire = Transport.__new__(Transport)
        wire.lock, wire.pending, wire.counter = RLock(), None, 0
        self.transport.submit.side_effect = wire.submit
        self.advance()
        task = self.store.get(self.task)
        self.assertEqual(wire.counter, 0)
        self.assertEqual(task['state'], 'execution_failed')
        self.assertIn('未发送', task['result']['error'])
        self.assertEqual(self.driver.detail(self.task)['state'], 'inconclusive')
        self.assertEqual(self.client.context('s')[-1]['outcome'], 'failed')

    def test_closed_session_panel_reads_archive_without_resuming_or_sending(self):
        self.transport.submit.side_effect = RequestUnconfirmed('session/prompt', Future())
        self.advance()
        self.driver.stop(self.task)
        self.enter_patch('rasbot.precision.hardware.atk_queue.Queue').return_value.execute.return_value = b'{"active":[]}'
        self.advance()
        self.advance()
        self.assertEqual(self.store.get(self.task)['state'], 'cancelled')
        service = Service(self.driver.runtime, self.client)
        self.transport.reset_mock()
        self.transport.reader.is_alive.return_value = False
        panel = service.panel_view(self.task)
        self.assertEqual(panel['messages'], self.client.context('s'))
        self.assertFalse(panel['can_send'])
        self.assertFalse(panel['can_interrupt'])
        with self.assertRaisesRegex(ValueError, '仅可查看'):
            service.panel_send(self.task, 'follow up')
        self.transport.call.assert_not_called()
        self.transport.submit.assert_not_called()

    def test_deleted_tasks_late_session_cleanup_survives_restart(self):
        original = self.store.root / 'runs' / self.task / 'execution'
        original.mkdir()
        self.enter_patch('rasbot.precision.execution.driver.adopted_execution_tree', return_value=original)
        late = Future()
        attempted = Event()
        def call(method, params):
            if method == 'session/new':
                raise RequestUnconfirmed(method, late)
            self.assertEqual(method, 'session/close')
            attempted.set()
            raise ConnectionError('offline')
        self.transport.call.side_effect = call
        self.advance()
        self.store.delete_task(self.task, self.client)
        late.set_result({'sessionId':'s'})
        self.assertTrue(attempted.wait(5))
        restarted = ClaudeClient(self.store.root)
        restarted.start_transport = Mock(return_value=self.transport)
        settings = Settings(self.store)
        settings.backends['claude'] = Mock()
        settings.backends['claude'].client.return_value = restarted
        self.transport.call.side_effect = None
        settings.retry_session_releases()
        restarted.start_transport.assert_called_once()
        self.assertFalse(original.exists())
        self.transport.call.assert_any_call('session/resume', {
            'sessionId':'s', 'cwd':str(self.store.root), 'mcpServers':[]})
        self.transport.call.assert_called_with('session/close', {'sessionId':'s'})
        with self.assertRaises(ValueError):
            restarted.session('s')
        self.transport.call.reset_mock()
        restarted.retry_releases()
        self.transport.call.assert_not_called()

    def configuration(self):
        self.driver.stop(self.task)
        (self.store.root / 'hardware.json').unlink()
        environment = Environment(self.driver.runtime, self.driver.engine)
        environment.clients = {role: Mock() for role in ROLES}
        environment.nodes = {role: dict(host='localhost', port=22, user='test') for role in ROLES}
        return environment

    def test_configuration_accepts_late_success_without_resubmitting(self):
        environment = self.configuration()
        late = Future()
        self.transport.submit.side_effect = RequestUnconfirmed('session/prompt', late)
        environment.configure()
        environment.tick()
        self.assertEqual(environment.run['state'], 'configuring')
        self.client.journal('s', 'update', dict(sessionUpdate='agent_message_chunk', content=dict(
            type='text', text='{"queue_role":"jump","root":"/test","server":"npu"}')))
        late.set_result({'stopReason':'end_turn'})
        with patch('rasbot.precision.hardware.atk_queue.check_route') as probe:
            environment.tick()
            probe.assert_called_once()
        self.assertEqual(environment.run['state'], 'configured')
        self.transport.submit.assert_called_once()

    def test_lost_configuration_reply_releases_engine_offline(self):
        env = self.configuration()
        turn = self.transport.submit.return_value = Future()
        env.configure()
        turn.set_exception(ConnectionError('EOF'))
        self.transport.reader.is_alive.return_value = False
        env.tick()
        self.assertEqual(env.run['state'], 'inconclusive')
        self.assertFalse(env.engine_switch_blocker())
        self.assertFalse((self.store.root / 'hardware.json').exists())
        self.transport.submit.assert_called_once()

    def test_restart_discards_wait_for_unreachable_configuration_reply(self):
        env = self.configuration()
        self.transport.submit.side_effect = RequestUnconfirmed('session/prompt', Future())
        env.configure()
        env.tick()
        self.assertEqual(env.run['state'], 'configuring')
        restarted = Environment(self.driver.runtime, Mock(client=ClaudeClient(self.store.root)))
        restarted.tick()
        self.assertEqual(restarted.run['state'], 'inconclusive')
        self.assertFalse(restarted.engine_switch_blocker())

    def test_cancel_waits_for_actual_interrupt_acknowledgement(self):
        env = self.configuration()
        turn = Future()
        self.transport.submit.side_effect = RequestUnconfirmed('session/prompt', turn)
        env.configure()
        env.cancel_configuration()
        env.tick()
        self.assertEqual(env.run['state'], 'cancelling')
        self.assertTrue(env.engine_switch_blocker())
        self.transport.write.assert_called_once_with({'method':'session/cancel','params':{'sessionId':'s'}})
        turn.set_result({'stopReason':'cancelled'})
        self.client.journal('s', 'update', {'sessionUpdate':'agent_message_chunk',
                                           'content':{'type':'text','text':'late progress'}})
        env.tick()
        self.assertEqual(env.run['state'], 'cancelled')
        self.assertFalse(env.engine_switch_blocker())

    def test_cancel_racing_with_success_verifies_the_completed_configuration(self):
        env = self.configuration()
        turn = self.transport.submit.return_value = Future()
        env.configure()
        env.cancel_configuration()
        self.client.journal('s', 'update', dict(sessionUpdate='agent_message_chunk', content=dict(
            type='text', text='{"queue_role":"jump","root":"/test","server":"npu"}')))
        turn.set_result({'stopReason':'end_turn'})
        self.client.journal('s', 'update', {'sessionUpdate':'tool_call_update',
                                           'toolCallId':'late','status':'completed'})
        with patch('rasbot.precision.hardware.atk_queue.check_route') as check:
            env.tick()
            check.assert_called_once()
        self.assertEqual(env.run['state'], 'configured')
        self.assertFalse(env.engine_switch_blocker())
        self.transport.submit.assert_called_once()

    def test_cancel_after_restart_waits_for_close_receipt(self):
        env = self.configuration()
        self.transport.submit.return_value = Future()
        env.configure()
        env.cancel_configuration()
        client = ClaudeClient(self.store.root)
        restarted = Environment(self.driver.runtime, Mock(client=client))
        restarted.tick()
        self.assertEqual(restarted.run['state'], 'cancelling')
        self.assertTrue(restarted.engine_switch_blocker())
        client.transport = self.transport
        close = Future()
        self.transport.call.side_effect = [
            {'configOptions':[{'id':'mode','currentValue':'default'}]},
            RequestUnconfirmed('session/close', close)]
        restarted.tick()
        self.assertEqual(restarted.run['state'], 'cancelling')
        close.set_result({})
        restarted.tick()
        self.assertEqual(restarted.run['state'], 'cancelled')
        self.assertFalse(restarted.engine_switch_blocker())
        self.transport.submit.assert_called_once()
