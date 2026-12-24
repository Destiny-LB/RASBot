from .evidence_index import build as build_evidence_index
"""Durable, bounded evolution of execution instructions and sources."""
from rasbot.engines.contract import owns_session
from rasbot.engines.catalog import ENGINES
import hashlib
import json
from contextlib import nullcontext
import threading
import uuid
from .timing import elapsed
from .states import TERMINAL, active_runs
from rasbot.version_management.evaluation import ensure_archive, finalize_evaluation, outcome_locked
from pathlib import Path
from rasbot.core import now
from rasbot.source_package import safe_path
from rasbot.engines.models import evolution_model

LOCK = threading.RLock()
# Dependencies used after task selection, from evolution task creation through decision.
EVOLUTION_TASK_MODULES = (
    'agents.py', 'runtime.py', 'source_package.py', 'task_management/sessions.py',
    'core.py',
    'task_management/__init__.py', 'task_management/lifecycle.py', 'task_management/service.py', 'task_management/states.py',
    'evolution/__init__.py', 'evolution/roles.py', 'evolution/requests.py', 'evolution/engine_development.py', 'evolution/development_workspace.py', 'version_management/__init__.py',
    'version_management/registry.py', 'version_management/evaluation.py',
    'evolution/runner.py', 'evolution/evaluation.py', 'evolution/states.py', 'evolution/timing.py', 'evolution/trials.py',
)


def freeze_evaluator_modules(frozen, protocol, engine_id):
    package = Path(__file__).resolve().parents[1]
    engine_modules = ('contract.py', 'catalog.py', 'models.py', 'executable_file.py') + ENGINES[engine_id].modules
    names = (*EVOLUTION_TASK_MODULES, *getattr(protocol, 'evaluator_modules', ()),
             *(f'engines/{name}' for name in engine_modules))
    sources = {}
    for name in names:
        if not safe_path(name) or not name.endswith('.py'):
            raise ValueError(f'Invalid evaluator module path: {name}')
        source = package / name
        if not source.resolve().is_relative_to(package) or not source.is_file():
            raise ValueError(f'Invalid evaluator module source: {name}')
        sources[name] = source

    frozen.mkdir(parents=True)
    hashes = {}
    for name, source in sources.items():
        target = frozen / name
        if not target.resolve().is_relative_to(frozen):
            raise ValueError(f'Invalid evaluator snapshot path: {name}')
        content = source.read_bytes()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        hashes[str(source)] = hashlib.sha256(content).hexdigest()
    return hashes


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def trajectory(task):
    """Keep task evidence and token usage. Tool details stay in the session."""
    result = task['result']
    usage = []
    from rasbot.task_management.analysis import context_artifact
    path = context_artifact(task)
    if path and Path(path).is_file():
        messages = json.loads(Path(path).read_text(encoding='utf-8'))
        usage = [m['tokens'] for m in messages if m.get('type') == 'assistant' and m.get('tokens')]
    return {'task_id': task['id'], 'slug': task['slug'], 'state': task['state'],
            'version': task.get('version'),
            'artifacts': {k: result[k] for k in ('workspace','report_path','verified_input') if k in result},
            'recorded_results': {k: result[k] for k in ('analysis','report','comparisons','jobs') if k in result},
            'token_usage': usage,
            'failure_reason': str(result.get('error') or '')[:1200],
            'validation': {k: v for k, v in result.get('validation', {}).items()
                           if k in ('passed', 'reason', 'expected_count', 'actual_count', 'warnings', 'asset_changes', 'missing', 'case_index', 'duplicate_count', 'example_ids', 'expected', 'actual', 'warning_details', 'warning_policy')},
            'transitions': [{'kind': e['kind'], 'time': e['created']} for e in task['events']
                            if e['kind'].startswith('state.')]}


class EvolutionNotFound(ValueError):
    pass


