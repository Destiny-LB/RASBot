"""Lossless task records and pointers to all persisted local evidence."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path


def build(task, root, store_root):
    root.mkdir(parents=True, exist_ok=True)
    record = root / 'task-record.json'
    record.write_text(json.dumps(task, ensure_ascii=False, indent=2), encoding='utf8')
    paths = {str(record.resolve())}
    def visit(value):
        if isinstance(value, dict):
            for item in value.values(): visit(item)
        elif isinstance(value, list):
            for item in value: visit(item)
        elif isinstance(value, str) and len(value) < 32768:
            try:
                p = Path(value)
                if p.is_absolute(): paths.add(str(p))
            except (ValueError, OSError): pass
    visit(task)
    sid = task.get('result', {}).get('session_id')
    journals = []
    if sid:
        for database in Path(store_root).glob('*-sessions.db'):
            try:
                with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
                    rows = db.execute('SELECT seq,kind,body,received_ms FROM updates WHERE session=? ORDER BY seq', (sid,)).fetchall()
                if rows:
                    out = root / (database.stem + '-raw-events.json')
                    out.write_text(json.dumps([dict(seq=n,kind=k,body=json.loads(b),received_ms=t) for n,k,b,t in rows], ensure_ascii=False, indent=2), encoding='utf8')
                    paths.add(str(out.resolve())); journals.append(str(out.resolve()))
            except (sqlite3.Error, OSError, ValueError) as error:
                journals.append({'source':str(database),'error':str(error)})
    entries = {}
    for name in sorted(paths):
        path = Path(name)
        try:
            entries[name] = {'path':name,'status':'available' if path.exists() else 'missing', 'kind':'directory' if path.is_dir() else 'file'}
        except (OSError, ValueError) as error:
            entries[name] = {'path':name,'status':'unreadable','error':str(error)}
    index = root / 'index.json'
    index.write_text(json.dumps({'task_id':task['id'],'record':str(record.resolve()),'session_id':sid,
        'raw_session_records':journals,'session_records_status':'available' if any(isinstance(j,str) for j in journals) else 'not_recorded_or_unavailable',
        'artifacts':list(entries.values()),'scope':'Referenced file and directory entry points; directories are explored on demand. Absent engine data cannot be reconstructed.'},ensure_ascii=False,indent=2),encoding='utf8')
    return {'task_id':task['id'],'slug':task['slug'],'version':task['version'],'state':task['state'],'evidence_index':str(index.resolve())}
