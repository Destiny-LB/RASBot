"""NPU card hours for all terminal attempts recorded in the assigned workspace."""
from datetime import datetime


def usage(jobs):
    hours = wait = 0.0
    retries = 0
    cards_known = bool(jobs)
    wait_known = retry_known = bool(jobs)
    for job in jobs:
        timing = job.get('timing', {})
        try:
            start = datetime.fromisoformat(timing['started_at'])
            end = datetime.fromisoformat(timing['finished_at'])
            seconds = (end - start).total_seconds()
            cards = timing.get('device_ids')
            if cards is None and timing.get('device_id') is not None:
                cards = [timing['device_id']]
            if (job['status'] not in ('completed', 'failed') or seconds <= 0
                    or timing.get('failure_origin') == 'external'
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
    return dict(card_hours=hours if cards_known and hours > 0 else None,
                queue_seconds=wait if wait_known else None, retries=retries if retry_known else None)
