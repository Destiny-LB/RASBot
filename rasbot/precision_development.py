"""Precision-specific candidate development, assets and contracts."""
import json
import shutil
from pathlib import Path
from .precision_package import materialize, editable, validate_files, hashes, materialize_references, references_intact, CORE
from .agent_runtime import protected_digest, asset_changes

def collect(root, original, references):
    if any(not editable(name) for name in original):
        raise ValueError("Unsupported source in development parent")
    root = Path(root)
    if not root.is_dir() or root.is_symlink() or (hasattr(root, 'is_junction') and root.is_junction()):
        raise ValueError('Invalid development source root')
    files = {}
    if not isinstance(references, dict):
        raise ValueError('开发记录缺少有效的 reference_files')
    if not references_intact(root, references):
        raise ValueError('Development changed fixed script references')
    size = 0
    for p in root.rglob('*'):
        if p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction()):
            raise ValueError('Linked development source rejected')
        if not p.is_file() or '__pycache__' in p.parts:
            continue
        name = p.relative_to(root).as_posix()
        if name in references:
            continue
        size += p.stat().st_size
        if not editable(name) or size > 2_000_000 or len(files) >= 100:
            raise ValueError('Unapproved development source: ' + name)
        files[name] = p.read_bytes().decode('utf-8')
    if any(name in CORE for name in set(original)-set(files)):
        raise ValueError('Development cannot delete inherited sources')
    return validate_files(files)


def prepare(adapter, runtime, source, root, body):
    from .precision_toolchain import prepare as prepare_workspace
    package = root / 'execution-package'
    materialize(package, body['execution_files'])
    references = materialize_references(package, adapter.repo, source['slug'])
    smoke = root / 'smoke'; smoke.mkdir()
    workspace, _ = prepare_workspace(runtime, source['slug'], smoke, body['execution_files'])
    workspace = Path(workspace)
    reference = root / 'reference'
    reference.mkdir()
    # Expose documentation only, not the repository-wide task/holdout directories.
    docs = adapter.repo / 'docs'
    if docs.is_dir():
        for file in docs.rglob('*'):
            if editable(file.relative_to(adapter.repo).as_posix()):
                continue
            if file.is_file() and not file.is_symlink() and file.suffix in ('.md', '.json', '.yaml', '.yml'):
                out = reference / 'docs' / file.relative_to(docs)
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(file, out)
    return {'root': str(root), 'package': str(package), 'workspace': str(workspace),
                          'execution_scope':body.get('execution_scope'), 'training_slug': source['slug'], 'protected': protected_digest(workspace),
                          'initial_file_hashes': hashes(collect(package, list(body['execution_files']), references)),
                          'original_files': list(body['execution_files']), 'reference_files': references,
                          'reference': str(reference), 'status': 'ready'}


def prompt(dev, proposal):
    for field in ('reference_files', 'initial_file_hashes', 'parent_file_hashes'):
        if not isinstance(dev.get(field), dict):
            raise ValueError(f'开发记录缺少有效的 {field}')
    prompt = f"""在开发父版副本中实施提案，自选与改动相关的本地检查。先说明要验证的假设，再运行选定的检查。
TASK_SLUG={dev['training_slug']}
EXECUTION_ROOT={dev['package']}
WORKSPACE_DIR={dev['workspace']}
REPO_ROOT={dev['reference']}
核心入口可修改并须保留：{sorted(CORE)}。辅助源码限 scripts/generation、scripts/common、prompts/fragments、docs/generation、tests/generation。
保持核心脚本 CLI 和 verify_schema.validate_atk_structure(data) 接口。随版本分发的代码应从当前任务参数取得路径。
只使用诊断算子。保护任务输入、参考文件、评价器和原仓库；临时检查放在开发目录的 scratch 下。本阶段限本地资源，禁止提交硬件任务、SSH、Docker、操作网络服务、读取保留任务或 ground truth。
例如，诊断改动可以用样例回执试跑。若选择验证完整用例生成，在诊断工作区交付生成产物，并在开发目录创建空文件 check-generation 请求平台独立校验。
最后用中文记录检查方法、实际观察和仍未验证的效果，包括未触发的场景。开发证据供诊断使用，晋升依据来自正式配对。
提案与诊断依据：{json.dumps(proposal, ensure_ascii=False)}
"""
    if dev.get('checkpoint'):
        prompt += '\n上次开发检查点：' + json.dumps(dev['checkpoint'], ensure_ascii=False)
    return prompt


def changes(dev):
    return asset_changes(dev['protected'], protected_digest(Path(dev['workspace'])))


def observe(dev):
    # Read only allowed candidate sources, even when artifact acceptance failed.
    current = {}
    root = Path(dev['package'])
    for folder in ('openskill', 'scripts', 'prompts', 'docs', 'tests'):
        for p in (root / folder).rglob('*'):
            if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(root.resolve()) and editable(p.relative_to(root).as_posix()):
                import hashlib
                current[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    def difference(field):
        initial = dev.get(field)
        if not isinstance(initial, dict):
            raise ValueError(f'开发记录缺少有效的 {field}')
        diff = asset_changes(initial, current)
        paths = sorted(set(sum(diff.values(), [])))
        return {'status': 'observed', **diff, 'paths': paths,
                'components': sorted({'skill' if p.startswith('openskill/') else p.split('/')[0] for p in paths})}
    full = difference('parent_file_hashes')
    full['development_delta'] = difference('initial_file_hashes')
    return full
