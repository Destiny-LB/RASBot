"""Atomic changes to the selected version, with an independent rollback stack."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from rasbot.core import now
from rasbot.evolution.states import active_runs
from rasbot.task_management.states import TASK_STATES
from .registry import checked_file, write_json


def latest_promotion(db, agent):
    return db.execute("""SELECT p.* FROM version_adoptions p
        WHERE p.agent_id=? AND p.reverts IS NULL
        AND NOT EXISTS (SELECT 1 FROM version_adoptions r WHERE r.reverts=p.seq)
        ORDER BY p.seq DESC LIMIT 1""", (agent,)).fetchone()


def rollback_blocker(db, agent):
    active = [state for state, label in TASK_STATES.items() if label not in ('succeeded', 'failed', 'cancelled')]
    markers = ','.join('?' for _ in active)
    if db.execute(f'SELECT 1 FROM tasks WHERE domain=? AND state IN ({markers}) LIMIT 1',
                  (agent, *active)).fetchone():
        return '当前 Agent 有未结束的任务，结束后可回滚'
    if active_runs(db, agent).fetchone():
        return '当前 Agent 正在演进，结束后可回滚'
    return ''


def archive_promotion(registry, db, run, timestamp):
    candidate = run['candidate']
    digest = None
    decision = run.get('decision') or run.get('scores')
    if decision:
        directory = registry.root / candidate
        with TemporaryDirectory(dir=directory) as tmp:
            draft = Path(tmp) / 'scorecard.json'
            write_json(draft, decision)
            digest = hashlib.sha256(draft.read_bytes()).hexdigest()
            draft.replace(directory / ('scorecard-' + digest + '.json'))
    db.execute("""INSERT INTO version_adoptions(agent_id, previous, version, run_id, created, scorecard, evaluator_id)
                  VALUES(?,?,?,?,?,?,?)""", (run['agent_id'], run['baseline'], candidate, run['id'],
                                            timestamp, digest, run.get('evaluator_id')))


def scorecard(registry, db, seq):
    row = db.execute('SELECT version,scorecard FROM version_adoptions WHERE seq=?', (seq,)).fetchone()
    if not row or not row['scorecard']:
        raise ValueError('未找到晋升成绩单')
    path = checked_file(registry.root / row['version'], 'scorecard-' + row['scorecard'] + '.json')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != row['scorecard']:
        raise ValueError('晋升成绩单校验失败')
    return json.loads(raw)


def adopt(store, db, run, fallback):
    agent = run['agent_id']
    current = db.execute('SELECT version FROM champions WHERE domain=?', (agent,)).fetchone()
    if (current[0] if current else fallback) != run['baseline']:
        return '评测期间采用版本已变化，需要重新对照评测'
    body = store.versions.load(run['candidate'], db)
    if body.get('agent_id') != agent:
        raise ValueError('候选版本不属于当前 Agent')
    archive_promotion(store.versions, db, run, now())
    db.execute('INSERT INTO champions VALUES(?,?) ON CONFLICT(domain) DO UPDATE SET version=excluded.version',
               (agent, run['candidate']))


def rollback(store, agent, version, promotion_id):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        promotion = latest_promotion(db, agent)
        if not promotion or promotion['seq'] != promotion_id or promotion['version'] != version:
            raise ValueError('采用记录已变化，请刷新版本管理')
        blocker = rollback_blocker(db, agent)
        if blocker:
            raise ValueError(blocker)
        previous = promotion['previous']
        if store.versions.load(previous, db).get('agent_id') != agent:
            raise ValueError('回滚版本不属于当前 Agent')
        changed = db.execute('UPDATE champions SET version=? WHERE domain=? AND version=?',
                             (previous, agent, version))
        if changed.rowcount != 1:
            raise ValueError('当前采用版本已变化')
        db.execute("""INSERT INTO version_adoptions(agent_id,previous,version,run_id,created,reverts)
                      VALUES(?,?,?,?,?,?)""", (agent, version, previous, promotion['run_id'], now(), promotion_id))
        return {'version': previous}
