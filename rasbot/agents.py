"""Agent registry and domain adapters. Task storage identifies agents by domain."""
from .evaluation_policy import QUALITY_POLICY
from .precision_package import CORE, AUXILIARY
from .precision_bench import POLICY as BENCHMARK_POLICY
import json
import re
import subprocess
from pathlib import Path

from .precision_workflow import PrecisionWorkflows, create_workflow
from . import native_precision

class PrecisionAgent:
    trial_protocol = native_precision
    workflow_driver = PrecisionWorkflows
    id = 'precision'
    name = '精度测试 Agent'
    available = True
    execution = True
    evolution = True
    file_evolution = True
    execution_scope = 'precision-generation-toolchain'
    task_label = '算子任务'
    harness_id = 'precision-generation'
    evaluator_id = BENCHMARK_POLICY
    evolution_goal = '提高用例检错能力、精度报告一致性与用例效率'
    def __init__(self, repo): self.repo = repo

    @staticmethod
    def environment_service(runtime, engine):
        from .environment import Environment
        return Environment(runtime, engine)


    def initial_version(self, runtime):
        with runtime.store.connect() as c:
            first = c.execute("""SELECT id FROM versions WHERE parent IS NULL
                                 AND json_extract(body,'$.agent_id')='precision'
                                 AND json_type(body,'$.execution_files')='object'
                                 ORDER BY created,id LIMIT 1""").fetchone()
        if first:
            return first[0]
        body = dict(name='baseline', agent_id='precision')
        if (runtime.repo / '.git').exists():
            from .precision_package import SCOPE, editable
            names = subprocess.check_output(["git", "-C", str(runtime.repo), "ls-files", "-co",
                                             "--exclude-standard", "--deduplicate", "-z",
                                             "--", "scripts", "openskill", "docs", "prompts", "tests"])
            files = {}
            for name in names.decode().split("\0"):
                if editable(name):
                    path = runtime.repo / name
                    if path.is_symlink():
                        raise ValueError("Unsupported execution source link: " + name)
                    if path.is_file():
                        files[name] = path.read_bytes().decode('utf8')
            return runtime.store.version(dict(body, execution_scope=SCOPE, execution_files=files))
        return None  # No saved snapshot or source checkout is available.

    def create_task(self, runtime, slug, version, *, workflow, request_id, workflow_model=None, flexible_cases=False, evolution_trial=False, experiment_id=None):
        if workflow is False:
            raise ValueError('精度任务必须执行端到端流程')
        from .hardware import require_config
        require_config(runtime.store)
        if evolution_trial and not (version and experiment_id and workflow_model):
            raise ValueError('精度试验必须绑定演进轮次、执行版本和模型')
        if not evolution_trial and version is not None:
            raise ValueError('普通任务自动选择当前采用版本')
        chosen, body = runtime.resolve_task(self, slug, version)
        if not evolution_trial and 'execution_files' not in body:
            raise ValueError('普通任务需要包含执行文件快照的 Harness')
        return create_workflow(runtime.store, self.id, slug, chosen, request_id=request_id,
                                    workflow_model=workflow_model, flexible_cases=flexible_cases,
                                    evolution_trial=evolution_trial, experiment_id=experiment_id)

    def snapshot_execution(self):
        from .precision_package import snapshot
        return snapshot(self.repo)
    def validate_execution(self, files):
        from .precision_package import validate_files
        return validate_files(files)
    def apply_execution_changes(self, parent, changes):
        from .precision_package import apply_changes
        return apply_changes(parent, changes)
    def bind_development_parent(self, dev, files):
        from .execution_package import hashes
        dev['parent_file_hashes'] = hashes(files)
    def prepare_development(self, runtime, source, root, body):
        from .precision_development import prepare
        return prepare(self, runtime, source, root, body)
    def development_prompt(self, dev, proposal):
        from .precision_development import prompt
        return prompt(dev, proposal)
    def development_asset_changes(self, dev):
        from .precision_development import changes
        return changes(dev)
    def collect_development(self, dev):
        from .precision_development import collect
        return collect(dev['package'], dev['original_files'], dev.get('reference_files'))
    def observe_development(self, dev):
        from .precision_development import observe
        return observe(dev)
    def check_development(self, runtime, dev, seconds):
        from .development_checks import check
        return check(runtime, self.id, dev, seconds)
    def catalog(self):
        directory = self.repo / 'tasks'
        return sorted(p.name for p in directory.iterdir() if p.is_dir()) if directory.is_dir() else []
    def title(self, key):
        return key
    def eligible(self, key):
        return (Path(key).name == key and key not in ('.', '..') and
                (self.repo / 'tasks' / key).is_dir())
    def holdout_key(self, anchor, key):
        family = anchor.split('-aclnn')[0]
        return (not key.startswith(family + '-aclnn'), key)
    def assets(self, keys):
        for folder in ['scripts', 'openskill', 'prompts', 'docs'] + ['tasks/' + s for s in keys]:
            for file in sorted((self.repo / folder).rglob('*')):
                if file.is_file() and '__pycache__' not in file.parts: yield file
        yield Path(__file__).with_name('agent_runtime.py')
        yield Path(__file__).with_name('precision_development.py')
        yield Path(__file__).with_name('precision_package.py')
        yield Path(__file__).with_name('precision_warnings.py')
    def evaluate(self, task):
        from .evidence import generation_integrity
        integrity = generation_integrity(task['result'])
        intact = integrity['status'] != 'invalid'
        return {'passed': intact and task['state'] == 'task_succeeded' and task['result'].get('validation', {}).get('passed') is True,
                'comparable': intact and task['state'] in ('task_succeeded', 'validation_failed'),
                'toolchain_required':task['result'].get('agent_manifest',{}).get('execution_scope')=='precision-generation-toolchain',
                'toolchain_contract':task['result'].get('validation',{}).get('toolchain_contract'), 'artifact_integrity': integrity}
    def policy(self):
        return {'version': self.evaluator_id,
                'promotion': 'paired end-to-end reliability on independent operators',
                'diagnostic_policy': QUALITY_POLICY, 'promotion_policy':BENCHMARK_POLICY,
                'scope': 'generation, ATK hardware results and analysis report'}
    proposal_constraints = (
        'Improve the versioned files of the full native precision workflow: generate and validate '
        'the suite, execute every submitted case on ATK, and report the measured comparisons. '
        'Preserve frozen task templates, the shared case limit, independent validators, '
        'the public verify_schema.validate_atk_structure(data) interface and core script CLI arguments. '
        'Base hardware conclusions on actual receipts and reports. '
        'Editable core files (must retain): ' + ', '.join(sorted(CORE)) + '. '
        'Auxiliary paths and allowed extensions: ' +
        json.dumps({path: sorted(exts) for path, exts in AUXILIARY.items()}, sort_keys=True) + '. '
        'Keep other paths, hardware restrictions and independent evaluation fixed. ')
    def prepare(self, runtime, task, target):
        with runtime.store.connect() as c:
            version = json.loads(c.execute('SELECT body FROM versions WHERE id=?', (task['version'],)).fetchone()[0])
        from .precision_toolchain import prepare
        workspace, preparation = prepare(runtime, task['slug'], target, version['execution_files'])
        return 'prepared', {'workspace': workspace, 'preparation_evidence': preparation,
            'next': 'Validate the generated artifacts in this development workspace'}
    def bundle(self, runtime, identity, client=None):
        from .agent_runtime import bundle
        result = bundle(runtime, identity, client)
        result['agent_id'] = self.id
        result['execution_harness'] = self.harness_id
        (Path(result['attempt']) / 'manifest.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        return result
    def validate(self, runtime, manifest):
        from .agent_runtime import validate
        return validate(runtime, manifest)

class DemoAgent:
    id = 'demo'
    name = '平台流程演示'
    available = True
    execution = False
    evolution = False
    task_label = '演示任务'
    harness_id = 'demo'
    evaluator_id = None
    evolution_goal = None
    def catalog(self): return []
    def title(self, key): return '流程演示 · ' + key
    def prepare(self, runtime, task, target):
        evidence = {'synthetic': True, 'note': 'Platform lifecycle demonstration; no reliability verdict'}
        (target / 'evidence.json').write_text(json.dumps(evidence), encoding='utf-8')
        return 'task_succeeded', evidence

class AgentRegistry:
    def __init__(self, agents):
        self.adapters = {}
        for agent in agents: self.register(agent)
    def register(self, agent):
        if not re.fullmatch(r'[a-z][a-z0-9_-]*', agent.id): raise ValueError('Invalid Agent identifier')
        if agent.id in self.adapters: raise ValueError('Agent already registered')
        self.adapters[agent.id] = agent
    def get(self, identity):
        agent = self.adapters.get(identity)
        if not agent or not agent.available: raise ValueError('Agent is not connected: ' + str(identity))
        return agent
    def public(self):
        result = [{k: getattr(a, k) for k in ('id','name','available','execution','evolution','task_label','harness_id','evaluator_id','evolution_goal')}
                  for a in self.adapters.values()]
        for item in result:
            if item['id']=='precision':
                from .precision_package import SCOPE,CORE,AUXILIARY
                item['evolution_scope']={'id':SCOPE,'core_files':sorted(CORE),
                    'auxiliary':{k:sorted(v) for k,v in AUXILIARY.items()}}
        result += [{'id': 'sdc', 'name': 'SDC 检测 Agent', 'available': False, 'execution': False, 'evolution': False},
                   {'id': 'resilience', 'name': '弹性容错 Agent', 'available': False, 'execution': False, 'evolution': False}]
        return [a for a in result if a['available'] or a['id'] not in self.adapters]

def bundle(runtime, task_id, client=None):
    return runtime.registry.get(runtime.store.get(task_id)['domain']).bundle(runtime, task_id, client)

def validate(runtime, manifest):
    return runtime.registry.get(manifest['agent_id']).validate(runtime, manifest)
