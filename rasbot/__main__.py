import argparse
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote
from .engines.contract import owns_session
from .core import Store
from .runtime import Runtime
from .task_states import public_run, public_task_record, public_trial


def serve(runtime, port):
    if (runtime.repo / ".git").exists():
        for adapter in runtime.registry.adapters.values():
            if hasattr(adapter, 'initial_version'):
                runtime.baseline_for(adapter.id)
    token = secrets.token_urlsafe(32)
    from .engine_service import Service
    from .settings import Settings
    settings = Settings(runtime.store)
    engine = Service(runtime)
    from .evolution import Evolution
    workflows = {a.id: a.workflow_driver(runtime, engine) for a in runtime.registry.adapters.values()
                 if hasattr(a, 'workflow_driver')}
    evolution = Evolution(runtime, engine)
    from .experience import Experience
    experience = Experience(runtime.store)
    from .evolution_selection import Selection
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

    environments = {a.id: a.environment_service(runtime, engine) for a in runtime.registry.adapters.values()
                    if hasattr(a, 'environment_service')}
    hardware_env = environments.get('precision')  # Precision settings page.
    stopping = threading.Event()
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
                    from .evolution import LOCK
                    with LOCK:
                        current = evolution.get(item['id'])
                        current['last_error'] = str(error)
                        evolution.save(current)
    threading.Thread(target=evolve, daemon=True).start()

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
            if path == '/':
                raw = Path(__file__).with_name('web.html').read_text(encoding='utf-8').replace('__TOKEN__', token).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Cache-Control', 'no-store')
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
                self.reply({**snapshot, 'agents': runtime.registry.public()})
            elif path.startswith('/api/agents/') and path.endswith('/tasks'):
                try:
                    agent = runtime.registry.get(path.split('/')[3])
                    self.reply({'agent': agent.id, 'task_label': agent.task_label,
                                'tasks': [{'id': k, 'title': agent.title(k)} for k in agent.catalog()
                                          if not agent.execution or agent.eligible(k)]})
                except ValueError as e:
                    self.reply({'error': str(e)}, 400)
            elif path == '/api/experiences':
                agent_id = parse_qs(urlparse(self.path).query).get('agent_id', ['precision'])[0]
                self.reply({'experiences': experience.list(agent_id)})
            elif path == '/api/settings/hardware/context':
                try:
                    ctx = hardware_env.session_context()
                    self.reply([dict(role=m["type"], text="\n".join(p.get("text", "") for p in m.get("content", [])
                                    if p.get("type") == "text")) for m in ctx if m.get("type") in ("user", "assistant")])
                except (ValueError, RuntimeError, OSError) as exc:
                    self.reply({"error": str(exc)}, 400)
            elif path == '/api/settings/hardware':
                self.reply(hardware_env.public())
            elif path == '/api/settings':
                query = parse_qs(urlparse(self.path).query)
                self.reply(settings.public(include_models=query.get('models') == ['1']))
            elif path == '/api/evolution':
                try:
                    query = parse_qs(urlparse(self.path).query)
                    result = evolution.page(int(query.get('page', ['1'])[0]), int(query.get('page_size', ['5'])[0]))
                except ValueError as e:
                    return self.reply({'error': str(e)}, 400)
                from .meta_promotion import paired_evidence_issue
                runs = result['runs']
                for run in runs:
                    adapter = runtime.registry.get(run['agent_id'])
                    issue = paired_evidence_issue(run)
                    if issue:
                        run['paired_evidence_issue'] = issue
                    run.update(agent_id=adapter.id, agent_name=adapter.name, task_titles={k: adapter.title(k) for k in run['slugs']})
                self.reply(dict(result, runs=[public_run(run) for run in runs]))
            elif path == '/api/evolution/recommendation':
                try:
                    agent_id = parse_qs(urlparse(self.path).query).get('agent_id', ['precision'])[0]
                    query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                    previous_sources = query.get('source_id', []) if query.get('rotate') == ['1'] else None
                    previous_slugs = query.get('slug', []) if previous_sources is not None else None
                    selection = Selection(runtime, agent_id).recommend(previous_sources, previous_slugs)
                    self.reply(dict(selection, source_choices=[public_task_record(t) for t in selection['source_choices']]))
                except ValueError as e:
                    self.reply({'error': str(e)}, 400)
            elif path == '/api/analysis':
                from .analysis import analyze_task
                try:
                    identity = parse_qs(urlparse(self.path).query).get('task_id', [''])[0]
                    report=analyze_task(runtime.store.get(identity), runtime.repo, runtime.store.root / 'tool-deps')
                    report['formal_evaluations']=[{'run_id':r['id'],'role':t['role'],'evaluation':t['meta_evaluation'],'decision':r.get('decision')} for r in evolution.list() for t in r['trials'] if t['task_id']==identity and t.get('meta_evaluation')]
                    self.reply(report)
                except ValueError as e:
                    self.reply({'error': str(e)}, 400)
            elif path == '/api/versions':
                from .version_audit import audit_versions
                adopted = {a.id: runtime.adopted(a.id) for a in runtime.registry.adapters.values()}
                versions = audit_versions(runtime.store, adopted, evolution.list())
                versions = [v for v in versions if v['agent_id'] in runtime.registry.adapters]
                for version in versions:
                    adapter = runtime.registry.get(version['agent_id'])
                    version['agent_name'] = adapter.name
                    for evaluation in version['evaluations']:
                        evaluation['trials'] = [public_trial(t) for t in evaluation['trials']]
                        for trial in evaluation['trials']:
                            trial['title'] = adapter.title(trial['slug'])
                self.reply({'versions': versions})
            elif path == '/api/settings/models':
                from .preferences import models
                try:
                    self.reply({'models': models(engine.client)})
                except Exception as e:
                    self.reply({'error': str(e)}, 400)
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
                    allowed = {'agent_id', 'model', 'source_ids', 'slugs', 'development'}
                    if data.keys() - allowed:
                        raise ValueError('Unsupported evolution settings')
                if path in ('/api/advance', '/api/plan', '/api/engine/start', '/api/engine/repair',
                            '/api/engine/sync', '/api/panel/open', '/api/panel/send'):
                    task = runtime.store.get(data['id'])
                    if task['domain'] in workflows:
                        if path not in ('/api/panel/open', '/api/panel/send'):
                            raise ValueError('任务由 Agent 端到端工作流自动执行和同步')
                        if not workflows[task['domain']].panel_ready(task):
                            raise ValueError('任务尚无可用的执行会话')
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
                    proposed = Selection(runtime, agent_id).recommend()
                    sources = data.get('source_ids', proposed['source_ids'])
                    slugs = data.get('slugs', proposed['slugs'])
                    if any(s not in proposed['pool'] for s in slugs):
                        raise ValueError('Evaluation task is outside the fixed pool')
                    result = evolution.create(sources, slugs, data.get('model'), agent_id,
                                                  development=data.get('development', getattr(runtime.registry.get(agent_id), 'file_evolution', False)))
                    result['selection'] = {'policy': proposed['policy'],
                                           'pool': proposed['pool'], 'reason': proposed['reason'],
                                           'adjusted': sources != proposed['source_ids'] or slugs != proposed['slugs']}
                    evolution.save(result)
                elif path in ('/api/evolution/permissions','/api/evolution/permission'):
                    run = evolution.get(data['id'])
                    sid = run.get('development', {}).get('session_id')
                    if (run['state'] != 'developing' or not sid or run.get('session_id') != sid
                            or not owns_session(engine.client, run)):
                        raise ValueError('候选开发会话未在当前引擎运行')
                    pending = engine.client.permissions_for(sid)
                    if path.endswith('/permissions'):
                        result = pending
                    else:
                        key, reply = data['request_id'], data['reply']
                        if reply not in ('once','reject') or not any(p['id']==key for p in pending):
                            raise ValueError('无效的会话权限请求')
                        engine.client.reply_permission(sid,key,reply)
                        result = {'accepted':True}
                elif path == '/api/evolution/tick':
                    result = evolution.tick(data['id'])
                elif path == '/api/evolution/cancel':
                    result = evolution.cancel(data['id'])
                elif path == '/api/evolution/rollback':
                    result = evolution.rollback(data['id'])
                elif path == '/api/settings/model':
                    from .preferences import save_model
                    result = save_model(runtime.store, engine.client, data['model'])
                elif path == '/api/tasks':
                    result = {'id': runtime.create(agent, data['task_key'], data.get('version'), request_id=data.get('request_id'))}
                elif path in ('/api/tasks/stop', '/api/engine/cancel'):
                    driver = workflows.get(runtime.store.get(data['id'])['domain'])
                    if driver:
                        result = driver.stop(data['id'])
                    elif path == '/api/engine/cancel':
                        result = engine.cancel(data['id'])
                    else:
                        raise ValueError('Agent does not provide a stoppable workflow')
                elif path == '/api/tasks/delete':
                    with settings.lock:
                        result = runtime.store.delete_task(data['id'], engine.client, resolve_client=settings.client_for_session)
                elif path == '/api/advance':
                    result = runtime.advance(data['id'])
                elif path == '/api/plan':
                    result = engine.start(data['id'], planning=True)
                elif path == '/api/engine/start':
                    result = engine.start(data['id'])
                elif path == '/api/panel/open':
                    result = engine.panel_open(data['id'])
                elif path == '/api/panel/view':
                    result = engine.panel_view(data['id'])
                elif path == '/api/panel/send':
                    result = engine.panel_send(data['id'], data['text'])
                elif path == '/api/panel/permission':
                    result = engine.panel_permission(data['id'], data['request_id'], data['reply'])
                elif path == '/api/engine/sync':
                    result = engine.sync(data['id'])
                elif path == '/api/engine/repair':
                    result = engine.repair_generation(data['id'])
                else:
                    return self.reply({'error': 'Not found'}, 404)
                if path in ('/api/tasks/stop', '/api/engine/cancel', '/api/advance', '/api/plan',
                            '/api/engine/start', '/api/engine/sync', '/api/engine/repair',
                            '/api/panel/open', '/api/panel/view') and isinstance(result, dict) and 'state' in result:
                    result = public_task_record(result)
                elif path in ('/api/evolution/start', '/api/evolution/tick', '/api/evolution/cancel', '/api/evolution/rollback'):
                    result = public_run(result)
                self.reply(result)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return  # The client disconnected while receiving its response.
            except (ValueError, KeyError, TypeError, RuntimeError) as e:
                self.reply({'error': str(e)}, 400)
            except Exception:
                self.reply({'error': 'Internal failure; check local state and logs'}, 500)

    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    print(f'RASBot: http://127.0.0.1:{server.server_port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stopping.set()
        settings.stop()
        for environment in environments.values():
            environment.disconnect()
        server.server_close()


def main():
    parser = argparse.ArgumentParser(description='RASBot local reliability workbench')
    parser.add_argument('command', choices=['serve', 'demo'], nargs='?', default='serve')
    parser.add_argument('--data', default='.rasbot')
    parser.add_argument('--repo', default=None)
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    runtime = Runtime(Store(args.data), args.repo)
    if args.command == 'demo':
        identity = runtime.create('demo', 'lifecycle')
        print(json.dumps(runtime.advance(identity), ensure_ascii=False, indent=2))
    else:
        serve(runtime, args.port)


if __name__ == '__main__':
    main()
