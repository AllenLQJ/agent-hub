"""Local slot timing for original work-item tasks in a caller-owned snapshot."""

from collections import Counter
from math import isfinite

from .dashboard import review_task_ids
from .models import TERMINAL
from .rework import TASK_LINKS, reviewed_fix_ids


def _valid(value):
    return isinstance(value, (float, int)) and isfinite(value) and value > 0


def _interval(task, events):
    # update() is silent. A queued event resets any older running evidence.
    queued = previous = task['created']
    if not _valid(queued) or task['state'] in ('interrupted', 'delivery_unknown'):
        return None
    slot = task['slot']
    if task['slot_type'] not in (None, 'null', 'integer', 'real'):
        return None
    running = None
    for event in events:
        timestamp = event['timestamp']
        if not _valid(timestamp) or timestamp < previous or event['via'] == 'reconcile':
            return None
        previous = timestamp
        state = event['state']
        if state == 'queued':
            running = None
            if slot is not None and slot < timestamp:
                return None
        elif state == 'running' and running is None:
            running = timestamp
        elif state in TERMINAL:
            if state != task['state']:
                return None
            start = slot if slot is not None else running
            if _valid(start) and queued <= start <= timestamp and (running is None or start <= running):
                return start, timestamp, slot is None
            return None
    return None


def task_intervals(db, work_item_id):
    """Use one interval validator for both the batch and cross-item reports."""
    tasks = db.execute(f"""
        SELECT id, state, created, {TASK_LINKS},
               json_type(data,'$.slot_started') AS slot_type,
               json_extract(data,'$.slot_started') AS slot
        FROM tasks WHERE json_extract(data,'$.work_item_id')=?
    """, (work_item_id,)).fetchall()
    events = {}
    # Drive the events_task lookup from the indexed batch even for small batches.
    for row in db.execute("""
        SELECT t.id, e.timestamp, json_extract(e.data,'$.state') AS state,
               json_extract(e.data,'$.via') AS via
        FROM tasks t CROSS JOIN events e
        WHERE json_extract(t.data,'$.work_item_id')=? AND e.task_id=t.id AND e.kind='state'
        ORDER BY t.id, e.seq
    """, (work_item_id,)):
        events.setdefault(row['id'], []).append(row)
    intervals = {t['id']: _interval(t, events.get(t['id'], ())) for t in tasks if t['state'] in TERMINAL}
    return tasks, intervals


def measure(db, work_item_id):
    """Count active rows separately. Legacy event starts include preparation in queue time."""
    linked = db.execute("""
        SELECT count(*) FROM work_item_members m JOIN tasks t ON t.id=m.task_id
        WHERE m.work_item_id=? AND json_extract(t.data,'$.work_item_id') IS NOT ?
    """, (work_item_id, work_item_id)).fetchone()[0]
    tasks, intervals = task_intervals(db, work_item_id)
    reviews = review_task_ids((t['id'], t['parent_id'], t['work_relation']) for t in tasks)
    explicit = sum(t['work_relation'] == 'rework' for t in tasks)
    fixes = reviewed_fix_ids({t['id']: t for t in tasks})

    result = dict(total_tasks=len(tasks), linked_tasks=linked, timed_tasks=0, active_tasks=0,
                  untimed_tasks=0, event_fallback_tasks=0, review_count=len(reviews),
                  rework_count=explicit + len(fixes), explicit_rework_count=explicit,
                  elapsed_seconds=None, queue_seconds=0, review_queue_seconds=0,
                  worker_seconds=0, review_worker_seconds=0, development_worker_seconds=0,
                  busy_seconds=0, overlap_seconds=0, peak_parallel=0)
    edges = Counter()
    earliest = float('inf')
    for task in tasks:
        if task['state'] not in TERMINAL:
            result['active_tasks'] += 1
            continue
        interval = intervals[task['id']]
        if interval is None:
            result['untimed_tasks'] += 1
            continue
        start, end, fallback = interval
        earliest = min(earliest, task['created'])
        result['timed_tasks'] += 1
        result['event_fallback_tasks'] += fallback
        result['queue_seconds'] += start - task['created']
        result['worker_seconds'] += end - start
        if task['id'] in reviews:
            result['review_queue_seconds'] += start - task['created']
            result['review_worker_seconds'] += end - start
        else:
            result['development_worker_seconds'] += end - start
        edges[start] += 1
        edges[end] -= 1

    # Combine coincident endpoints before measuring the next half-open interval.
    parallel = previous = 0
    for timestamp in sorted(edges):
        if parallel:
            result['busy_seconds'] += timestamp - previous
        if parallel >= 2:
            result['overlap_seconds'] += timestamp - previous
        parallel += edges[timestamp]
        result['peak_parallel'] = max(result['peak_parallel'], parallel)
        previous = timestamp
    if edges:
        result['elapsed_seconds'] = previous - earliest
    return result
