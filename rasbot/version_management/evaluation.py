"""Immutable evaluations shared by the version registry and development history."""
import hashlib
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

from rasbot.core import now
from .registry import checked_file


def outcome_locked(db, run):
    """Allow late session updates without changing the recorded outcome or its inputs."""
    row = db.execute("""SELECT body FROM evolution_runs WHERE id=? AND (
                        json_extract(body,'$.archive_fingerprint') IS NOT NULL OR
                        EXISTS (SELECT 1 FROM version_evaluations WHERE run_id=evolution_runs.id))""",
                     (run['id'],)).fetchone()
    if not row:
        return False
    previous = json.loads(row['body'])
    locked = ('agent_id', 'baseline', 'candidate', 'state', 'decision', 'scores', 'reason',
              'evaluator_id', 'policy', 'assets', 'finished', 'archive_fingerprint', 'archive_error')
    if any(previous.get(k) != run.get(k) for k in locked):
        status = '已结束' if previous.get('archive_error') else '已归档'
        raise ValueError(f'该轮演进{status}，不能修改判定或评测依据')
    return True


_IDENTITY = ('agent_id', 'baseline', 'candidate', 'state', 'evaluator_id')


def _publish(registry, candidate, digest, raw, *, repair):
    directory = registry.root / candidate
    if directory.parent != registry.root or directory.resolve() != directory or not directory.is_dir():
        raise ValueError('候选版本目录异常')
    name = 'scorecard-' + digest + '.json'
    target = directory / name
    if target.is_symlink() or target.resolve() != target:
        raise ValueError('评测成绩单路径异常')
    exists = target.exists()
    if exists:
        info = checked_file(directory, name).stat()
        if info.st_nlink != 1:
            raise ValueError('评测成绩单存在额外的硬链接')
        if target.read_bytes() == raw:
            if info.st_mode & 0o222:
                target.chmod(0o444)
            return
        if not repair:
            raise ValueError('已有评测成绩单校验失败')
    with TemporaryDirectory(dir=directory) as tmp:
        draft = Path(tmp) / 'scorecard.json'
        draft.write_bytes(raw)
        # Windows cannot replace a read-only target. Never truncate the original in place.
        if exists:
            target.chmod(0o644)
        try:
            draft.replace(target)
        finally:
            if target.exists():
                target.chmod(0o444)
    if checked_file(directory, name).read_bytes() != raw:
        raise ValueError('评测成绩单写入校验失败')


def archive_evaluation(registry, db, run, *, repair=False):
    """Pin both the scorecard and its version binding before attempting any file I/O."""
    card = dict(run.get('decision') or run.get('scores') or {}, state=run['state'])
    card.setdefault('reason', run.get('reason', ''))
    raw = json.dumps(card, ensure_ascii=False, indent=2).encode('utf8')
    digest = hashlib.sha256(raw).hexdigest()
    binding = [run['id'], *(run.get(k) for k in _IDENTITY), run.get('finished'), digest]
    fingerprint = hashlib.sha256(json.dumps(binding).encode()).hexdigest()
    row = None
    if repair:
        row = db.execute('SELECT * FROM version_evaluations WHERE run_id=?', (run['id'],)).fetchone()
        if row and (row['scorecard'] != digest or any(row[k] != run.get(k) for k in _IDENTITY)
                    or (run.get('finished') and row['created'] != run['finished'])):
            raise ValueError('演进记录与归档成绩单不一致')
        if (not row or 'archive_fingerprint' in run) and run.get('archive_fingerprint') != fingerprint:
            raise ValueError('缺少可信的成绩单校验信息或演进结果已变化')
    else:
        run['archive_fingerprint'] = fingerprint
    _publish(registry, run['candidate'], digest, raw, repair=repair)
    if not row:
        inserted = db.execute("""INSERT INTO version_evaluations
                                 (run_id,agent_id,baseline,candidate,state,created,scorecard,evaluator_id)
                                 VALUES(?,?,?,?,?,?,?,?)""",
                              (run['id'], run['agent_id'], run['baseline'], run['candidate'], run['state'],
                               run.get('finished') or now(), digest, run.get('evaluator_id')))
        if not inserted.rowcount:
            raise ValueError('评测成绩单未写入归档索引')
    return digest


def finalize_evaluation(registry, db, run):
    """An archive failure must not roll back the terminal state or qualify this run."""
    db.execute('SAVEPOINT evaluation_archive')
    try:
        archive_evaluation(registry, db, run)
    except (OSError, ValueError, sqlite3.Error) as exc:
        db.execute('ROLLBACK TO evaluation_archive')
        run['archive_error'] = f'评测成绩单归档失败：{exc}'
    else:
        run.pop('archive_error', None)
    db.execute('RELEASE evaluation_archive')


def ensure_archive(registry, db, run):
    """Before removing the working copy, verify or restore the exact original result."""
    try:
        if not run.get('candidate'):
            if (run.get('archive_fingerprint') or run.get('scores') or run.get('decision')
                    or db.execute('SELECT 1 FROM version_evaluations WHERE run_id=?', (run['id'],)).fetchone()):
                raise ValueError('评测记录缺少候选版本')
            return
        archive_evaluation(registry, db, run, repair=True)
        read_archive(registry, db, run['id'])
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as exc:
        raise ValueError(f'无法确认或恢复评测成绩单，已保留演进记录：{exc}') from exc


def read_archive(registry, db, run_id):
    row = db.execute('SELECT * FROM version_evaluations WHERE run_id=?', (run_id,)).fetchone()
    if not row:
        raise ValueError('未找到评测成绩单')
    return _verified_card(registry, row)


def _verified_card(registry, row):
    path = checked_file(registry.root / row['candidate'], 'scorecard-' + row['scorecard'] + '.json')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != row['scorecard']:
        raise ValueError('评测成绩单校验失败')
    card = json.loads(raw)
    if card.get('state') != row['state']:
        raise ValueError('评测结论与归档记录不一致')
    return path, card


def scorecard(registry, db, run_id):
    return read_archive(registry, db, run_id)[1]


_QUALIFIED = """SELECT e.* FROM version_evaluations e JOIN versions v ON v.id=e.candidate
                WHERE e.state='succeeded' AND v.parent=e.baseline
                AND json_extract(v.body,'$.agent_id')=e.agent_id"""


def require_qualification(registry, db, agent, version, run_id):
    row = db.execute(_QUALIFIED + ' AND e.agent_id=? AND e.candidate=? AND e.run_id=?',
                     (agent, version, run_id)).fetchone()
    if not row:
        raise ValueError('该候选版本缺少有效的演进成功记录')
    _verified_card(registry, row)


def eligible_versions(registry, db, current):
    eligible = {}
    for row in db.execute(_QUALIFIED + ' ORDER BY e.created DESC, e.run_id DESC'):
        candidate = row['candidate']
        if candidate in eligible or candidate == current.get(row['agent_id']):
            continue
        try:
            _verified_card(registry, row)
        except (ValueError, OSError):
            continue
        eligible[candidate] = row
    return eligible
