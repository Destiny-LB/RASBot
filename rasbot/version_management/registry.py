"""Content-addressed Harness snapshots. The database publishes complete directories."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from rasbot.source_package import hashes, materialize, safe_path


def version_id(body, parent):
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256((str(parent) + raw).encode()).hexdigest()[:20]


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf8', newline='')


def validate_improvements(items):
    if not isinstance(items, list) or not items:
        raise ValueError('请交付非空的 improvements 改进摘要')
    fields = ('title', 'before', 'after')
    for item in items:
        if not isinstance(item, dict) or not all(
                isinstance(item.get(k), str) and item[k].strip() for k in fields):
            raise ValueError('每项改进需要 title、before 和 after')
    return [{key: item[key] for key in fields} for item in items]


def checked_file(directory, name):
    path = directory / name
    if not safe_path(name) or path.resolve() != path or not path.is_file():
        raise ValueError('版本文件缺失或路径异常：' + name)
    return path


def read_body(root, row):
    body = json.loads(row['body'])
    identity = row['id']
    directory = root / identity
    manifest = json.loads(checked_file(directory, 'manifest.json').read_bytes())
    if manifest != dict(id=identity, parent=row['parent'], created=row['created'], **body):
        raise ValueError('版本清单校验失败：' + identity)
    if 'file_hashes' in body:
        expected = body.pop('file_hashes')
        files = {name: checked_file(directory / 'source', name).read_bytes().decode('utf8')
                 for name in expected}
        if hashes(files) != expected:
            raise ValueError('版本源码校验失败：' + identity)
        body['execution_files'] = files
    if version_id(body, row['parent']) != identity:
        raise ValueError('版本标识校验失败：' + identity)
    return body


class Registry:
    def __init__(self, store):
        self.store = store
        self.root = store.root / 'versions'
        if self.root.resolve() != self.root:
            raise ValueError('版本目录指向了其他位置')
        self.root.mkdir(exist_ok=True)
        self._baseline_stamps = {}

    def load(self, identity, db=None):
        if db is None:
            with self.store.connect() as connection:
                return self.load(identity, connection)
        row = db.execute('SELECT * FROM versions WHERE id=?', (identity,)).fetchone()
        if not row:
            raise ValueError('Unknown Harness version')
        return read_body(self.root, row)

    def executable(self, identity, adapter, db=None):
        if not isinstance(identity, str) or not identity:
            raise ValueError('请选择有效的版本')
        body = self.load(identity, db)
        if body.get('agent_id') != adapter.id or not body.get('execution_files'):
            raise ValueError('版本不属于当前 Agent 或缺少执行文件')
        adapter.validate_execution(body['execution_files'])
        return body

    def baseline_choices(self, adapters):
        """Cache only the picker check. Starting a run always verifies the complete snapshot."""
        choices = {agent: [] for agent in adapters}
        with self.store.connect() as db:
            for row in db.execute('SELECT * FROM versions ORDER BY created DESC, id DESC'):
                identity = row['id']
                directory = self.root / identity
                try:
                    body = json.loads(row['body'])
                    agent = body.get('agent_id')
                    if agent not in adapters:
                        continue
                    names = body.get('file_hashes', {})
                    if not all(safe_path(name) for name in names):
                        continue
                    paths = [directory / 'manifest.json', *(directory / 'source' / name for name in names)]
                    stamps = tuple((s.st_mtime_ns, s.st_size, s.st_ino, s.st_mode)
                                   for s in (path.lstat() for path in paths))
                    key = (row['body'], row['parent'], row['created'], stamps)
                    if self._baseline_stamps.get(identity) != key:
                        self.executable(identity, adapters[agent], db)
                        self._baseline_stamps[identity] = key
                    choices[agent].append(identity)
                except (ValueError, OSError):
                    self._baseline_stamps.pop(identity, None)
        return choices

    def publish(self, identity, parent, body, created, goal, improvements):
        if version_id(body, parent) != identity:
            raise ValueError('版本标识与源码不匹配：' + identity)
        index = body.copy()
        destination = self.root / identity
        with TemporaryDirectory(dir=self.root) as tmp:
            stage = Path(tmp) / 'snapshot'
            stage.mkdir()
            if 'execution_files' in index:
                files = index.pop('execution_files')
                index['file_hashes'] = materialize(stage / 'source', files)
            manifest = dict(id=identity, parent=parent, created=created, **index)
            write_json(stage / 'manifest.json', manifest)
            if parent is not None:
                write_json(stage / 'improvements.json', dict(goal=goal, improvements=improvements))
            if destination.exists():
                # Only reachable for a publication interrupted before SQLite committed.
                old = json.loads(checked_file(destination, 'manifest.json').read_bytes())
                if old.get('id') != identity:
                    raise ValueError('版本目录已被占用')
                destination.rename(Path(tmp) / 'uncommitted')
            stage.rename(destination)
        return json.dumps(index, ensure_ascii=False, sort_keys=True)

    def register(self, db, body, parent=None, *, goal='', improvements=None):
        from rasbot.core import now
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        identity = version_id(body, parent)
        if db.execute('SELECT 1 FROM versions WHERE id=?', (identity,)).fetchone():
            self.load(identity, db)
            return identity
        if parent:
            row = db.execute("SELECT json_extract(body,'$.agent_id') FROM versions WHERE id=?", (parent,)).fetchone()
            if not row or ('agent_id' in body and row[0] != body['agent_id']):
                raise ValueError('Unknown parent version or different Agent')
        created = now()
        index = self.publish(identity, parent, body, created, goal, improvements or [])
        db.execute('INSERT INTO versions VALUES(?,?,?,?)', (identity, parent, index, created))
        return identity

    def source_paths(self, version):
        paths, seen = set(), set()
        with self.store.connect() as db:
            while version is not None:
                if version in seen:
                    raise ValueError('Cyclic execution version ancestry')
                seen.add(version)
                row = db.execute('SELECT parent,body FROM versions WHERE id=?', (version,)).fetchone()
                if not row:
                    raise ValueError('Missing execution version ancestor: ' + version)
                names = json.loads(row['body']).get('file_hashes', {})
                if not isinstance(names, dict) or not all(safe_path(name) for name in names):
                    raise ValueError('Invalid execution version source paths')
                paths.update(names)
                version = row['parent']
        return paths
