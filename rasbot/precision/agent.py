"""PrecisionTesting domain adapter."""
from .evaluation_policy import QUALITY_POLICY
from .package import SCOPE, CORE, AUXILIARY, WORKSPACE_DEFAULTS
from .promotion import POLICY as BENCHMARK_POLICY
import json
import subprocess
from pathlib import Path

from .analysis import analyze
from .execution.workflow import PrecisionWorkflows, create_workflow
from . import trial_protocol as precision_trials

class PrecisionAgent:
    analyze_evidence = staticmethod(analyze)
    trial_protocol = precision_trials
    workflow_driver = PrecisionWorkflows
    id = 'precision'
    name = '精度测试 Agent'
    available = True
    execution = True
    evolution = True
    file_evolution = True
    task_label = '算子任务'
    harness_id = 'precision-generation'
    evaluator_id = BENCHMARK_POLICY
    evolution_goal = '提高用例检错能力、精度报告一致性与用例效率'
    public_evolution_scope = {'id': SCOPE, 'core_files': sorted(CORE),
                              'auxiliary': {k: sorted(v) for k, v in AUXILIARY.items()}}

    def __init__(self, repo): self.repo = repo

    @staticmethod
    def environment_service(runtime, engine):
        from .hardware.environment import Environment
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
            from .package import SCOPE, editable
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

    def create_task(self, runtime, slug, version, *, request_id, workflow_model=None, execution_inputs=None, evolution_trial=False, experiment_id=None):
        from .hardware.atk_queue import require_config
        require_config(runtime.store)
        if evolution_trial and not (version and experiment_id and workflow_model and execution_inputs):
            raise ValueError('精度试验必须绑定演进任务、执行版本和模型')
        if not evolution_trial and version is not None:
            raise ValueError('普通任务自动选择当前采用版本')
        chosen, body = runtime.resolve_task(self, slug, version)
        if not evolution_trial and 'execution_files' not in body:
            raise ValueError('普通任务需要包含执行文件快照的 Harness')
        return create_workflow(runtime.store, self.id, slug, chosen, request_id=request_id,
                                    workflow_model=workflow_model, execution_inputs=execution_inputs,
                                    evolution_trial=evolution_trial, experiment_id=experiment_id)

    def validate_execution(self, files):
        from .package import validate_files
        return validate_files(files)
    def apply_execution_changes(self, parent, changes):
        from .package import apply_changes
        return apply_changes(parent, changes)
    def bind_development_parent(self, dev, files):
        from rasbot.source_package import hashes
        dev['parent_file_hashes'] = hashes(files)
    def prepare_development(self, runtime, source, root, body):
        from .development.workspace import prepare
        return prepare(self, runtime, source, root, body)
    def development_prompt(self, dev, proposal):
        from .development.implementation import prompt
        return prompt(dev, proposal)
    def planning_prompt(self):
        from .development.planning import prompt
        return prompt()
    def review_prompt(self, run, dev):
        from .development.review import checker_prompt
        return checker_prompt(run, dev)
    def parse_development_review(self, report):
        from .development.review import parse
        return parse(report)
    def development_asset_changes(self, dev):
        from .development.sources import changes
        return changes(dev)
    def collect_development(self, dev):
        from .development.sources import collect
        return collect(dev['package'], dev['original_files'], dev.get('reference_files'))
    def observe_development(self, dev):
        from .development.sources import observe
        return observe(dev)
    def check_development(self, runtime, dev, seconds):
        from .development.acceptance import check
        return check(runtime, dev, seconds)
    def catalog(self):
        directory = self.repo / 'tasks'
        return sorted(p.name for p in directory.iterdir() if p.is_dir()) if directory.is_dir() else []
    def title(self, key):
        return key
    def eligible(self, key):
        return (Path(key).name == key and key not in ('.', '..') and
                (self.repo / 'tasks' / key).is_dir())
    def assets(self, keys):
        defaults = {self.repo / 'tasks' / slug / name for slug in keys for name in WORKSPACE_DEFAULTS}
        for folder in ['scripts', 'openskill', 'prompts', 'docs'] + ['tasks/' + s for s in keys]:
            for file in sorted((self.repo / folder).rglob('*')):
                if file.is_file() and file not in defaults and '__pycache__' not in file.parts:
                    yield file

    def evaluate(self, task):
        from .execution.evidence import generation_integrity
        integrity = generation_integrity(task['result'])
        intact = integrity['status'] != 'invalid'
        return {'passed': intact and task['state'] == 'task_succeeded' and task['result'].get('validation', {}).get('passed') is True,
                'comparable': intact and task['state'] in ('task_succeeded', 'validation_failed'),
                'artifact_integrity': integrity}
    def policy(self):
        return {'version': self.evaluator_id,
                'promotion': 'paired end-to-end reliability on independent operators',
                'diagnostic_policy': QUALITY_POLICY, 'promotion_policy':BENCHMARK_POLICY,
                'scope': 'generation, ATK hardware results and analysis report'}
    proposal_constraints = (
        'Improve the versioned files of the full native precision workflow: generate and validate '
        'the suite, execute every submitted case on ATK, and report the measured comparisons. '
        'Preserve operator identity, independent validators, '
        'the public verify_schema.validate_atk_structure(data) interface and core script CLI arguments. '
        'Base hardware conclusions on actual receipts and reports. '
        'Editable core files (must retain): ' + ', '.join(sorted(CORE)) + '. '
        'Auxiliary paths and allowed extensions: ' +
        json.dumps({path: sorted(exts) for path, exts in AUXILIARY.items()}, sort_keys=True) + '. '
        'Keep other paths, hardware restrictions and independent evaluation fixed. ')
