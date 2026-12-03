"""Editable candidate workspace; never use development results as formal scores."""
import json
from pathlib import Path
import hashlib
import subprocess
from .requests import submit, confirmed
from rasbot.core import now
from rasbot.source_package import hashes
from .roles import goal_prompt


def prepare(evo, run, body):
    run.update(state='development_preparing', stage='development', development_body=body)
    evo.save(run, 'preparing candidate development workspace')
    attempts = run.setdefault('preparation_attempts', [])
    root = Path(run['root']) / ('development' if not attempts else 'development-retry-' + str(len(attempts)))
    attempts.append({'root':str(root), 'started':now()})
    evo.save(run)
    root.mkdir()
    adapter = evo.runtime.registry.get(run['agent_id'])
    source = dict(evo.store.get(run['evidence'][0]['task_id']))
    try:
        run['development'] = adapter.prepare_development(evo.runtime, source, root, body)
    except (subprocess.TimeoutExpired, OSError) as error:
        attempts[-1].update(error=str(error), finished=now())
        run['development'] = {'root':str(root), 'status':'preparation_paused', 'training_slug':source.get('slug')}
        run.update(state='development_preparation_paused', reason='工作区准备超时或资源暂不可用，可继续重试；原现场已保留')
        return evo.save(run, run['reason'])
    with evo.store.connect() as c:
        parent = json.loads(c.execute('SELECT body FROM versions WHERE id=?', (run['baseline'],)).fetchone()[0])
    adapter.bind_development_parent(run['development'], parent['execution_files'])
    baseline_path = root / 'baseline-sources.json'
    baseline_path.write_text(json.dumps(parent['execution_files'], ensure_ascii=False), encoding='utf-8')
    run['development']['baseline_sources'] = str(baseline_path)
    run['development']['developer_session_id'] = run.get('session_id')
    run['state'] = 'development_ready'
    return evo.save(run, 'candidate development ready; formal evaluation tasks not exposed')


def relay(evo, run, reason, role="developer"):
    """Called only after confirmed idle; snapshots never count as promotion."""
    adapter = evo.runtime.registry.get(run['agent_id'])
    dev = run['development']
    if any(adapter.development_asset_changes(dev).values()):
        return False
    files = adapter.collect_development(dev)
    checkpoint = {'created': now(), 'parent': run['baseline'],
                  'files': files, 'file_hashes': hashes(files), 'reason': reason,
                  'check': dev.get('check'), 'session_id': run['session_id'],
                  'previous_report': (dev.get('episodes') or [{}])[-1].get('developer_report', ''),
                  'scope': 'source-integrity-checked development only; not accepted candidate'}
    dev['checkpoint'] = checkpoint
    dev.setdefault('checkpoints', []).append(checkpoint)
    if dev.get('episodes'):
        dev['episodes'][-1].update(finished=now(), reason=reason)
    dev['role'] = role
    dev['status'] = 'ready'
    run['state'] = 'development_ready'
    signature = hashlib.sha256(json.dumps({'files':hashes(files), 'role':role,
        'check':{k:(dev.get('check') or {}).get(k) for k in ('passed','reason')},
        'plan':run.get('proposal'),
        'review':{k:(dev.get('local_review') or {}).get(k) for k in ('status','target')}}, sort_keys=True).encode()).hexdigest()
    dev['repeat_count'] = dev.get('repeat_count', 0) + 1 if dev.get('progress_signature') == signature else 1
    dev['progress_signature'] = signature
    if dev['repeat_count'] >= run['policy'].get('no_progress_limit', 3):
        run.update(state='development_paused', reason='相同源码和检查结果连续重复，等待继续或停止')
        dev['status'] = 'paused'
    evo.save(run, 'development checkpoint saved; confirmed idle session handed off')
    return True


def pause(evo, run, reason, role):
    dev = run['development']
    adapter = evo.runtime.registry.get(run['agent_id'])
    try:
        files = adapter.collect_development(dev)
        if any(adapter.development_asset_changes(dev).values()):
            raise ValueError('Protected assets changed before pause')
    except (ValueError, OSError) as error:
        run.update(state='failed', reason=str(error))
        dev['status'] = 'failed'
        return evo.save(run, run['reason'])
    dev['checkpoint'] = {'created':now(), 'parent':run['baseline'], 'files':files,
        'file_hashes':hashes(files), 'reason':reason, 'check':dev.get('check'),
        'session_id':run['session_id'],
        'previous_report':(dev.get('episodes') or [{}])[-1].get('developer_report','')}
    dev.setdefault('checkpoints', []).append(dev['checkpoint'])
    dev.update(role=role, status='paused')
    run.update(state='development_paused', reason=reason)
    return evo.save(run, reason)


