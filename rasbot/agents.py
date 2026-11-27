"""Agent registry and domain adapters. Task storage identifies agents by domain."""
from .evaluation_policy import QUALITY_POLICY
from .precision_package import CORE, AUXILIARY
from .precision_bench import POLICY as BENCHMARK_POLICY
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

class PrecisionAgent:
    id = 'precision'
    name = '精度测试 Agent'
    available = True
    execution = True
    evolution = True
    file_evolution = True
    execution_scope = 'precision-generation-toolchain'
    task_label = '算子任务'
    description = '自动生成并校验用例，提交 ATK 真机测试，并根据结果生成精度报告。'
    harness_id = 'precision-generation'
    evaluator_id = BENCHMARK_POLICY
    evolution_goal = '提高用例检错能力、精度报告一致性与用例效率'
    def __init__(self, repo): self.repo = repo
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
        from .task_contract import adapt
        from .execution_package import hashes
        dev['parent_file_hashes'] = hashes({name: adapt(content) if name == 'openskill/01_generate_test_rules.md' else content for name, content in files.items()})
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
    prompt_generator = 'prompts/generate_prompt__repo_version_DS_aclnnName.py'

    def eligible(self, key):
        return (Path(key).name == key and key not in ('.', '..') and
                (self.repo / 'tasks' / key).is_dir() and
                ((self.repo / 'prompts' / (key + '.md')).is_file() or
                 (self.repo / self.prompt_generator).is_file()))
    def holdout_key(self, anchor, key):
        family = anchor.split('-aclnn')[0]
        return (not key.startswith(family + '-aclnn'), key)
    def task_prompt(self, key):
        if not self.eligible(key):
            raise ValueError(f'Missing PrecisionTesting task or prompt assets: {key}')
        path = self.repo / 'prompts' / (key + '.md')
        if path.is_file():
            return path.read_text(encoding='utf-8')
        result = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', self.prompt_generator, '--slug', key, '--dry-run'],
            cwd=self.repo, capture_output=True, text=True, encoding='utf-8', timeout=60,
        )
        if result.returncode or not result.stdout.strip():
            raise ValueError(f'Could not render prompt for {key}: {result.stderr.strip()}')
        return result.stdout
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
        return {'passed': intact and task['state'] == 'completed' and task['result'].get('validation', {}).get('passed') is True,
                'comparable': intact and task['state'] in ('completed', 'validation_failed'),
                'toolchain_required':task['result'].get('agent_manifest',{}).get('execution_scope')=='precision-generation-toolchain',
                'toolchain_contract':task['result'].get('validation',{}).get('toolchain_contract'), 'artifact_integrity': integrity}
    def policy(self):
        return {'version': self.evaluator_id,
                'promotion': 'paired end-to-end reliability on independent operators',
                'diagnostic_policy': QUALITY_POLICY, 'promotion_policy':BENCHMARK_POLICY,
                'scope': 'generation, ATK hardware results and analysis report'}
    proposal_constraints = (
        'Write execution instructions for the full native precision workflow: generate and validate '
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
        preparation=None
        if version.get('execution_scope')==self.execution_scope:
            from .precision_toolchain import prepare
            workspace,preparation=prepare(runtime,task['slug'],target,version['execution_files'])
        else:
            result = subprocess.run([sys.executable, '-X', 'utf8', str(self.repo / 'scripts/create_workspace.py'),
                '--source-dir', str(self.repo / 'tasks' / task['slug']), '--workspace-root', str(target)],
                capture_output=True, timeout=120, encoding='utf-8', errors='replace')
            (target / 'prepare.log').write_text(result.stdout + result.stderr, encoding='utf-8')
            if result.returncode: raise RuntimeError('Workspace preparation failed; inspect prepare.log')
            workspace=result.stdout.strip().splitlines()[-1]
        skills = {}
        for file in sorted((self.repo / 'openskill').glob('*.md')):
            content = version.get('execution_files', {}).get('openskill/' + file.name, file.read_text(encoding='utf-8'))
            skills[file.name] = {'sha256': hashlib.sha256(content.encode()).hexdigest(), 'content': content}
        (target / 'skills-snapshot.json').write_text(json.dumps(skills, ensure_ascii=False), encoding='utf-8')
        return 'prepared', {'workspace': workspace, 'preparation_evidence':preparation,
            'skills_snapshot': str(target / 'skills-snapshot.json'),
            'next': 'Validate the generated artifacts in this development workspace'}
    def bundle(self, runtime, identity):
        from .agent_runtime import bundle
        result = bundle(runtime, identity)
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
    description = '仅验证任务生命周期，不产生可靠性结论。'
    harness_id = 'demo'
    evaluator_id = None
    evolution_goal = None
    def catalog(self): return []
    def title(self, key): return '流程演示 · ' + key
    def prepare(self, runtime, task, target):
        evidence = {'synthetic': True, 'note': 'Platform lifecycle demonstration; no reliability verdict'}
        (target / 'evidence.json').write_text(json.dumps(evidence), encoding='utf-8')
        return 'completed', evidence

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
        result = [{k: getattr(a, k) for k in ('id','name','available','execution','evolution','task_label','description','harness_id','evaluator_id','evolution_goal')}
                  for a in self.adapters.values()]
        for item in result:
            if item['id']=='precision':
                from .precision_package import SCOPE,CORE,AUXILIARY
                item['evolution_scope']={'id':SCOPE,'core_files':sorted(CORE),
                    'auxiliary':{k:sorted(v) for k,v in AUXILIARY.items()}}
        result += [{'id': 'sdc', 'name': 'SDC 检测 Agent', 'available': False, 'execution': False, 'evolution': False,
                    'description': '静默故障检测 · 未接入'},
                   {'id': 'resilience', 'name': '弹性容错 Agent', 'available': False, 'execution': False, 'evolution': False,
                    'description': '恢复与容错验证 · 未接入'}]
        return [a for a in result if a['available'] or a['id'] not in self.adapters]

def bundle(runtime, task_id):
    return runtime.registry.get(runtime.store.get(task_id)['domain']).bundle(runtime, task_id)

def validate(runtime, manifest):
    return runtime.registry.get(manifest['agent_id']).validate(runtime, manifest)
