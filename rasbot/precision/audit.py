"""Read-only audit of platform versions, task evidence and evolution decisions."""
import argparse
import hashlib
import json
import os
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path

import rasbot
from rasbot.task_management.analysis import analyze_task
from rasbot.core import read_task
from rasbot.version_management.registry import read_body


def package_sources(directory):
    for path in sorted(directory.iterdir()):
        info = path.lstat()
        # Junctions on Windows can have directory mode even when inspected with lstat.
        if os.name == 'nt' and info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT:
            continue
        if stat.S_ISREG(info.st_mode) and path.match('*.py'):
            yield path
        elif stat.S_ISDIR(info.st_mode) and (path / '__init__.py').is_file():
            yield from package_sources(path)


def audit_task(task, run_root, artifacts):
    """Analyze a task using the same inputs and digests that the audit exports."""
    result = task['result']
    workspace = Path(result['workspace']) if result.get('workspace') else None
    if workspace and (workspace.parent != run_root / 'workspace' or workspace.resolve() != workspace):
        workspace = None
    report = analyze_task(task, run_root=run_root)
    evidence = report['evidence']
    hashes = evidence.get('input_hashes', {})
    inputs = {'suite': workspace / '01_generate/submission/test_suite.json' if workspace else None,
              'atk_input': workspace / '02_atk_run/atk_input/test_suite.atk.json' if workspace else None}
    source = evidence['input_source']
    issue = None
    if source == 'task_evidence':
        inputs['atk_input'] = run_root / 'evidence/executed-suite.json' if hashes.get('atk_input') else None
        issue = '；'.join(evidence['generation_integrity']['issues']) or None
    artifacts.mkdir(parents=True)
    integrity = {}
    for name, path in inputs.items():
        present = path is not None and path.resolve() == path and path.is_file()
        expected = hashes.get(name)
        actual = None
        if present:
            raw = path.read_bytes()
            (artifacts / (name + '.json')).write_bytes(raw)
            actual = hashlib.sha256(raw).hexdigest()
        integrity[name] = {'present_in_data_root': present, 'recorded_sha256': expected,
                           'sha256': actual, 'matches_recorded_hash': actual == expected if expected else None}
    report.update(slug=task['slug'], harness=task['version'], integrity=integrity,
                  input_source=source, archive_issue=issue)
    return report


def digest_status(item):
    if not item['present_in_data_root']:
        return '文件缺失或路径无效'
    if item['matches_recorded_hash'] is None:
        return '未记录摘要'
    return '一致' if item['matches_recorded_hash'] else '不一致'


def audit(data, output):
    data, output = Path(data).resolve(), Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    source = Path(rasbot.__file__).resolve().parent
    snapshot = output / 'source'
    snapshot.mkdir()
    hashes = {}
    # Exact code snapshot excludes configuration, runtime logs and credentials.
    for file in package_sources(source):
        raw = file.read_bytes()
        relative = file.relative_to(source)
        target = snapshot / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        hashes[relative.as_posix()] = hashlib.sha256(raw).hexdigest()
    report = {'created': datetime.now(timezone.utc).isoformat(), 'mode': 'read-only',
              'source_sha256': hashes, 'tasks': [], 'versions': [], 'evolution': [],
              'limits': ['No hardware execution', 'No decision or historical score changes',
                         'Runtime environment is not fully frozen']}
    c = sqlite3.connect((data / 'rasbot.db').as_uri() + '?mode=ro', uri=True)
    c.row_factory = sqlite3.Row
    try:
        c.execute('BEGIN')
        for row in c.execute('SELECT * FROM versions'):
            version = dict(row)
            try:
                body = read_body(data / 'versions', row)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                version.update(body=None, source_error=str(exc))
            else:
                version['body'] = json.dumps(body, ensure_ascii=False, sort_keys=True)
            report['versions'].append(version)
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        report['missing_tables'] = sorted({'version_evaluations', 'version_adoptions', 'adopted_versions', 'evolution_runs'} - tables)
        if 'version_evaluations' in tables:
            report['version_evaluations'] = [dict(r) for r in c.execute('SELECT * FROM version_evaluations ORDER BY created')]
        if 'version_adoptions' in tables:
            report['version_adoptions'] = [dict(r) for r in c.execute('SELECT * FROM version_adoptions ORDER BY seq')]
        if 'adopted_versions' in tables: report['adopted_versions'] = [dict(r) for r in c.execute('SELECT * FROM adopted_versions')]
        if 'evolution_runs' in tables:
            for r in c.execute('SELECT body FROM evolution_runs'):
                run = json.loads(r[0])
                report['evolution'].append({k:run[k] for k in ('id','state','baseline','candidate','decision','reason','scores','evaluator_id') if k in run})
        for row in c.execute("SELECT id FROM tasks WHERE state='task_succeeded' AND domain='precision'"):
            task = read_task(c, row['id'])
            run_root = data / 'runs' / task['id']
            artifacts = output / 'artifacts' / task['id']
            report['tasks'].append(audit_task(task, run_root, artifacts))
    finally:
        c.close()
    (output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    lines = ['# 离线审计：版本快照与任务诊断', '', '本报告不修改历史分数，不触发采用。', '']
    if report['missing_tables']:
        lines += ['审计数据不完整，缺少数据表 ' + '、'.join(report['missing_tables']), '']
    lines += ['## 版本校验', '']
    for version in report['versions']:
        status = '校验失败 · ' + version['source_error'] if 'source_error' in version else '校验通过'
        lines.append(f"- `{version['id']}`　{status}")
    lines += ['', '## 任务证据', '', '|任务|Harness|用例摘要|ATK 输入摘要|证据异常|', '|---|---|---|---|---|']
    for t in report['tasks']:
        issues = '；'.join(t['evidence']['generation_integrity']['issues']).replace('|', '｜') or '—'
        lines.append(f"|{t['slug']} / {t['task_id'][:8]}|{t['harness']}|"
                     f"{digest_status(t['integrity']['suite'])}|{digest_status(t['integrity']['atk_input'])}|{issues}|")
    (output / 'report.md').write_text('\n'.join(lines), encoding='utf-8')
    return report


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--data', default='.rasbot')
    parser.add_argument('--output', required=True)
    args=parser.parse_args()
    r=audit(args.data,args.output)
    print(f"Offline audit saved: {args.output}; tasks={len(r['tasks'])}")
