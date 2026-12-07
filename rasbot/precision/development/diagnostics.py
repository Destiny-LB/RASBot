"""Diagnose concrete generation metrics and evidence integrity without aggregate scores."""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from datetime import datetime
from ..execution.evidence import generation_integrity
from .command_timeouts import DIAGNOSTIC_TIMEOUT

from ..evaluation_policy import EVALUATOR_ID
METRICS = ('valid_rules', 'risk_coverage', 'deliverables', 'evidence_consistency', 'diversity')
GENERATION_DELIVERABLES = (
    '01_generate/submission/test_suite.json',
    '01_generate/report/constraints.md',
    '01_generate/report/test_rule_design.md',
    '01_generate/report/trigger_coverage.json',
    '02_atk_run/atk_input/test_suite.atk.json',
    '01_generate/report/trigger_library.md',
)

PROBE = '''import sys,json,importlib.util
from pathlib import Path
sys.path.insert(0,sys.argv[1])
spec=importlib.util.spec_from_file_location('trusted_prepare',Path(sys.argv[1])/'prepare_atk_submission.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
w=Path(sys.argv[2]);rules=json.loads((w/'01_generate/submission/test_suite.json').read_text(encoding='utf-8'))
config=m._load_task_config(w/'02_atk_run/atk_run_config.json')
if not isinstance(rules,list) or any(not isinstance(x,dict) for x in rules):raise ValueError('Invalid suite')
valid,skipped,logs,warnings=m.prepare_and_verify(rules,config)
print(json.dumps({'valid':len(valid),'skipped':len(skipped),'examples':skipped[:10]}))
'''


def diagnose(task, repo=None, dependencies=None):
    metrics = dict.fromkeys(METRICS)
    diagnostics, artifact_hashes = [], {}
    result = task.get('result', {})
    root = Path(result['workspace']).resolve() if result.get('workspace') else None
    def read(relative):
        if root is None: return None
        p = root / relative
        try:
            if relative == "02_atk_run/atk_input/test_suite.atk.json" and result.get("verified_input"):
                p = Path(result["verified_input"])
                if p.resolve() != root.parent.parent / "evaluation/executed-suite.json":
                    return None
            elif not p.resolve().is_relative_to(root):
                diagnostics.append({'code':'outside_workspace','path':relative});return None
            raw = p.read_bytes()
            artifact_hashes[relative] = hashlib.sha256(raw).hexdigest()
            return raw
        except OSError: return None
    raws = {p: read(p) for p in GENERATION_DELIVERABLES}
    metrics['deliverables'] = sum(bool(v and v.strip()) for v in raws.values()) / len(GENERATION_DELIVERABLES)
    for p, raw in raws.items():
        if not raw: diagnostics.append({'code':'missing_deliverable','path':p})
    def parsed(raw):
        try: return json.loads(raw) if raw else None
        except (ValueError, UnicodeError): return None
    suite = parsed(raws['01_generate/submission/test_suite.json'])
    ledger = parsed(raws['01_generate/report/trigger_coverage.json'])
    from .risk_profile import evaluate as risk_evaluate, consistency, diversity
    risk=risk_evaluate(task.get('slug',''),suite)
    metrics.update(diversity=diversity(suite),risk_coverage=risk['score'],
                   evidence_consistency=consistency(suite,ledger))
    if not isinstance(suite,list) or not suite:metrics['valid_rules']=0.0
    if repo and isinstance(suite,list) and suite:
        try:
            env = dict(os.environ, PYTHONUTF8='1')
            if dependencies and Path(dependencies).is_dir(): env['PYTHONPATH']=str(dependencies)
            scripts=Path(repo)/'scripts'
            evaluator_hashes={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in scripts.glob('*.py')}
            check=subprocess.run([sys.executable,'-B','-X','utf8','-c',PROBE,str(scripts),str(root)],
                                 capture_output=True,text=True,encoding='utf-8',timeout=DIAGNOSTIC_TIMEOUT,env=env)
            if check.returncode: raise ValueError('Canonical materialization probe failed')
            evidence=json.loads(check.stdout)
            if evaluator_hashes!={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in scripts.glob('*.py')}:
                raise ValueError('Evaluator changed during probe')
            if any(read(p)!=raw for p,raw in raws.items()): raise ValueError('Artifacts changed during probe')
            metrics['valid_rules']=evidence['valid']/len(suite)
            diagnostics.append({'code':'canonical_rule_check',**evidence,'submitted':len(suite)})
        except (OSError,ValueError,subprocess.TimeoutExpired) as error:
            metrics['valid_rules']=None;diagnostics.append({'code':'measurement_error','reason':str(error)[:300]})
    integrity=generation_integrity(result)
    issues = list(integrity['issues'])
    eligible=False if issues else None
    manifest=result.get('agent_manifest',{})
    if not issues and root and manifest.get('protected') is not None:
        from ..package import protected_digest
        try:
            if protected_digest(root)!=manifest['protected']: issues.append('protected_asset_change')
            eligible=False if issues else True
        except (OSError,KeyError): eligible=None
    if task['state'] not in ('task_succeeded','validation_failed'): eligible=None
    events=task.get('events',[])
    starts=[e['created'] for e in events if e['kind']=='state.engine_running']
    ends=[e['created'] for e in events if e['kind']=='state.'+task['state']]
    seconds=max(0,(datetime.fromisoformat(ends[-1])-datetime.fromisoformat(starts[0])).total_seconds()) if starts and ends else None
    quality = {'metrics': metrics, 'measurement_coverage': {
        k: 'measured' if v is not None else 'not_measured' for k, v in metrics.items()}}
    if risk.get('status') == 'partially_measured':
        quality['measurement_coverage']['risk_coverage'] = 'partially_measured'
    return {'evaluator_version':EVALUATOR_ID,'risk_evidence':risk,'mode':'diagnostic','promotion_eligible':False,
            'validity':{'eligible':eligible,'issues':issues,'scope':'current local integrity; historical execution isolation not proven'},
            'quality':quality,'cost':{'duration_seconds':seconds,'model_cost':None},
            'diagnostics':diagnostics,'artifact_sha256':artifact_hashes,
            'evaluator_sha256':locals().get('evaluator_hashes',{}),
            'limits':['Risk coverage uses fixed input-design probes, not sampled hardware coverage.',
                      'Rule validity means canonical materializability, not exhaustive numerical constraints.',
                      'Deliverable presence is not document quality. No hardware effect evaluated.']}
