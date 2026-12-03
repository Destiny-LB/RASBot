"""Offline baseline snapshot + shadow audit. Reads SQLite without mutating scores."""
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path

import rasbot
from rasbot.task_management.analysis import analyze_task
from rasbot.core import read_task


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


def audit_task(task, run_root, evaluation, artifacts):
    """Analyze a task using the same inputs and digests that the audit exports."""
    result = task['result']
    workspace = Path(result['workspace']) if result.get('workspace') else None
    if workspace and (workspace.parent != run_root / 'workspace' or workspace.resolve() != workspace):
        workspace = None
        result.pop('workspace')
    inputs = {'suite': workspace / '01_generate/submission/test_suite.json' if workspace else None,
              'atk_input': workspace / '02_atk_run/atk_input/test_suite.atk.json' if workspace else None}
    validation = {}
    if evaluation is not None:
        executed = run_root / 'evaluation/executed-suite.json'
        bound = workspace is not None and Path(evaluation.get('workspace') or '') == workspace
        verified = Path(evaluation.get('verified_input') or '')
        inputs['atk_input'] = None
        if bound:
            validation = evaluation.get('validation') or {}
            if verified == executed and executed.resolve() == executed:
                inputs['atk_input'] = executed
                result.update(verified_input=str(executed), validation=validation,
                              agent_manifest=evaluation.get('agent_manifest', {}))
    report = analyze_task(task)
    artifacts.mkdir(parents=True)
    integrity = {}
    for name, path in inputs.items():
        present = path is not None and path.resolve() == path and path.is_file()
        expected = validation.get(name + '_sha256')
        actual = None
        if present:
            raw = path.read_bytes()
            (artifacts / (name + '.json')).write_bytes(raw)
            actual = hashlib.sha256(raw).hexdigest()
        integrity[name] = {'present_in_data_root': present, 'recorded_sha256': expected,
                           'sha256': actual, 'matches_recorded_hash': actual == expected if expected else None}
    if workspace:
        ledger = workspace / '01_generate/report/trigger_coverage.json'
        if ledger.resolve() == ledger and ledger.is_file():
            shutil.copyfile(ledger, artifacts / 'trigger_coverage.json')
    report.update(slug=task['slug'], harness=task['version'], integrity=integrity,
                  input_source='paired_evaluation' if evaluation is not None else 'workspace')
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
    report = {'created': datetime.now(timezone.utc).isoformat(), 'mode': 'shadow-only',
              'source_sha256': hashes, 'tasks': [], 'versions': [], 'evolution': [],
              'limits': ['No hardware execution', 'No promotion or historical score changes',
                         'No proof of numerical coverage; runtime environment is not fully frozen']}
    c = sqlite3.connect((data / 'rasbot.db').as_uri() + '?mode=ro', uri=True)
    c.row_factory = sqlite3.Row
    try:
        c.execute('BEGIN')
        report['versions'] = [dict(r) for r in c.execute('SELECT * FROM versions')]
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'champions' in tables: report['champions'] = [dict(r) for r in c.execute('SELECT * FROM champions')]
        evaluations = {}
        if 'evolution_runs' in tables:
            for r in c.execute('SELECT body FROM evolution_runs'):
                run = json.loads(r[0])
                for trial in run.get('trials', []):
                    if isinstance(trial.get('evaluation_result'), dict):
                        evaluations[trial['task_id']] = trial['evaluation_result']
                report['evolution'].append({k:run[k] for k in ('id','state','baseline','candidate','decision','reason','scores','evaluator_id') if k in run})
        for row in c.execute("SELECT id FROM tasks WHERE state='task_succeeded' AND domain='precision'"):
            task = read_task(c, row['id'])
            run_root = data / 'runs' / task['id']
            artifacts = output / 'artifacts' / task['id']
            report['tasks'].append(audit_task(task, run_root, evaluations.get(task['id']), artifacts))
    finally:
        c.close()
    (output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    lines = ['# 离线审计：版本快照与任务诊断', '', '本报告不修改历史分数，不触发晋升。', '',
             '|任务|Harness|规则数|重复规格数|引用问题数|用例摘要|ATK 输入摘要|','|---|---|---:|---:|---:|---|---|']
    for t in report['tasks']:
        d=t.get('input_diversity',{});q=t['quality']
        lines.append(f"|{t['slug']} / {t['task_id'][:8]}|{t['harness']}|{d.get('case_count','N/A')}|{d.get('duplicate_excess','N/A')}|{q.get('issue_count','N/A')}|{digest_status(t['integrity']['suite'])}|{digest_status(t['integrity']['atk_input'])}|")
    lines += ['', '限制：规格差异不等于有效覆盖；引用一致不等于意图正确；没有硬件缺陷检出证据。']
    (output / 'report.md').write_text('\n'.join(lines), encoding='utf-8')
    return report


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--data', default='.rasbot')
    parser.add_argument('--output', required=True)
    args=parser.parse_args()
    r=audit(args.data,args.output)
    print(f"Shadow audit saved: {args.output}; tasks={len(r['tasks'])}")