def tick(evo, run):
    if run['state'] == 'development_retry_preparation':
        return prepare(evo, run, run['development_body'])
    if run['state'] == 'development_unknown':
        if confirmed(evo, run):
            run['state'] = 'developing'
            run.pop('last_error', None)
            return evo.save(run, 'observed original development request; resumed polling')
        return run
    if run['state'] == 'development_starting':
        dev = run['development']
        sid = dev.get('opening_session_id')
        if not sid:
            excluded = [e['session_id'] for e in dev.get('episodes', [])]
            sid = evo.engine.client.recover_session(dev['root'], excluded)
        if isinstance(sid, str) and sid:
            dev['recovered_session'] = sid
            dev['recovering_configuration'] = True
            run['state'] = 'development_ready'
            return evo.save(run, 'recovered existing development session; no duplicate creation')
        return run
    if run['state'] == 'development_preparing':
        run['last_error'] = 'Development request outcome uncertain; inspect session before cancelling. Not replayed.'
        return evo.save(run)
    adapter = evo.runtime.registry.get(run['agent_id'])
    dev = run['development']
    if run['state'] == 'development_ready':
        try:
            role = dev.get('role', 'developer')
            if role == 'planner':
                role = dev['role'] = 'developer'
            if role == 'checker':
                # The developer's filesystem is not an authoritative baseline.
                with evo.store.connect() as c:
                    parent = json.loads(c.execute('SELECT body FROM versions WHERE id=?', (run['baseline'],)).fetchone()[0])
                baseline_path = Path(dev['root']) / 'baseline-sources.json'
                if baseline_path.is_symlink() or (hasattr(baseline_path, 'is_junction') and baseline_path.is_junction()):
                    raise ValueError('Linked baseline sources rejected')
                baseline_path.write_text(json.dumps(parent['execution_files'], ensure_ascii=False), encoding='utf-8')
                dev['baseline_sources'] = str(baseline_path)
            prompt = (goal_prompt(run, '独立本地检查智能体') + adapter.review_prompt(run, dev) if role == 'checker' else
                      goal_prompt(run, '候选开发智能体') + adapter.development_prompt(dev, run['proposal']) +
                      '\n独立检查反馈：' + json.dumps(dev.get('local_review'), ensure_ascii=False))
            if role == 'checker' and hashes(adapter.collect_development(dev)) != dev['review_file_hashes']:
                raise ValueError('Candidate changed before independent local check')
            if role != 'checker' and dev.get('checkpoint') and hashes(adapter.collect_development(dev)) != dev['checkpoint']['file_hashes']:
                raise ValueError('Development checkpoint source changed before handoff')
        except (KeyError, ValueError, OSError) as error:
            run.update(state='failed', reason=str(error))
            dev['status'] = 'failed'
            return evo.save(run, run['reason'])
        dev['opening_session_id'] = dev.get('recovered_session')
        run['state'] = 'development_starting'
        evo.save(run, 'development session creation requested')
        run.setdefault('proposal_session_id', run.get('session_id'))
        run['session_id'] = dev.pop('recovered_session', None) or (dev.get('developer_session_id') if role == 'developer' else None) or evo.engine.client.open_session(dev['root'])
        dev['opening_session_id'] = run['session_id']
        evo.save(run)
        if role == 'developer':
            dev['developer_session_id'] = run['session_id']
            evo.engine.client.set_tool_policy(run['session_id'], None)
        dev['session_id'] = run['session_id']
        if not any(e['session_id'] == run['session_id'] for e in dev.setdefault('episodes', [])) or not dev.get('recovering_configuration'):
            dev['episodes'].append({'role': role, 'session_id': run['session_id'], 'started': now()})
        dev.pop('recovering_configuration', None)
        evo.save(run)
        evo.engine.client.set_model(run['session_id'], run['model'])
        (Path(dev['root']) / 'instructions.md').write_text(prompt, encoding='utf-8')
        dev.setdefault('started', now())
        dev.update(status='running')
        run['state'] = 'development_unknown'
        evo.save(run)
        submit(evo, run, prompt)
        run['state'] = 'developing'
        return evo.save(run, 'editable development session submitted')
    if run['state'] != 'developing':
        return run  # Uncertain requests must never be blindly replayed.
    context = evo.engine.client.session_context(run['session_id'])
    (Path(dev['root']) / 'context.json').write_text(json.dumps(context, ensure_ascii=False), encoding='utf-8')
    dev['context_artifact'] = str(Path(dev['root']) / 'context.json')
    episode_path = Path(dev['root']) / ('episode-' + str(len(dev.get('episodes', []))) + '.json')
    episode_path.write_text(json.dumps(context, ensure_ascii=False), encoding='utf-8')
    if not context or context[-1].get('type') != 'idle':
        return evo.save(run)
    messages = [m for m in context if m.get('type') == 'assistant']
    tools = [p for m in messages for p in m.get('content', []) if p.get('type') == 'tool']
    completed = [p.get('name') for p in tools if p.get('state', {}).get('status') == 'completed']
    reports = ['\n'.join(p['text'] for p in m.get('content', [])
                         if p.get('type') == 'text' and p.get('text')) for m in messages]
    report = next((text for text in reversed(reports) if text), '')
    dev['episodes'][-1].update(context_artifact=str(episode_path), completed_tools=completed,
                               developer_report=report)
    try:
        dev['source_changes'] = adapter.observe_development(dev)
        if dev.get('role') == 'checker' and hashes(adapter.collect_development(dev)) != dev['review_file_hashes']:
            raise ValueError('Local checker changed candidate sources')
        if context[-1].get('outcome') == 'unknown':
            run.update(state='development_unknown', last_error='执行终态未知，请核查会话后处理；不重复提交')
            dev['status'] = 'unknown'
            return evo.save(run, run['last_error'])
        if context[-1].get('outcome') != 'succeeded':
            if dev.get('role') == 'checker':
                return pause(evo, run, '检查引擎未正常完成，等待继续', dev['role'])
            if relay(evo, run, 'Development session ended unsuccessfully'):
                return run
            raise ValueError('Candidate development did not succeed')
        changes = adapter.development_asset_changes(dev)
        if any(changes.values()):
            dev['check'] = {'passed': False, 'validation': {'passed': False, 'reason': 'Protected task assets changed', 'asset_changes': changes}}
            run['failure_code'] = 'protected_assets_changed'
            raise ValueError('Development changed protected smoke task assets')
        blocked_review = (dev.get('role') == 'checker' and adapter.parse_development_review(report)['status'] == 'blocked')
        if not completed and not blocked_review:
            raise ValueError('Development session has no observed completed tool call')
        files = adapter.collect_development(dev)
    except (ValueError, OSError) as error:
        run.update(state='failed', reason=str(error)); dev['status'] = 'failed'
        return evo.save(run, 'development freeze rejected')
    if dev.get('role', 'developer') == 'developer':
        try:
            request = json.loads(report.strip())
        except (ValueError, TypeError):
            request = {}
        if isinstance(request, dict) and request.get('action') == 'revise_plan' and isinstance(request.get('reason'), str):
            dev['local_review'] = {'status':'defect','target':'plan','findings':request['reason']}
            relay(evo, run, 'Developer requested plan revision', role='developer')
            return run
    if dev.get('role') == 'checker':
        if hashes(files) != dev['review_file_hashes']:
            run.update(state='failed', reason='Local checker changed candidate sources')
            dev['status'] = 'failed'
            return evo.save(run, run['reason'])
        review = adapter.parse_development_review(report)
        dev['local_review'] = review
        if review['status'] == 'blocked':
            return pause(evo, run, review['findings'], 'checker')
        if not review['passed']:
            if relay(evo, run, 'Independent local check failed: ' + review['findings'], role='developer'):
                return run
            run.update(state='failed', reason='Independent local check failed')
            dev['status'] = 'failed'
            return evo.save(run, run['reason'])
    dev['check'] = adapter.check_development(evo.runtime, dev, None)
    if dev['check'].get('reason')=='budget_exhausted':
        run['failure_code'] = 'budget_exhausted'
        return pause(evo, run, '本地检查超时，未完成验收', dev.get('role', 'developer'))
    if dev['check'].get('reason')=='toolchain_evidence_unavailable':
        return pause(evo, run, '本地检查环境受阻，证据不可用', dev.get('role', 'developer'))
    if not dev['check']['passed']:
        if relay(evo, run, 'Candidate freeze check failed'):
            return run
        run.update(state='failed', reason='Candidate freeze check failed', failure_code='development_check_failed')
        dev['status'] = 'failed'
        return evo.save(run, run['reason'])
    try:
        if adapter.collect_development(dev) != files:
            raise ValueError('Candidate sources changed during platform acceptance')
        if any(adapter.development_asset_changes(dev).values()):
            raise ValueError('Protected task assets changed during platform acceptance')
    except (ValueError, OSError) as error:
        run.update(state='failed', reason=str(error))
        dev['status'] = 'failed'
        return evo.save(run, run['reason'])
    if dev.get('role') != 'checker':
        with evo.store.connect() as c:
            parent = json.loads(c.execute('SELECT body FROM versions WHERE id=?', (run['baseline'],)).fetchone()[0])
        if files == parent['execution_files']:
            run.update(state='rejected', reason='当前任务未形成候选：源码与基线相同', finished=now())
            dev['status'] = 'unchanged'
            return evo.save(run, run['reason'])
        dev.update(role='checker', review_file_hashes=hashes(files), status='checking')
        run['state'] = 'development_ready'
        return evo.save(run, 'candidate ready for independent local checker')
    body = run.pop('development_body'); body['execution_files'] = files
    dev.update(status='frozen', frozen=now(), file_hashes=hashes(files), tool_calls=len(tools))
    return evo.register_candidate(run, body)
