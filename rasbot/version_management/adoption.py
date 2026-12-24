"""Atomic changes to the selected version, with an independent rollback stack."""
from rasbot.core import now
from rasbot.evolution.states import active_runs
from rasbot.task_management.states import TASK_STATES
from .evaluation import require_qualification


def latest_adoption(db, agent):
    return db.execute("""SELECT p.* FROM version_adoptions p
        WHERE p.agent_id=? AND p.reverts IS NULL
        AND NOT EXISTS (SELECT 1 FROM version_adoptions r WHERE r.reverts=p.seq)
        ORDER BY p.seq DESC LIMIT 1""", (agent,)).fetchone()


def switch_blocker(db, agent):
    active = [state for state, label in TASK_STATES.items() if label not in ('succeeded', 'failed', 'cancelled')]
    markers = ','.join('?' for _ in active)
    if db.execute(f'SELECT 1 FROM tasks WHERE domain=? AND state IN ({markers}) LIMIT 1',
                  (agent, *active)).fetchone():
        return '当前 Agent 有未结束的任务，结束后可切换版本'
    if active_runs(db, agent).fetchone():
        return '当前 Agent 正在演进，结束后可切换版本'
    return ''


def adopt(runtime, agent, version, current, run_id):
    store = runtime.store
    adapter = runtime.registry.get(agent)
    initial = runtime.baseline_for(agent)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        prior = db.execute('SELECT version FROM adopted_versions WHERE domain=?', (agent,)).fetchone()
        if not current or (prior[0] if prior else initial) != current or version == current:
            raise ValueError('当前采用版本已变化，请刷新版本管理')
        blocker = switch_blocker(db, agent)
        if blocker:
            raise ValueError(blocker)
        require_qualification(store.versions, db, agent, version, run_id)
        store.versions.executable(version, adapter, db)
        db.execute("""INSERT INTO version_adoptions(agent_id,previous,version,run_id,created)
                      VALUES(?,?,?,?,?)""", (agent, current, version, run_id, now()))
        db.execute('INSERT INTO adopted_versions VALUES(?,?) ON CONFLICT(domain) DO UPDATE SET version=excluded.version',
                   (agent, version))
        return {'version': version}


def rollback(store, agent, version, adoption_id):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        entry = latest_adoption(db, agent)
        if not entry or entry['seq'] != adoption_id or entry['version'] != version:
            raise ValueError('采用记录已变化，请刷新版本管理')
        blocker = switch_blocker(db, agent)
        if blocker:
            raise ValueError(blocker)
        previous = entry['previous']
        if store.versions.load(previous, db).get('agent_id') != agent:
            raise ValueError('回滚版本不属于当前 Agent')
        changed = db.execute('UPDATE adopted_versions SET version=? WHERE domain=? AND version=?',
                             (previous, agent, version))
        if changed.rowcount != 1:
            raise ValueError('当前采用版本已变化')
        db.execute("""INSERT INTO version_adoptions(agent_id,previous,version,run_id,created,reverts)
                      VALUES(?,?,?,?,?,?)""", (agent, version, previous, entry['run_id'], now(), adoption_id))
        return {'version': previous}
