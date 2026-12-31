"""Read-only slot and receipt interpretation shared with authenticated views."""
import json
import os
import stat
from contextlib import contextmanager
from datetime import datetime
from math import isfinite

from .calendar_rules import latest_daily_slot, latest_slot

UNCERTAIN_STAGES = {'prepare', 'daily_model', 'apply', 'review', 'publish', 'interrupted'}


@contextmanager
def open_private(parent, name, *, directory=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags | (os.O_DIRECTORY if directory else 0), dir_fd=parent)
    try:
        meta = os.fstat(fd)
        if (meta.st_uid != os.getuid() or meta.st_mode & 0o077
                or not directory and (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1)):
            raise ValueError('unsafe metadata')
        yield fd
    finally:
        os.close(fd)


def _unique(items):
    obj = dict(items)
    if len(items) != len(obj):
        raise ValueError('duplicate keys')
    return obj


def read_receipt(name, *, parent=None, missing_ok=False):
    try:
        with open_private(parent, name) as fd:
            data = os.read(fd, 65537)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise
    if len(data) > 65536:
        raise ValueError('oversized metadata')
    obj = json.loads(data.decode('utf-8'), object_pairs_hook=_unique)
    if not isinstance(obj, dict):
        raise ValueError('invalid metadata')
    return obj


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
    # Use a legacy-terminal status on disk. A rollback must never reissue
    # a potentially completed write just because its receipt was lost.
    if status == 'failed' and str(state.get('error')).partition('.')[0] in UNCERTAIN_STAGES:
        return 'unknown'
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
