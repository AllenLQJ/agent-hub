"""Passive, local warnings from scheduling receipts. No manifests or model calls."""
import math
import os
import re
from datetime import datetime, timezone

from .automation_health import current_status, open_private, read_receipt, slot

# Never copy a job title, ID, path, traceback or arbitrary message to the dashboard.
_WARNINGS = {
    'overdue': '已逾期，未见本期执行记录',
    'blocked': '已阻塞，请检查本机核准或权限',
    'partial': '只读取了部分数据，请核对来源',
    'empty_scan': '未读到来源，请核对数据是否到齐',
    'unknown': '结果待核，请先确认是否已写入',
    'failed': '执行失败，请查看本机诊断',
}
_QUIET = {'idle', 'waiting', 'running', 'retry', 'done', 'empty'}
_UNKNOWN = '状态待核，请查看本机诊断'


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _warning(directory, ident, now):
    pin = read_receipt('consent.json', parent=directory, missing_ok=True)
    if pin is None:  # Removing consent disables this scheduler.
        return None
    jobs = pin['jobs']
    if not isinstance(jobs, list) or not 1 <= len(jobs) <= 32 or not re.fullmatch('[a-f0-9]{64}', pin['digest']):
        return _UNKNOWN
    matching = [job for job in jobs if job['id'] == ident]
    if not matching:
        return None
    job = matching[0]
    if len(matching) != 1 or type(job['enabled']) is not bool:
        return _UNKNOWN
    if not job['enabled']:
        return None
    activation = pin['since'][ident]
    daily = ident == 'daily-review'
    if (not _number(activation) or job['zone'] != 'Asia/Shanghai'
            or job['recipe'] != ('reconcile' if daily else 'training')):
        return _UNKNOWN
    state = read_receipt(ident + '.state', parent=directory, missing_ok=True)
    if state is not None and (not _number(state.get('slot')) or not isinstance(state.get('status'), str)
                              or state['slot'] > now.timestamp() or not _number(state.get('retry_at', 0))):
        return _UNKNOWN
    phase = current_status(job, state or {}, activation, now)
    if phase in ('waiting', 'overdue', 'retry'):
        # A preflight failure has no business receipt and is not a dead timer.
        marker = read_receipt(ident + '.health', parent=directory, missing_ok=True)
        if marker and marker.get('slot') == slot(job, now).timestamp() and marker.get('status') == 'blocked':
            phase = 'blocked'
        elif phase == 'retry' and now.timestamp() >= state.get('retry_at', 0) + 600:
            return '重试已逾期，请检查调度状态'
    return None if phase in _QUIET else _WARNINGS.get(phase, _UNKNOWN)


def notices(data_dir, now=None):
    """Report only the two approved, built-in recipes, independent of controller filters."""
    if os.name != 'posix':
        return []
    now = now or datetime.now(timezone.utc)
    messages = []
    for daily, name, label in ((True, 'daily-review', '日任务'), (False, 'weekly-training', '周任务')):
        try:
            with open_private(None, data_dir / 'automation', directory=True) as root:
                if daily:
                    with open_private(root, 'daily', directory=True) as directory:
                        warning = _warning(directory, name, now)
                else:
                    warning = _warning(root, name, now)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            warning = _UNKNOWN
        if warning:
            messages.append('本机' + label + warning)
    return messages
