import argparse
import errno
import json
import os
import secrets
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote
from .core import Store
from .runtime import Runtime
from .task_management.states import public_run, public_task_record


def web_assets():
    """Map only packaged UI resources to URLs. Never open a client-supplied path."""
    root = Path(__file__).resolve().with_name('web')
    assets = {}
    for directory in ('', 'pages', 'common', 'precision', 'styles'):
        suffix, mime = ('.css', 'text/css') if directory == 'styles' else ('.js', 'text/javascript')
        for file in (root / directory).glob('*' + suffix):
            if file.is_file() and file.resolve() == file and not file.name.startswith('.'):
                assets['/web/' + file.relative_to(root).as_posix()] = (mime, file.read_bytes())
    return assets


class WorkbenchServer(ThreadingHTTPServer):
    # A cold page load requests styles and ES modules concurrently.
    request_queue_size = 32


class InstanceAlreadyRunning(RuntimeError):
    pass


@contextmanager
def instance_lock(root):
    # Keep the same file across restarts. Closing the handle releases the OS lock,
    # including when the process dies. Unlinking it could give two owners different locks.
    with (root / 'service.lock').open('a+b') as handle:
        try:
            if os.name == 'nt':
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            raise InstanceAlreadyRunning(f'该数据目录已有 RASBot 实例运行：{root}') from exc
        yield


def serve(runtime, port):
    with instance_lock(runtime.store.root):
        serve_locked(runtime, port)


def serve_locked(runtime, port):
    with WorkbenchServer(('127.0.0.1', port), BaseHTTPRequestHandler) as server:
        _serve(runtime, server)


