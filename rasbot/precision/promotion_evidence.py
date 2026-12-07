from .promotion import POLICY


def paired_evidence_issue(run):
    decision = run.get('decision') or {}
    if decision.get('promotion_policy') == POLICY and run.get('state') == 'promoted':
        if decision.get('g') is None or decision['g'] <= 0 or decision.get('red_lines'):
            return '晋升记录缺少有效综合增益或命中晋升红线'
    return None


def summary(run):
    decision = run.get('decision') or {}
    if decision.get('promotion_policy') == POLICY and 'q' in decision and not paired_evidence_issue(run):
        return dict(basis=decision['basis'], outcome=run['state'], reason=decision['reason'],
                    q=decision['q'], e=decision['e'], g=decision['g'])
