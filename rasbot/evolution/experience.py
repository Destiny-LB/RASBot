"""Evidence-backed observations, not model-authored assertions of general laws."""
import json
from rasbot.core import now


def features(run):
    dev = run.get('development', {})
    stage = run.get('stage', 'unknown')
    failure_code = run.get('failure_code', run.get('state', 'unknown'))
    observed = dev.get('source_changes', {})
    components = observed.get('components', [])
    component = '+'.join(sorted(components)) if components else ('none' if observed.get('status') == 'observed' else 'unknown')
    return {'failure_stage': stage, 'failure_code': failure_code,
            'changed_component': component}


def diagnostic(run):
    """Only diagnosis-workspace structural evidence; no formal task output."""
    from pathlib import PurePosixPath
    dev = run.get('development', {})
    verdict = (dev.get('check') or {}).get('validation') or {}
    def paths(values):
        return [p for p in values[:50] if isinstance(p, str) and '\\' not in p
                and ':' not in p and not PurePosixPath(p).is_absolute()
                and '..' not in PurePosixPath(p).parts]
    decision=run.get('decision') or {}
    result = {'stage': run.get('stage', 'unknown'),
              'decision_reason':decision.get('reason'),'failure_cause':decision.get('cause'),
              'promotion_basis':decision.get('basis')}
    # Platform-defined messages only; never forward arbitrary evaluator text.
    if verdict.get('reason') == 'Protected task assets changed':
        result['reason'] = verdict['reason']
    if isinstance(verdict.get('asset_changes'), dict):
        result['asset_changes'] = {k: paths(verdict['asset_changes'].get(k, [])) for k in ('added', 'modified', 'deleted')}
    observed = dev.get('source_changes', {})
    result['source_changes'] = {'status': observed.get('status', 'not_recorded'),
                                'paths': paths(observed.get('paths', [])),
                                'components': observed.get('components', [])}
    from rasbot.precision.promotion_evidence import summary
    result['meta_evaluation']=summary(run)
    return result



class Experience:
    def __init__(self, store):
        self.store = store
        with store.connect() as c:
            c.execute('CREATE TABLE IF NOT EXISTS experiences (run_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, body TEXT NOT NULL, created TEXT NOT NULL)')

    def record(self, run):
        item = {'run_id': run['id'], 'agent_id': run['agent_id'],
                'baseline': run['baseline'], 'candidate': run.get('candidate'),
                'outcome': run['state'], 'evaluator_id': run['evaluator_id'],
                'scores': run.get('scores'), 'decision': run.get('decision'),
                'diagnosis': run.get('proposal', {}).get('diagnosis', '')[:3000],
                'reason': run.get('reason'),
                'trial_ids': [t['task_id'] for t in run['trials']],
                'development_check': run.get('development', {}).get('check'),
                'scope': run['policy'].get('scope'), 'created': now(),
                'interpretation': 'Observed experiment only; diagnosis is an unverified hypothesis; historical promotion may have been rolled back'}
        from rasbot.precision.promotion_evidence import summary
        item['meta_evaluation']=summary(run)
        item.update(features(run))
        item['diagnostic'] = diagnostic(run)
        item['evidence_refs'] = {'run_id': run['id']}
        item['applicability'] = {'agent_id': item['agent_id'], 'evaluator_id': item['evaluator_id'], 'scope': item['scope']}
        with self.store.connect() as c:
            c.execute('INSERT INTO experiences VALUES(?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET body=excluded.body',
                      (run['id'], item['agent_id'], json.dumps(item, ensure_ascii=False), item['created']))
        return item

    def list(self, agent_id, limit=20):
        with self.store.connect() as c:
            return [json.loads(r[0]) for r in c.execute(
                'SELECT body FROM experiences WHERE agent_id=? ORDER BY created DESC, run_id DESC LIMIT ?',
                (agent_id, max(1, min(int(limit), 100))))]
