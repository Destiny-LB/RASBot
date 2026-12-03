"""Candidate implementation agent instructions."""
import json
from ..package import CORE

def prompt(dev, proposal):
    for field in ('reference_files', 'initial_file_hashes', 'parent_file_hashes'):
        if not isinstance(dev.get(field), dict):
            raise ValueError(f'开发记录缺少有效的 {field}')
    prompt = f"""作为候选开发者，在开发父版副本中实施提案，可进行必要自测；完成后由独立本地检查智能体验收。先说明要验证的假设，再运行选定的检查。
开发目录（所有开发操作使用绝对路径，不依赖会话当前目录）：{dev['root']}
TASK_SLUG={dev['training_slug']}
EXECUTION_ROOT={dev['package']}
WORKSPACE_DIR={dev['workspace']}
REPO_ROOT={dev['reference']}
核心入口可修改并须保留：{sorted(CORE)}。辅助源码限 scripts/generation、scripts/common、prompts/fragments、docs/generation、tests/generation。
保持核心脚本 CLI 和 verify_schema.validate_atk_structure(data) 接口。随版本分发的代码应从当前任务参数取得路径。
只使用诊断算子。可在私有工作区选择用例模板与数量。保护算子源码、接口、真机执行器、参考文件、评价器和原仓库；临时检查放在开发目录的 scratch 下。本阶段限本地资源，禁止提交硬件任务、SSH、Docker、操作网络服务、读取保留任务或 ground truth。
例如，诊断改动可以用样例回执试跑。
你同时负责方案制定、修订和实施。先记录原因假设、修改范围和检查方法，再开发与自检；如证据推翻原方案，在本会话内修订并记录原因，保持改进目标。将当前方案及修订理由写入开发目录 scratch/plan.md，并在最终报告中说明。无需交给其他规划角色或等待用户审批。正常完成时用中文记录实际改动、检查方法、观察结果和未验证项。
最终报告简要说明：本次改动要解决的问题、支持结论的实际检查证据，以及尚未验证的部分。收到独立检查反馈后，逐项修复并复测；如果认为反馈不成立，可以提供可复现检查或具体源码证据说明，不必为了迎合检查而修改。明确标注每项反馈已修复、证据反驳或仍未解决，不能只口头宣称通过。
提案与诊断依据：{json.dumps(proposal, ensure_ascii=False)}
"""
    if dev.get('checkpoint'):
        prompt += '\n上次开发检查点：' + json.dumps(dev['checkpoint'], ensure_ascii=False)
    return prompt


