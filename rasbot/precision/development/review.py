"""Independent local review instructions and output contract."""
import json
from pathlib import Path

def checker_prompt(run, dev):
    return (
        '你不是候选开发者。独立阅读初始方案、scratch/plan.md 中的当前方案及修订理由和实际源码，运行与目标相关的本地检查。'
        '禁止修改候选源码、参考文件、保护资产和原仓库；临时测试仅写 scratch。'
        '禁止硬件提交、SSH、Docker、网络服务、保留任务和 ground truth。'
        '不得只采信开发者总结；必须实际调用工具检查。不要使用诊断总分。\n'
        '先从目标和源码识别关键假设，优先尝试能推翻改进结论的反例、边界条件或回归场景；选择与本次改动相关的检查，不追求固定数量。'
        '缺陷须在 findings 中说明具体位置、触发条件、预期与实际结果，以及复现步骤或源码证据。猜测应标注为待验证，不能直接当作已确认缺陷。'
        '复查时先核对上次问题及开发者的修复或反驳证据，再检查相关回归；不能因开发者声称修复就通过，也不能忽略有效反证而重复坚持原意见。'
        '未发现有证据支持的缺陷且必要检查完成时允许 passed，说明实际检查和未验证范围；关键检查无法完成则 blocked。不要为了对抗制造问题或要求无关改动。\n'
        '最后只返回 JSON：{"status":"passed|defect|blocked","target":"implementation|plan","findings":"具体检查、结果、问题证据和未验证项"}。'
        '实现缺陷 target=implementation，方案假设有误 target=plan。环境或工具故障用 blocked，不判候选错误。发现问题交回修复，不自行修复。\n' +
        json.dumps({'proposal': run['proposal'], 'current_plan': str(Path(dev['root']) / 'scratch/plan.md'), 'package': dev['package'],
                    'workspace': dev['workspace'], 'reference': dev.get('reference'),
                    'source_changes': dev.get('source_changes'),
                    'previous_review': dev.get('local_review'),
                    'baseline_sources': dev.get('baseline_sources'),
                    'developer_report': dev['episodes'][-1].get('developer_report', '')}, ensure_ascii=False))


def parse(report):
    try:
        text = report.strip()
        if text.startswith('```'):
            text = '\n'.join(text.splitlines()[1:-1])
        review = json.loads(text)
        if not isinstance(review, dict):
            raise ValueError('Invalid review')
        # Accept reports from pre-migration sessions without confusing blocked with defects.
        if 'status' not in review and type(review.get('passed')) is bool:
            review['status'] = 'passed' if review['passed'] else 'defect'
        if review.get('status') not in ('passed', 'defect', 'blocked') or not isinstance(review.get('findings'), str) or not review['findings'].strip():
            raise ValueError('Invalid local checker report')
        review.setdefault('target', 'implementation')
        if review['target'] not in ('implementation', 'plan'):
            raise ValueError('Invalid repair target')
        review['passed'] = review['status'] == 'passed'
    except (AttributeError, ValueError, TypeError):
        review = {'status':'blocked', 'passed':False, 'target':'implementation',
                  'findings':'Local checker did not provide a valid structured report'}
    return review
