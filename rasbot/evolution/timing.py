"""Elapsed time from recorded task state transitions."""
from datetime import datetime
import math


def elapsed(task, started):
    """Use platform terminal events, not polling time or agent-reported duration."""
    if not started:
        return None
    terminal = 'state.' + task['state']
    for event in reversed(task['events']):
        if event['kind'] == terminal:
            try:
                seconds = (datetime.fromisoformat(event['created']) - datetime.fromisoformat(started)).total_seconds()
                return seconds if math.isfinite(seconds) and seconds > 0 else None
            except (TypeError, ValueError):
                return None
    return None
