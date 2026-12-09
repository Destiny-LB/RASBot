"""NPU card hours, fixed-task workload comparison and credited efficiency gain."""
from datetime import datetime
from math import copysign


EFFICIENCY_DEADBAND = 3
EFFICIENCY_GAIN_CAP = 20


def usage(jobs):
    hours = wait = 0.0
    retries = 0
    cards_known = bool(jobs)
    job_issue = None if jobs else '缺少作业回执'
    wait_known = retry_known = bool(jobs)
    for job in jobs:
        timing = job.get('timing') or {}
        if job.get('status') not in ('completed', 'failed') or timing.get('failure_origin') == 'external':
            job_issue = '作业未结束或受外部故障影响'
        try:
            start = datetime.fromisoformat(timing['started_at'])
            end = datetime.fromisoformat(timing['finished_at'])
            seconds = (end - start).total_seconds()
            cards = timing.get('device_ids')
            if cards is None and timing.get('device_id') is not None:
                cards = [timing['device_id']]
            if (seconds <= 0
                    or not isinstance(cards, list) or not cards
                    or any(type(i) is not int or i < 0 for i in cards)
                    or len(cards) != len(set(cards)) or timing.get('retry_count')):
                cards_known = False
            else:
                hours += seconds * len(cards) / 3600
        except (ValueError, TypeError, KeyError):
            cards_known = False
        try:
            queued = datetime.fromisoformat(timing['submitted_at'])
            start = datetime.fromisoformat(timing['started_at'])
            delay = (start - queued).total_seconds()
            if delay < 0 or timing.get('retry_count'):
                wait_known = False
            wait += delay
        except (ValueError, TypeError, KeyError):
            wait_known = False
        count = timing.get('harness_retry_count')
        if type(count) is int and count >= 0:
            retries += count
        else:
            retry_known = False
    return dict(card_hours=hours if cards_known and not job_issue and hours > 0 else None, job_issue=job_issue,
                queue_seconds=wait if wait_known else None, retries=retries if retry_known else None)


def task_efficiency(pair):
    baseline, candidate = pair['baseline'], pair['candidate']
    limits = []
    result = dict(e=None, efficiency_delta=None, efficiency_limits=limits, efficiency_reason=None,
                  efficiency_status='measured')
    if any(arm['score'] is None or not arm.get('valid_comparisons') for arm in (baseline, candidate)):
        result.update(efficiency_status='missing_comparison', efficiency_reason='固定验证算子缺少完整有效的比较')
        return result

    missing = set(baseline['verified_points']).difference(candidate['verified_points'])
    if missing:
        limits.append('候选未覆盖基线已验证的设计方向：' + '、'.join(sorted(missing)))
    if pair['kind'] == 'known_defect':
        previous, current = set(baseline['discoveries']), set(candidate['discoveries'])
        if previous - current:
            limits.append('候选未发现基线已核实的异常表现：' + '、'.join(sorted(previous - current)))
        elif not current:
            limits.append('两版均无已核实的异常表现')

    for arm in (baseline, candidate):
        if arm.get('job_issue'):
            result.update(efficiency_status='unusable_jobs', efficiency_reason=arm['job_issue'])
            return result
    if not all(arm.get('card_hours') for arm in (baseline, candidate)):
        result.update(efficiency_status='missing_timing', efficiency_reason='NPU 卡时不完整')
        return result
    ratio = 100 * baseline['card_hours'] / candidate['card_hours']
    delta = ratio - 100
    result.update(e=ratio, efficiency_delta=min(0, delta) if limits else delta)
    return result


def credited_gain(delta):
    """Deduct the deadband once from the mean delta, then cap its magnitude."""
    # Remove roundoff at the inclusive boundary of the card-hour ratios.
    excess = round(abs(delta) - EFFICIENCY_DEADBAND, 12)
    if excess <= 0:
        return 0.0
    return copysign(min(EFFICIENCY_GAIN_CAP, excess), delta)
