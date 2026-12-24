"""Workspace preparation and durable delivery checkpoints; no role scheduling."""
import json
import hashlib
import subprocess
from pathlib import Path
from rasbot.core import now
from rasbot.version_management.evaluation import read_archive
from rasbot.precision.benchmark.catalog import SCHEMA as PRECISION_BENCHMARK


def write_history_index(store, run, path):
    """Index prior runs directly so older runs and subsequent rollbacks are visible."""
    from .states import TERMINAL

    states = sorted(TERMINAL)
    placeholders = ', '.join('?' for _ in states)
    query = f"""SELECT body FROM evolution_runs
                WHERE id != ? AND json_extract(body, '$.agent_id') = ?
                  AND json_extract(body, '$.state') IN ({placeholders})
                ORDER BY created DESC, id DESC"""
    entries = []
    with store.connect() as connection:
        for row in connection.execute(query, (run['id'], run['agent_id'], *states)):
            prior = json.loads(row['body'])
            dev = prior.get('development') or {}
            changes = dev.get('source_changes') or {}
            event = connection.execute(
                'SELECT created,version FROM version_adoptions WHERE run_id=? AND reverts IS NOT NULL ORDER BY seq DESC LIMIT 1',
                (prior['id'],)).fetchone()
            rollback = {'time': event['created'], 'version': event['version']} if event else None
            entry = {
                'run_id': prior['id'], 'goal': prior.get('evolution_goal'),
                'baseline': prior.get('baseline'), 'candidate': prior.get('candidate'),
                'outcome': prior['state'], 'reason': prior.get('reason') or (prior.get('decision') or {}).get('reason'),
                'rollback': rollback, 'changed_paths': changes.get('paths'),
                'development_directory': dev.get('root'),
            }
            if (prior.get('decision') or {}).get('schema') == PRECISION_BENCHMARK:
                try:
                    card_path, _ = read_archive(store.versions, connection, prior['id'])
                except (ValueError, OSError) as error:
                    entry['scorecard_error'] = str(error)
                else:
                    entry['scorecard_path'] = str(card_path)
            entries.append(entry)
    path.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding='utf8')


def prepare(evo, run, body):
    run.update(state='development_preparing', stage='development')
    evo.save(run, 'preparing candidate development workspace')
    root = Path(run['root']) / 'development'
    adapter = evo.runtime.registry.get(run['agent_id'])
    source = {'evidence': run['evidence']}
    baseline_files = body['execution_files'].copy()
    try:
        root.mkdir()
        run['development'] = adapter.prepare_development(evo.runtime, source, root, body)
    except (subprocess.TimeoutExpired, OSError) as error:
        run['development'] = {'root':str(root), 'status':'failed'}
        run.update(state='failed', finished=now(), reason='工作区准备失败，原现场已保留：' + str(error))
        return evo.save(run, run['reason'])
    adapter.bind_development_parent(run['development'], baseline_files)
    baseline_path = root / 'baseline-sources.json'
    baseline_path.write_text(json.dumps(baseline_files, ensure_ascii=False), encoding='utf-8')
    run['development']['baseline_sources'] = str(baseline_path)
    history_path = (root / 'evolution-history.json').resolve()
    write_history_index(evo.store, run, history_path)
    run['development']['history_index'] = str(history_path)
    evidence_hashes = {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                       for path in (baseline_path, history_path)}
    for evidence in run['evidence']:
        if not evidence.get('evidence_index'): continue
        index = Path(evidence['evidence_index'])
        # Protect the small index and task record, not every historical artifact.
        record = json.loads(index.read_text(encoding='utf8')).get('record')
        paths = [index] + ([Path(record)] if record else [])
        for path in paths:
            if path.is_file() and path.suffix not in ('.db', '.sqlite'):
                evidence_hashes[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    if run['development'].get('version_tool'):
        tool = Path(run['development']['version_tool'])
        evidence_hashes[str(tool)] = hashlib.sha256(tool.read_bytes()).hexdigest()
    run['development']['evidence_hashes'] = evidence_hashes

    run['state'] = 'development_ready'
    return evo.save(run, 'candidate development ready; formal evaluation tasks not exposed')
