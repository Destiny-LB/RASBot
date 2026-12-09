from rasbot.precision.execution.workflow import create_workflow
import http.client
import json
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from rasbot.__main__ import serve
from rasbot.core import Store
from rasbot.runtime import Runtime


class WebAccessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        runtime = Runtime(Store(temp.name), repo=temp.name)
        self.runtime = runtime
        ready = threading.Event()
        servers = []

        def make_server(address, handler):
            server = ThreadingHTTPServer(address, handler)
            servers.append(server)
            serve_forever = server.serve_forever
            def run():
                ready.set()
                serve_forever()
            server.serve_forever = run
            return server

        server_patch = patch('rasbot.__main__.ThreadingHTTPServer', side_effect=make_server)
        engine_patch = patch('rasbot.settings.Settings.start')
        server_patch.start()
        engine_patch.start()
        self.addCleanup(server_patch.stop)
        self.addCleanup(engine_patch.stop)
        thread = threading.Thread(target=serve, args=(runtime, 0), daemon=True)
        thread.start()
        self.assertTrue(ready.wait(10), 'server did not start')
        self.server = servers[0]
        self.port = self.server.server_port
        self.addCleanup(thread.join, 10)
        self.addCleanup(self.server.shutdown)

    def request(self, method='GET', path='/', headers=(), body=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.putrequest(method, path, skip_host=True)
        for name, value in headers:
            conn.putheader(name, value)
        if body is not None:
            conn.putheader('Content-Length', str(len(body)))
        conn.endheaders(body)
        response = conn.getresponse()
        return response.status, response.read()

    def test_second_process_cannot_invalidate_live_bridge_on_either_port(self):
        root = self.runtime.store.root
        bridge = root / 'ssh-session.json'
        bridge.write_bytes(b'active bridge descriptor')
        for port in (self.port, 0):
            with self.subTest(port=port):
                result = subprocess.run(
                    [sys.executable, '-X', 'utf8', '-m', 'rasbot', 'serve', '--data', str(root),
                     '--repo', str(self.runtime.repo), '--port', str(port)],
                    capture_output=True, encoding='utf8', timeout=10)
                self.assertEqual(result.returncode, 1)
                self.assertIn('该数据目录已有 RASBot 实例运行', result.stderr)
                self.assertEqual(bridge.read_bytes(), b'active bridge descriptor')
                self.assertEqual(self.request(headers=[('Host', f'localhost:{self.port}')])[0], 200)

    def test_state_returns_version_summaries_and_versions_returns_source(self):
        source = 'Precision Harness fixture source'
        version = self.runtime.store.version({'agent_id': 'precision', 'execution_files': {'skill.md': source}})
        headers = [('Host', f'localhost:{self.port}')]
        status, body = self.request('GET', '/api/state', headers)
        self.assertEqual(status, 200)
        summaries = {v['id']: v for v in json.loads(body)['versions']}
        self.assertEqual(summaries[version], {'id': version, 'agent_id': 'precision'})
        self.assertNotIn(source.encode(), body)
        status, body = self.request('GET', '/api/versions', headers)
        self.assertEqual(status, 200)
        detail = next(v for v in json.loads(body)['versions'] if v['id'] == version)
        self.assertEqual(detail['file_diffs'][0]['content'], source)

    def test_analysis_reads_only_the_tasks_own_experiment(self):
        store = self.runtime.store
        version = store.version({'agent_id': 'precision'})
        ordinary = create_workflow(store, 'precision', 'sample', version)
        trial = create_workflow(store, 'precision', 'sample', version, evolution_trial=True, experiment_id='owner')
        diag = {'quality': 'observed'}
        decision = {'schema': 'precision-benchmark', 'g': 0}
        with store.connect() as db:
            for identity in ('owner', 'unrelated'):
                body = dict(id=identity, trials=[dict(task_id=t, role='baseline', meta_evaluation=diag)
                                                 for t in (ordinary, trial)], decision=decision)
                db.execute('INSERT INTO evolution_runs VALUES(?,?,?)', (identity, json.dumps(body), 'now'))
        for identity, expected in [(ordinary, []), (trial, [dict(run_id='owner', role='baseline',
                                                                 evaluation=diag, decision=decision)])]:
            status, raw = self.request('GET', '/api/analysis?task_id='+identity, [('Host', f'localhost:{self.port}')])
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw)['formal_evaluations'], expected)

    def test_report_link_tracks_available_original_in_list_and_detail(self):
        import json
        from urllib.request import urlopen
        store = self.runtime.store
        tid = create_workflow(store, "precision", "sample", store.version({"agent_id":"precision"}))
        workspace = store.root / "runs" / tid / "workspace" / "sample"
        reports = workspace / "03_report"
        reports.mkdir(parents=True)
        with store.connect() as db:
            db.execute("UPDATE task_workflows SET active=0,body=json_set(body,'$.workspace',?) WHERE task_id=?",
                       (str(workspace), tid))
        base = f"http://127.0.0.1:{self.port}"
        def links():
            with urlopen(base + "/api/state") as response:
                listing = json.load(response)["tasks"][0]
            with urlopen(base + "/api/tasks/" + tid) as response:
                detail = json.load(response)
            self.assertEqual(listing["report_url"], detail["workflow"].get("report_url"))
            return listing["report_url"]
        (reports / "analysis.json").write_text('{"verdict":{"status":"fault"}}')
        self.assertIsNone(links())
        for suffix, mime in (("md","text/plain"),("html","text/html")):
            file = reports / ("precision_fault_report." + suffix)
            raw = ("原始报告 " + suffix).encode()
            file.write_bytes(raw)
            link = links()
            self.assertTrue(link.endswith(file.name))
            with urlopen(base + link) as response:
                self.assertEqual(response.headers.get_content_type(), mime)
                self.assertEqual(response.read(), raw)
        file.unlink()
        self.assertTrue(links().endswith(".md"))
        (reports / "precision_fault_report.md").unlink()
        self.assertIsNone(links())

    def test_precision_task_uses_workflow_stop_and_rejects_manual_execution(self):
        import json
        host = f'localhost:{self.port}'
        _, page = self.request(headers=[('Host', host)])
        token = re.search(rb"'X-RASBot-Token':'([^']+)'", page).group(1).decode()
        task = create_workflow(self.runtime.store, 'precision', 'sample', self.runtime.store.version({}))
        with self.assertRaisesRegex(ValueError, '端到端工作流'):
            self.runtime.advance(task)
        orphan = self.runtime.store.create('precision', 'sample', self.runtime.store.version({'agent_id':'precision'}))
        with self.assertRaisesRegex(ValueError, '端到端工作流'):
            self.runtime.advance(orphan)
        self.assertEqual(self.runtime.store.get(orphan)['state'], 'queued')
        for route in ('plan', 'engine/start', 'engine/sync', 'engine/cancel'):
            status, response = self.request('POST', '/api/' + route,
                [('Host', host), ('X-RASBot-Token', token)], json.dumps({'id':task}).encode())
            self.assertEqual(status, 404)
        self.assertEqual(self.runtime.store.get(task)['state'], 'queued')
        status, response = self.request('POST', '/api/tasks/stop',
            [('Host', host), ('X-RASBot-Token', token)], json.dumps({'id':task}).encode())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(response)['state'], 'cancelled')
        self.assertEqual(self.runtime.store.get(task)['state'], 'cancelled')

    def test_public_task_states_match_in_list_detail_and_timeline(self):
        headers = [('Host', f'localhost:{self.port}')]
        pairs = {
            'queued': 'pending', 'preparing': 'pending',
            'engine_running': 'running',
            'validating': 'running',
            'stopping': 'cancelling', 'cancelled': 'cancelled', 'task_succeeded': 'succeeded',
            'execution_failed': 'failed', 'preparation_failed': 'failed', 'validation_failed': 'failed',
        }
        expected = {}
        for internal, public in pairs.items():
            tid = self.runtime.create('demo', internal)
            self.runtime.store.transition(tid, 'queued', internal, {})
            expected[tid] = public
            with self.subTest(state=internal):
                status, body = self.request('GET', '/api/tasks/' + tid, headers)
                self.assertEqual(status, 200)
                task = json.loads(body)
                self.assertEqual(task['state'], public)
                self.assertEqual(task['events'][-1]['kind'], 'state.' + public)
        status, body = self.request('GET', '/api/state', headers)
        self.assertEqual(status, 200)
        self.assertEqual({t['id']: t['state'] for t in json.loads(body)['tasks']}, expected)

    def test_advance_returns_public_event_kinds_as_well_as_public_state(self):
        headers = [('Host', f'localhost:{self.port}')]
        _, page = self.request(headers=headers)
        token = re.search(rb"'X-RASBot-Token':'([^']+)'", page).group(1).decode()
        tid = self.runtime.create('demo', 'test')
        status, body = self.request('POST', '/api/advance', headers + [('X-RASBot-Token', token)],
                                    json.dumps({'id': tid}).encode())
        self.assertEqual(status, 200)
        task = json.loads(body)
        self.assertEqual(task['state'], 'succeeded')
        self.assertEqual([e['kind'] for e in task['events']], ['task.created', 'state.pending', 'state.succeeded'])

    def test_local_browser_and_token_post(self):
        for name in ('127.0.0.1', 'localhost', 'LOCALHOST'):
            host = f'{name}:{self.port}'
            with self.subTest(host=host):
                status, page = self.request(headers=[('Host', host)])
                self.assertEqual(status, 200)
                token = re.search(rb"'X-RASBot-Token':'([^']+)'", page).group(1).decode()
                status, _ = self.request('POST', '/not-found', [('Host', host),
                    ('Origin', f'http://{host}'), ('X-RASBot-Token', token)], b'{}')
                self.assertEqual(status, 404)
                status, _ = self.request('POST', '/not-found', [('Host', host)])
                self.assertEqual(status, 403)
                status, _ = self.request('GET', '/api/state', [('Host', host)])
                self.assertEqual(status, 200)

    def test_rejects_untrusted_hosts_on_all_routes(self):
        invalid = [[], [('Host', 'evil.example:' + str(self.port))],
                   [('Host', '127.0.0.1')], [('Host', 'localhost:1')],
                   [('Host', f'localhost:{self.port}@evil.example')],
                   [('Host', f'localhost:{self.port}'), ('Host', f'localhost:{self.port}')],
                   [('Host', f'localhost:{self.port}, evil.example')]]
        for headers in invalid:
            for method, path in [('GET', '/'), ('GET', '/api/state'), ('POST', '/api/tasks'), ('OPTIONS', '/')]:
                with self.subTest(headers=headers, method=method, path=path):
                    # Host validation must reject on headers before reading a body.
                    status, data = self.request(method, path, headers)
                    self.assertEqual(status, 403)
                    self.assertNotIn(b'X-RASBot-Token', data)

    def test_rejects_cross_origin_and_malformed_origins(self):
        host = f'127.0.0.1:{self.port}'
        origins = ['null', 'http://evil.example', f'http://localhost:{self.port}',
                   'https://' + host, 'http://' + host + '/path',
                   'http://' + host + '.evil.example', 'http://' + host + ' http://evil.example', '']
        for origin in origins:
            for method, path in [('GET', '/'), ('GET', '/api/state'), ('POST', '/api/tasks')]:
                with self.subTest(origin=origin, method=method):
                    status, _ = self.request(method, path, [('Host', host), ('Origin', origin)])
                    self.assertEqual(status, 403)
        status, _ = self.request(headers=[('Host', host), ('Origin', 'http://' + host),
                                          ('Origin', 'http://' + host)])
        self.assertEqual(status, 403)
        _, page = self.request(headers=[('Host', host)])
        token = re.search(rb"'X-RASBot-Token':'([^']+)'", page).group(1).decode()
        status, _ = self.request('POST', '/not-found', [('Host', host),
            ('Origin', 'http://evil.example'), ('X-RASBot-Token', token)])
        self.assertEqual(status, 403)
