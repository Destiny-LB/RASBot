from .promotion import POLICY, gain_limits


def paired_evidence_issue(run):
    decision = run.get('decision') or {}
    if decision.get('promotion_policy') == POLICY and run.get('state') == 'promoted':
        lower, _ = gain_limits(decision)
        if lower is None or lower <= 0 or decision.get('red_lines'):
            return '晋升记录缺少有效综合增益或命中晋升红线'
    return None