def _serve(runtime, server):
    if (runtime.repo / ".git").exists():
        for adapter in runtime.registry.adapters.values():
            if hasattr(adapter, 'initial_version'):
                runtime.baseline_for(adapter.id)
    token = secrets.token_urlsafe(32)
    assets = web_assets()
    index = Path(__file__).with_name('web') / 'index.html'
    assets['/'] = ('text/html', index.read_bytes().replace(b'__TOKEN__', token.encode()))
    from .task_management.sessions import Service
    from .settings import Settings
    engine = Service(runtime)
    environments = {a.id: a.environment_service(runtime, engine) for a in runtime.registry.adapters.values()
                    if hasattr(a, 'environment_service')}
    settings = Settings(runtime.store, environment_blockers=[
        env.engine_switch_blocker for env in environments.values() if hasattr(env, 'engine_switch_blocker')
    ])
    from .evolution.runner import Evolution, EvolutionNotFound
    workflows = {a.id: a.workflow_driver(runtime, engine) for a in runtime.registry.adapters.values()
                 if hasattr(a, 'workflow_driver')}
    evolution = Evolution(runtime, engine)
    from .evolution.selection import Selection
    try:
        settings.start(engine)
    except Exception:
        # Stay bound to the intended endpoint even if its process failed to start.
        try:
            engine.client = settings.guard(settings.client())
        except Exception:
            class Unavailable:
                url = ''
                def __getattr__(self, name):
                    raise RuntimeError('无法加载执行引擎，请在平台设置中重新配置。')
            engine.client = Unavailable()

    hardware_env = environments.get('precision')  # Precision settings page.
    stopping = threading.Event()
    def clean_sessions():
        while not stopping.wait(5):
            settings.retry_session_releases()
    cleanup_worker = threading.Thread(target=clean_sessions, daemon=True)

    def evolve():
        while not stopping.wait(5):
            with settings.lock:
                for environment in environments.values():
                    try:
                        environment.tick()
                    except (RuntimeError, OSError, ValueError):
                        pass
                for driver in workflows.values():
                    driver.tick_all()
            for item in evolution.list():
                try:
                    with settings.lock:
                        evolution.tick(item['id'])
                except Exception as error:
                    from .evolution.runner import LOCK
                    with LOCK:
                        try:
                            current = evolution.get(item['id'])
                        except EvolutionNotFound:
                            continue
                        current['last_error'] = str(error)
                        evolution.save(current)
    evolution_worker = threading.Thread(target=evolve, daemon=True)

    class Handler(BaseHTTPRequestHandler):
        def parse_request(self):
            if not super().parse_request():
                return False
            # Never trust DNS resolution or forwarded headers: only the actual
            # loopback authority and listening port can address this service.
            port = self.server.server_port
            authorities = {f'127.0.0.1:{port}', f'localhost:{port}'}
            if port == 80:
                authorities.update(('127.0.0.1', 'localhost'))
            hosts = self.headers.get_all('Host', [])
            origins = self.headers.get_all('Origin', [])
            host = hosts[0].lower() if len(hosts) == 1 else ''
            allowed_origins = {f'http://{host}'}
            if port == 80 and host in authorities:
                name = host.removesuffix(':80')
                allowed_origins.update((f'http://{name}', f'http://{name}:80'))
            if (host not in authorities or len(origins) > 1 or
                    (origins and origins[0].lower() not in allowed_origins)):
                self.close_connection = True
                self.reply({'error': 'Invalid Host or Origin'}, 403)
                return False
            return True

        def reply(self, data, status=200):
            raw = json.dumps(data, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            path = urlparse(self.path).path
            if path.startswith('/api/settings/hardware') and hardware_env is None:
                return self.reply({'error': 'Precision environment unavailable'}, 404)
            if path in assets:
                mime, raw = assets[path]
                self.send_response(200)
                self.send_header('Content-Type', mime + '; charset=utf-8')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif path.startswith('/reports/'):
                parts = unquote(path).split('/', 3)
                if len(parts) != 4:
                    return self.reply({'error': 'Report not found'}, 404)
                identity, name = parts[2:]
                try:
                    driver = workflows.get(runtime.store.get(identity)['domain'])
                except (KeyError, ValueError):
                    driver = None
                location = driver.report_location(identity) if driver else None
                if not location:
                    return self.reply({'error': 'Report not available'}, 404)
                root, report_name = location
                if root.resolve() != root or not root.is_relative_to(runtime.store.root / 'runs' / identity):
                    return self.reply({'error': 'Report not available'}, 404)
                file = (root / name).resolve()
                types = {'.png':'image/png', '.svg':'image/svg+xml', '.jpg':'image/jpeg', '.jpeg':'image/jpeg',
                         '.webp':'image/webp', '.gif':'image/gif', '.css':'text/css'}
                if name == report_name:
                    mime = 'text/plain; charset=utf-8' if file.suffix == '.md' else 'text/html; charset=utf-8'
                else:
                    mime = types.get(file.suffix.lower())
                if not mime or not file.is_relative_to(root) or not file.is_file():
                    return self.reply({'error': 'Report file not found'}, 404)
                raw = file.read_bytes()
                self.send_response(200)
                self.send_header('Content-Type', mime)
                self.send_header('Content-Length', str(len(raw)))
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Content-Security-Policy', "sandbox; default-src 'none'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; base-uri 'none'; form-action 'none'")
                self.end_headers()
                self.wfile.write(raw)
            elif path == '/api/state':
                snapshot = runtime.store.snapshot()
                summaries = {}
                for driver in workflows.values():
                    if hasattr(driver, 'presentation_summary'):
                        summaries.update(driver.presentation_summary())
                snapshot['tasks'] = [{**runtime.describe(t), **summaries.get(t['id'], {})}
                                     for t in snapshot['tasks']]
                snapshot['versions'] = [v for v in snapshot['versions'] if v['agent_id'] in runtime.registry.adapters]
                self.reply({**snapshot, 'agents': runtime.registry.public()})
            elif path.startswith('/api/agents/') and path.endswith('/tasks'):
                try:
                    agent = runtime.registry.get(path.split('/')[3])
                    self.reply({'agent': agent.id, 'task_label': agent.task_label,
                                'tasks': [{'id': k, 'title': agent.title(k)} for k in agent.catalog()
                                          if not agent.execution or agent.eligible(k)]})
                except ValueError as e:
                    self.reply({'error': str(e)}, 400)
            elif path == '/api/settings/hardware':
                self.reply(hardware_env.public())
            elif path == '/api/settings':
                query = parse_qs(urlparse(self.path).query)
                self.reply(settings.public(include_models=query.get('models') == ['1']))
            elif path == '/api/evolution':
                try:
                    query = parse_qs(urlparse(self.path).query)
                    result = evolution.page(int(query.get('page', ['1'])[0]), int(query.get('page_size', ['5'])[0]),
                                            run_id=query.get('run_id', [None])[0])
                except ValueError as e:
                    return self.reply({'error': str(e)}, 400)
                from .precision.decision import paired_evidence_issue
                runs = result['runs']
                for run in runs:
                    adapter = runtime.registry.get(run['agent_id'])
                    issue = paired_evidence_issue(run)
                    if issue:
                        run['paired_evidence_issue'] = issue
                    run.update(agent_id=adapter.id, agent_name=adapter.name, task_titles={k: adapter.title(k) for k in run['slugs']})
                baselines = {a.id: runtime.adopted(a.id) for a in runtime.registry.adapters.values()
                             if a.available and a.evolution}
                self.reply(dict(result, runs=[public_run(run) for run in runs], baseline_versions=baselines,
                                baseline_choices=runtime.store.versions.baseline_choices({k: runtime.registry.get(k) for k in baselines})))
            elif path == '/api/evolution/recommendation':
                try:
                    agent_id = parse_qs(urlparse(self.path).query).get('agent_id', ['precision'])[0]
                    selection = Selection(runtime, agent_id).recommend()
                    self.reply(dict(selection, source_choices=[public_task_record(t) for t in selection['source_choices']]))
                except ValueError as e:
                    self.reply({'error': str(e)}, 400)
            elif path == '/api/analysis':
                from .task_management.analysis import analyze_task
                try:
                    identity = parse_qs(urlparse(self.path).query).get('task_id', [''])[0]
                    task = runtime.store.get(identity)
                    report = analyze_task(task, registry=runtime.registry,
                                          run_root=runtime.store.root / 'runs' / task['id'])
                    self.reply(report)
                except ValueError as e:
                    self.reply({'error': str(e)}, 400)
            elif path == '/api/versions/scorecard':
                from .version_management.evaluation import scorecard
                try:
                    run_id = parse_qs(urlparse(self.path).query).get('run_id', [''])[0]
                    with runtime.store.connect() as db:
                        self.reply(scorecard(runtime.store.versions, db, run_id))
                except (OSError, ValueError, OverflowError) as error:
                    self.reply({'error': str(error)}, 400)
            elif path == '/api/versions':
                from .version_management.audit import version_history
                adopted = {a.id: runtime.adopted(a.id) for a in runtime.registry.adapters.values()}
                versions = version_history(runtime.store, adopted)
                versions = [v for v in versions if v['agent_id'] in runtime.registry.adapters]
                for version in versions:
                    version['agent_name'] = runtime.registry.get(version['agent_id']).name
                self.reply({'versions': versions})
            elif path == '/api/engine':
                try:
                    info = engine.client.info()
                    self.reply({'connected': True, 'engine_id': settings.selected, 'engine_label': settings.label, 'version': info.get('version')})
                except Exception as e:
                    self.reply({'connected': False, 'engine_id':settings.selected, 'engine_label':settings.label, 'error': str(e)})
            elif path.startswith('/api/tasks/'):
                try:
                    task=runtime.describe(runtime.store.get(path.rsplit('/', 1)[-1]))
                    self.reply({**task,'workflow': workflows[task['domain']].detail(task['id']) if task['domain'] in workflows else None})
                except ValueError as e:
                    self.reply({'error': str(e)}, 404)
            else:
                self.reply({'error': 'Not found'}, 404)

        def do_POST(self):
            with settings.lock:
                self.handle_post()

        def handle_post(self):
            if self.headers.get('X-RASBot-Token') != token:
                return self.reply({'error': 'Invalid request token'}, 403)
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 65536:
                    raise ValueError('Invalid request size')
                data = json.loads(self.rfile.read(length))
                path = urlparse(self.path).path
                if path.startswith('/api/settings/hardware') and hardware_env is None:
                    return self.reply({'error': 'Precision environment unavailable'}, 404)
                agent = data.get('agent_id', 'precision')
                if path == '/api/tasks':
                    if data.keys() - {'agent_id', 'task_key', 'request_id', 'version'}:
                        raise ValueError('Unsupported task settings')
                    if not isinstance(data.get('task_key'), str) or not data['task_key'].strip():
                        raise ValueError('task_key is required')
                if path == '/api/evolution/start':
                    allowed = {'agent_id', 'model', 'source_ids', 'slugs', 'evolution_goal', 'baseline_version'}
                    if data.keys() - allowed:
                        raise ValueError('Unsupported evolution settings')
                    if 'baseline_version' in data and not isinstance(data['baseline_version'], str):
                        raise ValueError('baseline_version 必须是版本 ID 字符串')
                if path in ('/api/evolution/start','/api/settings/hardware/configure','/api/settings/hardware/smoke') or (
                        path == '/api/tasks' and agent in workflows):
                    if settings.selected not in settings.catalogs:
                        raise ValueError('无可用执行引擎')
                if path == '/api/settings/hardware/save':
                    result = hardware_env.save(data['nodes'])
                elif path == '/api/settings/hardware/connect':
                    result = hardware_env.connect(data['nodes'])
                elif path == '/api/settings/hardware/disconnect':
                    result = hardware_env.disconnect(user_requested=True)
                elif path == '/api/settings/hardware/cancel':
                    result = hardware_env.cancel_configuration()
                elif path == '/api/settings/hardware/smoke':
                    result = hardware_env.start_smoke()
                elif path == '/api/settings/hardware/configure':
                    result = hardware_env.configure()
                elif path == '/api/settings/probe':
                    result = settings.public(refresh=True, include_models=True)
                elif path == '/api/settings/engine':
                    result = settings.select(engine, data.get('engine_id'))
                elif path == '/api/evolution/start':
                    agent_id = data.get('agent_id', 'precision')
                    sources, slugs = Selection(runtime, agent_id).start_inputs(data)
                    result = evolution.create(sources, slugs, data.get('model'), agent_id,
                                              evolution_goal=data.get('evolution_goal', ''),
                                              baseline_version=data.get('baseline_version'))
                elif path == '/api/evolution/tick':
                    result = evolution.tick(data['id'])
                elif path == '/api/evolution/delete':
                    result = evolution.delete_record(data['id'])
                elif path == '/api/evolution/cancel':
                    result = evolution.cancel(data['id'])
                elif path == '/api/versions/adopt':
                    from .version_management.adoption import adopt
                    result = adopt(runtime, data['agent_id'], data['version'], data['current'], data['run_id'])
                elif path == '/api/versions/rollback':
                    from .version_management.adoption import rollback
                    result = rollback(runtime.store, data['agent_id'], data['version'], data['adoption_id'])
                elif path == '/api/settings/model':
                    from .engines.models import save_model
                    if data.get('engine_id', settings.selected) != settings.selected:
                        raise ValueError('执行引擎已切换，请刷新设置')
                    save_model(runtime.store, engine.client, data['model'], data.get('reasoning_effort'))
                    result = settings.public(include_models=True)
                elif path == '/api/tasks':
                    result = {'id': runtime.create(agent, data['task_key'], data.get('version'), request_id=data.get('request_id'))}
                elif path == '/api/tasks/stop':
                    driver = workflows.get(runtime.store.get(data['id'])['domain'])
                    if driver:
                        result = driver.stop(data['id'])
                    else:
                        raise ValueError('Agent does not provide a stoppable workflow')
                elif path == '/api/tasks/delete':
                    result = runtime.store.delete_task(data['id'], engine.client, resolve_client=settings.client_for_session)
                elif path == '/api/advance':
                    result = runtime.advance(data['id'])
                elif path == '/api/panel/view':
                    result = engine.panel_view(data['id'])
                elif path == '/api/panel/send':
                    result = engine.panel_send(data['id'], data['text'])
                else:
                    return self.reply({'error': 'Not found'}, 404)
                if path in ('/api/tasks/stop', '/api/advance', '/api/panel/view'):
                    result = public_task_record(result)
                elif path in ('/api/evolution/start', '/api/evolution/tick', '/api/evolution/cancel'):
                    result = public_run(result)
                self.reply(result)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return  # The client disconnected while receiving its response.
            except (ValueError, KeyError, TypeError, RuntimeError) as e:
                self.reply({'error': str(e)}, 400)
            except Exception:
                self.reply({'error': 'Internal failure; check local state and logs'}, 500)

    server.RequestHandlerClass = Handler
    cleanup_worker.start()
    evolution_worker.start()
    print(f'RASBot: http://127.0.0.1:{server.server_port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stopping.set()
        cleanup_worker.join()
        evolution_worker.join()
        settings.stop()
        for environment in environments.values():
            environment.disconnect()


def main():
    parser = argparse.ArgumentParser(description='RASBot local reliability workbench')
    parser.add_argument('command', choices=['serve'], nargs='?', default='serve')
    parser.add_argument('--data', default='.rasbot')
    parser.add_argument('--repo', default=None)
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    try:
        root = Path(args.data).resolve()
        root.mkdir(parents=True, exist_ok=True)
        # Acquire ownership before initializing the store.
        with instance_lock(root):
            serve_locked(Runtime(Store(root), args.repo), args.port)
    except InstanceAlreadyRunning as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