class Evolution:
    def __init__(self, runtime, engine):
        self.runtime, self.engine, self.store = runtime, engine, runtime.store

    def save(self, run, event=None, *, candidate_body=None, db=None):
        if event:
            run['timeline'].append({'time': now(), 'event': event})
        with (self.store.connect() if db is None else nullcontext(db)) as c:
            if candidate_body is not None:
                run['candidate'] = self.store.versions.register(
                    c, candidate_body, run['baseline'], goal=run['evolution_goal'],
                    improvements=run['development']['delivery']['improvements'])
            if not c.in_transaction:
                c.execute('BEGIN IMMEDIATE')
            if not outcome_locked(c, run) and run['state'] in TERMINAL and run.get('candidate'):
                if run['state'] == 'succeeded':
                    self._verify_success(c, run)
                    if event and run['state'] == 'inconclusive':
                        run['timeline'][-1]['event'] = run['reason']
                finalize_evaluation(self.store.versions, c, run)
            updated = c.execute('UPDATE evolution_runs SET body=? WHERE id=?',
                                (json.dumps(run, ensure_ascii=False), run['id']))
            if not updated.rowcount:
                raise EvolutionNotFound('Unknown evolution run')
        return run

    def _verify_success(self, db, run):
        adapter = self.runtime.registry.get(run['agent_id'])
        protocol = getattr(adapter, 'trial_protocol', None)
        reason = None
        if protocol and not protocol.decision_valid(run):
            reason = '评价证据与注册的判定策略不匹配'
        elif any(db.execute("SELECT 1 FROM events WHERE task_id=? AND kind='panel.user_message' LIMIT 1",
                            (t['task_id'],)).fetchone() for t in run.get('trials', [])):
            reason = '演进试验存在人工会话干预'
        else:
            try:
                self.store.versions.executable(run['candidate'], adapter, db)
            except (ValueError, OSError) as error:
                reason = str(error)
        if reason:
            run.update(state='inconclusive', reason=reason)
            run.setdefault('decision', {}).update(state=run['state'], reason=reason)

    def get(self, identity):
        with self.store.connect() as c:
            row = c.execute('SELECT body FROM evolution_runs WHERE id=?', (identity,)).fetchone()
        if not row:
            raise EvolutionNotFound('Unknown evolution run')
        return json.loads(row[0])

    def delete_record(self, identity):
        with LOCK, self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT body FROM evolution_runs WHERE id=?', (identity,)).fetchone()
            if not row:
                raise EvolutionNotFound('演进记录不存在')
            run = json.loads(row[0])
            if run['state'] not in TERMINAL:
                raise ValueError('演进尚未结束')
            directory = self.store.root / 'evolution' / identity
            if directory.parent != self.store.root / 'evolution' or Path(run['root']) != directory:
                raise ValueError('演进工作目录与记录不符')
            if run['id'] != identity:
                raise ValueError('演进编号与记录不符')
            ensure_archive(self.store.versions, db, run)
            db.execute('DELETE FROM evolution_runs WHERE id=?', (identity,))
            staged = self.store.stage_workspace_deletion(db, directory)
        if staged is not None:
            self.store._purge_workspace(staged)
        return {'id': identity}

    def list(self):
        with self.store.connect() as c:
            return [json.loads(r[0]) for r in c.execute('SELECT body FROM evolution_runs ORDER BY created DESC')]

    def page(self, page=1, page_size=5, *, run_id=None):
        if page < 1 or page_size not in (5, 10, 20):
            raise ValueError('Invalid pagination parameters')
        with self.store.connect() as c:
            c.execute('BEGIN')
            total = c.execute('SELECT COUNT(*) FROM evolution_runs').fetchone()[0]
            active_agents = sorted({row['agent_id'] for row in active_runs(c)})
            pages = max(1, (total + page_size - 1) // page_size)
            if run_id:
                # Match the list ordering, including runs created at the same time.
                position = c.execute("""SELECT COUNT(*) FROM evolution_runs
                    WHERE (created, id) > (SELECT created, id FROM evolution_runs WHERE id=?)""",
                                     (run_id,)).fetchone()[0]
                page = position // page_size + 1
            page = min(page, pages)
            runs = [json.loads(r[0]) for r in c.execute(
                'SELECT body FROM evolution_runs ORDER BY created DESC, id DESC LIMIT ? OFFSET ?',
                (page_size, (page - 1) * page_size))]
        return {'runs': runs, 'page': page, 'page_size': page_size, 'total': total, 'pages': pages,
                'active_agents': active_agents}

    def create(self, source_ids, slugs, model=None, agent_id='precision', evolution_goal='',
               *, baseline_version=None):
        if not isinstance(evolution_goal, str) or len(evolution_goal) > 4000:
            raise ValueError('改进目标必须是最多 4000 字的文本')
        evolution_goal = evolution_goal.strip()
        if not evolution_goal:
            raise ValueError('请填写改进目标')
        with LOCK:
            adapter = self.runtime.registry.get(agent_id)
            if not adapter.evolution: raise ValueError("Agent does not support evolution")
            if not getattr(adapter, 'file_evolution', False):
                raise ValueError('Agent does not support candidate development')
            with self.store.connect() as db:
                if active_runs(db, agent_id).fetchone():
                    raise ValueError('当前 Agent 已有演进任务正在运行，请等待完成或停止后再启动。')
            protocol = getattr(adapter, 'trial_protocol', None)
            if protocol:
                protocol.check_ready(self.store)
                protocol.validate_selection(slugs, source_ids)
            elif not source_ids or not isinstance(slugs, list) or len(slugs) < 2 or len(set(slugs)) != len(slugs):
                raise ValueError('Select historical task runs to diagnose and distinct evaluation operators')
            sources = [self.store.get(i) for i in source_ids]
            if any(t['domain'] != agent_id or t['state'] not in ('task_succeeded', 'validation_failed', 'execution_failed') for t in sources):
                raise ValueError('Selected historical runs must be completed tasks belonging to this Agent')
            if any(not t['result'].get('session_id') for t in sources):
                raise ValueError('用于诊断的历史任务必须有实际执行会话')
            diagnosis_slugs = {task['slug'] for task in sources}
            benchmark = None
            planner = getattr(protocol, 'plan_benchmark', None)
            if planner:
                independent_slugs = slugs
                benchmark = planner(self, independent_slugs, diagnosis_slugs)
                slugs = [t['slug'] for t in benchmark['tasks']]
            else:
                available = adapter.catalog()
                if any(s not in available for s in slugs):
                    raise ValueError('Unknown evaluation task')
                independent_slugs = [slug for slug in slugs if slug not in diagnosis_slugs]
                if not 1 <= len(independent_slugs) <= 2:
                    raise ValueError('独立验证算子必须选择 1～2 个')
            baseline = self.runtime.adopted(agent_id) if baseline_version is None else baseline_version
            if baseline is None:
                raise ValueError("所选 Agent 缺少初始 Harness")
            self.store.versions.executable(baseline, adapter)
            if any(not adapter.eligible(s) for s in slugs):
                raise ValueError('Evaluation task is unavailable')
            model = evolution_model(self.store, self.engine.client, model)
            identity = uuid.uuid4().hex
            root = self.store.root / 'evolution' / identity
            # Pin evaluator implementation, source tasks, tools and skills for the whole experiment.
            assets = {}
            for file in adapter.assets(list(dict.fromkeys(slugs + [t['slug'] for t in sources]))):
                assets[str(file)] = hashlib.sha256(file.read_bytes()).hexdigest()
            frozen = root / 'evaluator-snapshot'
            assets.update(freeze_evaluator_modules(frozen, protocol, self.engine.client.engine_id))
            run = {'evolution_goal': evolution_goal, 'id': identity, 'state': 'planned', 'stage': 'development', 'baseline': baseline,
                   'agent_id': agent_id,
                   'harness_id': adapter.harness_id,
                   'model': model, 'slugs': slugs, 'independent_slugs': independent_slugs,
                   'policy': adapter.policy(), 'assets': assets,
                   
                   'evidence': [dict(build_evidence_index(t, root / 'diagnosis' / str(i), self.store.root), matches_development_baseline=t['version']==baseline) for i, t in enumerate(sources)], 'timeline': [], 'trials': [],
                   'root': str(root), 'engine_url': self.engine.client.url, 'engine_id': self.engine.client.engine_id, 'created': now()}
            if benchmark:
                run['benchmark'] = benchmark
            if protocol:
                protocol.initialize(self, run)
            run['evaluator_id'] = digest({'policy': run['policy'], 'assets': assets})
            (frozen / 'policy.json').write_text(json.dumps(run['policy'], indent=2), encoding='utf-8')
            with self.store.connect() as c:
                c.execute('BEGIN IMMEDIATE')
                if active_runs(c, agent_id).fetchone():
                    raise ValueError('当前 Agent 已有演进任务正在运行')
                self.store.versions.load(baseline, c)
                if baseline_version is None and self.runtime.adopted(agent_id) != baseline:
                    raise ValueError('采用版本已变化，请重新启动演进')
                c.execute('INSERT INTO evolution_runs VALUES(?,?,?)', (identity, json.dumps(run), now()))
            return self.save(run, 'planned: engine-owned development and comparative evaluation')

    def unchanged(self, run):
        return all(Path(p).is_file() and hashlib.sha256(Path(p).read_bytes()).hexdigest() == h
                   for p, h in run['assets'].items())

    def stop_inconclusive(self, run, reason):
        run.update(stop_outcome='inconclusive', reason=reason)
        self.save(run, reason)
        return self.cancel(run['id'])

    def tick(self, identity):
        with LOCK:
            run = self.get(identity)
            if run['state'] in TERMINAL:
                return self.reconcile_terminal(run)
            if not owns_session(self.engine.client, run):
                raise ValueError('Evolution is bound to a different engine')
            if run['state'] == 'cancelling':
                return self.cancel(identity)
            protocol = getattr(self.runtime.registry.get(run['agent_id']), 'trial_protocol', None)
            if protocol and not protocol.configured(run):
                return self.stop_inconclusive(run, '演进任务未绑定所选 Agent 的评测协议')
            developing = run['state'].startswith('development_') or run['state'] == 'developing'
            if not developing and not self.unchanged(run):
                run.update(stop_outcome='inconclusive', reason='Pinned evaluator or task assets changed')
                self.save(run, 'evaluation integrity failed; stopping all remaining trials')
                return self.cancel(identity)
            if protocol and run['state'] in protocol.states:
                return protocol.advance(self, run)
            if run['state'].startswith('development_') or run['state'] == 'developing':
                from .engine_development import tick
                return tick(self, run)
            if run['state'] == 'planned':
                from .engine_development import start
                return start(self, run)
            if run['state'] == 'evaluating':
                if not run['trials']:
                    if protocol:
                        return protocol.enqueue(self, run)
                    return self.enqueue_paired_tasks(run)
                for trial in run['trials']:
                    if 'passed' in trial:
                        continue
                    task = self.store.get(trial['task_id'])
                    adapter = self.runtime.registry.get(run['agent_id'])
                    if task['state'] == 'queued' and not hasattr(adapter, 'workflow_driver'):
                        self.runtime.advance(task['id'])
                        return self.save(run, 'advanced ' + task['id'])
                    if task['state'] in ('queued', 'preparing', 'engine_running', 'validating', 'stopping'):
                        return run
                    interventions = any(e['kind'] == 'panel.user_message' for e in task['events'])
                    verdict = adapter.evaluate(task)
                    trial.update(passed=verdict['passed'], comparable=verdict['comparable'],
                                 manual_intervention=interventions, artifact_integrity=verdict.get('artifact_integrity'),
                                 terminal_state=task['state'], trajectory=trajectory(task),
                                 duration_seconds=elapsed(task, task['created']),
                                 timing_scope='creation-through-completion', finished=now())
                    return self.save(run, 'evaluated ' + task['id'])
                # Earlier trials may have been edited while later trials ran.
                for trial in run['trials']:
                    checked = self.runtime.registry.get(run['agent_id']).evaluate(self.store.get(trial['task_id']))
                    trial['passed']=checked['passed']
                    integrity = checked.get('artifact_integrity')
                    if integrity:
                        trial['artifact_integrity'] = integrity
                        if integrity['status'] == 'invalid':
                            trial.update(passed=False, comparable=False)
                baseline = sum(t['passed'] for t in run['trials'] if t['role'] == 'baseline')
                candidate = sum(t['passed'] for t in run['trials'] if t['role'] == 'candidate')
                run['scores'] = {'baseline_passes': baseline, 'candidate_passes': candidate, 'tasks_per_arm': len(run['trials']) // 2}
                adapter=self.runtime.registry.get(run['agent_id'])
                scorer=getattr(adapter,'decide',None)
                if scorer is None:
                    run.update(state='inconclusive',decision={'state':'inconclusive','reason':'unsupported_evaluation_policy'})
                    return self.save(run,'Agent has no comparative evaluation decision method')
                decision = scorer(run['trials'], run['slugs'], run['policy'])
                run['decision'] = decision
                run['state'] = decision['state']
                return self.save(run, 'fixed Agent evaluator decision')
            return run

    def enqueue_paired_tasks(self, run):
        from .trials import next_paired_task
        adapter = self.runtime.registry.get(run['agent_id'])
        options = {}
        if hasattr(adapter, 'workflow_driver'):
            options.update(workflow_model=run['model'], evolution_trial=True, experiment_id=run['id'])
        while len(run['trials']) < 2 * len(run['slugs']):
            role, slug, request_id = next_paired_task(run)
            task_id = self.runtime.create(run['agent_id'], slug, run[role], request_id=request_id, **options)
            run['trials'].append({'slug': slug, 'role': role, 'task_id': task_id})
        return self.save(run, 'comparative evaluation tasks created')

    def recover_unlinked_trial(self, run):
        """An interrupted enqueue can only have created the next deterministic trial."""
        if not run.get('candidate') or len(run['trials']) >= 2 * len(run.get('slugs', [])):
            return False
        from .trials import next_paired_task
        role, slug, task_id = next_paired_task(run)
        with self.store.connect() as db:
            owned = db.execute(
                "SELECT 1 FROM tasks t JOIN task_workflows w ON w.task_id=t.id "
                "WHERE t.id=? AND t.domain=? AND t.slug=? AND t.version=? "
                "AND json_extract(w.body,'$.evolution_trial')=1 AND json_extract(w.body,'$.experiment_id')=?",
                (task_id, run['agent_id'], slug, run[role], run['id'])).fetchone()
        if not owned:
            return False
        run['trials'].append(dict(task_id=task_id, role=role, slug=slug))
        return True

    def reconcile_terminal(self, run):
        """A closed experiment does not imply that its engine sessions are closed."""
        invalid = run['state'] in ('inconclusive', 'failed', 'cancelled')
        changed = invalid and self.recover_unlinked_trial(run)
        for trial in run['trials']:
            task = self.store.get(trial['task_id'])
            try:
                adapter = self.runtime.registry.get(run['agent_id'])
                if hasattr(adapter, 'workflow_driver'):
                    if invalid and task['state'] in ('queued', 'engine_running', 'validating'):
                        adapter.workflow_driver(self.runtime, self.engine).stop(task['id'], from_evolution=True)
                        task = self.store.get(task['id'])
                elif invalid and task['state'] == 'queued':
                    self.store.transition(task['id'], task['state'], 'cancelled', task['result'])
                    task = self.store.get(task['id'])
                if trial.get('terminal_state') != task['state'] or trial.get('reconcile_error'):
                    trial.update(terminal_state=task['state'], trajectory=trajectory(task))
                    trial.pop('reconcile_error', None)
                    changed = True
            except Exception as error:
                # One unavailable session must not prevent collecting the others.
                if trial.get('reconcile_error') != str(error):
                    trial['reconcile_error'] = str(error)
                    changed = True
        if changed:
            self.save(run, 'reconciled execution sessions; experiment verdict unchanged')
        return run

    def cancel(self, identity):
        with LOCK:
            run = self.get(identity)
            if run['state'] in TERMINAL:
                return run
            if not owns_session(self.engine.client, run):
                raise ValueError('Evolution is bound to a different engine')
            development_active = run['state'].startswith('development_') or run['state'] == 'developing' or run.get('development_cancel_pending', False)
            self.recover_unlinked_trial(run)
            run['state'] = 'cancelling'
            if run.get('session_id') and development_active:
                run['development_cancel_pending'] = True
            self.save(run)
            protocol = getattr(self.runtime.registry.get(run['agent_id']), 'trial_protocol', None)
            cancel_review = getattr(protocol, 'cancel_review', None)
            pending = cancel_review(self.engine.client, run) if cancel_review else False
            if run.get('development_cancel_pending'):
                from .engine_development import cancel_pending
                try:
                    run['development_cancel_pending'] = cancel_pending(self.engine.client, run)
                except (RuntimeError, OSError, ValueError) as error:
                    run['last_error'] = str(error)
                    return self.save(run)
                pending = pending or run['development_cancel_pending']
            for trial in run['trials']:
                task = self.store.get(trial['task_id'])
                adapter = self.runtime.registry.get(run['agent_id'])
                if trial.get('evaluation', {}).get('state') == 'running':
                    trial['evaluation'].update(state='cancelled', finished=now())
                if (hasattr(adapter, 'workflow_driver')
                        and task['state'] in ('queued', 'engine_running', 'validating', 'stopping')):
                    state = adapter.workflow_driver(self.runtime, self.engine).stop(task['id'], from_evolution=True)
                    pending = pending or state['state'] == 'stopping'
                elif task['state'] == 'queued':
                    self.store.transition(task['id'], task['state'], 'cancelled', task['result'])
            for trial in run['trials']:
                task = self.store.get(trial['task_id'])
                trial.update(terminal_state=task['state'], trajectory=trajectory(task))
            run['state'] = 'cancelling' if pending else run.get('stop_outcome', 'cancelled')
            if not pending:
                run['finished'] = now()
            return self.save(run, 'cancellation requested' if pending else 'cancellation confirmed')
