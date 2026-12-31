"""Read-only slot and receipt interpretation shared with authenticated views."""
from datetime import datetime
from math import isfinite

from .calendar_rules import latest_daily_slot, latest_slot


def slot(job, now):
    if job['recipe'] == 'reconcile':
        return latest_daily_slot(now, job['at'], job['zone'])
    return latest_slot(now, job['weekday'], job['at'], job['zone'])


def current_status(job: dict, state: dict, activation: float, now: datetime) -> str:
    """A slot starts at its local scheduled time. The first 600 seconds are grace."""
    due = slot(job, now).timestamp()
    if not job['enabled'] or due < activation:
        return 'idle'
    stamp = state.get('slot', 0)
    if state and ('slot' not in state or type(stamp) not in (float, int)
                  or not isfinite(stamp) or not 0 <= stamp <= due):
        return 'blocked'
    status = state.get('status')
    # A late invocation may still hold an unconfirmed write when the slot rolls.
    if stamp >= activation and status == 'running':
        return 'running' if now.timestamp() < state.get('retry_at', 0) else 'unknown'
    if stamp >= activation and status == 'retry' and (
            job['recipe'] == 'reconcile' or state.get('error') != 'model_timeout'):
        return 'unknown'
    if stamp < due or status == 'idle':
        return 'waiting' if now.timestamp() < due + 600 else 'overdue'
    if status == 'done' and job['recipe'] == 'reconcile':
        counts = state.get('counts') or {}
        if counts.get('empty_scan'):
            return 'empty_scan'
        if counts.get('partial'):
            return 'partial'
        reviewed = counts.get('reviewed')
        if type(reviewed) is not int or reviewed < 0:
            return 'unknown'
        return 'done' if reviewed else 'empty'
    if status in ('done', 'empty', 'running', 'failed', 'retry', 'blocked', 'unknown'):
        return status
    return 'blocked'
