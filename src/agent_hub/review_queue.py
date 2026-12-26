"""Optional review capacity and per-work-item admission control. Never grants acceptance."""
from collections import Counter, defaultdict

from .models import DEFAULT_PER_AGENT_CONCURRENCY, HubError
from .store import WORKER_HELD_STATES


def review_options(raw, total, per_agent):
    if not isinstance(raw, dict) or set(raw) - {'reserve', 'per_agent', 'max_pending'}:
        raise HubError('INVALID_CONFIG', 'concurrency.review 只支持 reserve、per_agent 和 max_pending')
    reserve = raw.get('reserve', 0)
    agents = raw.get('per_agent', {})
    pending = raw.get('max_pending', 0)
    if (type(reserve) is not int or reserve < 0 or (reserve and reserve >= total)
            or not isinstance(agents, dict)
            or any(not isinstance(agent, str) or not agent.strip() or type(value) is not int or value < 0
                   or (value and value >= per_agent.get(agent, DEFAULT_PER_AGENT_CONCURRENCY))
                   for agent, value in agents.items())):
        raise HubError('INVALID_CONFIG', '审核预留须为非负整数，并为普通任务至少保留一个位置')
    if type(pending) is not int or not 0 <= pending <= 10000:
        raise HubError('INVALID_CONFIG', 'review.max_pending 须为 0–10000 的整数，0 表示关闭')
    return dict(reserve=reserve, per_agent=dict(agents), max_pending=pending)


def is_review(task):
    return task.get('work_relation') == 'review' and task.get('mode') == 'read_only'


def controller_resolutions(db, task_ids):
    """Only a completed controller note after the event can settle an alert or release capacity."""
    ids = list(task_ids)
    notes = {}
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        marks = ','.join('?' for _ in chunk)
        for ident, text, title in db.execute(f"""
            SELECT e.task_id, json_extract(e.data,'$.text'), json_extract(e.data,'$.title')
            FROM events e JOIN tasks t ON t.id=e.task_id
            WHERE e.task_id IN ({marks}) AND e.kind='activity' AND e.timestamp >= t.updated
              AND json_extract(e.data,'$.provenance')='controller_reported'
              AND json_extract(e.data,'$.operation_id')='attention.resolved'
              AND json_extract(e.data,'$.status')='completed' ORDER BY e.seq
        """, chunk):
            notes[ident] = text or title or '已处理'
    return notes


def pending_development(db, work_items):
    """Count marked in-flight candidates and successful work without a definitive review.

    Only read indexed, compact SQLite metadata here. No result files, model calls
    or Git operations on the scheduling path. A controller may explicitly settle
    the work after completion, without changing its execution or approval state.
    """
    pending = defaultdict(set)
    ids = list(work_items)
    for start in range(0, len(ids), 400):
        group = ids[start:start + 400]
        marks = ','.join('?' for _ in group)
        rows = db.execute(f"""
            SELECT id, state, created, updated, json_extract(data, '$.work_item_id') AS wid,
                   json_extract(data, '$.review_required') AS required,
                   json_extract(data, '$.work_related_task_id') AS target,
                   json_extract(data, '$.result.review_decision') AS decision
            FROM tasks WHERE json_extract(data, '$.work_item_id') IN ({marks})
              AND (json_extract(data, '$.review_required') = 1 OR
                   (state = 'succeeded' AND json_extract(data, '$.work_relation') = 'review'
                    AND json_extract(data, '$.result.review_decision') IN ('PASS', 'FAIL')))
        """, group).fetchall()
        decisions = {}
        for row in rows:
            if not row['required']:
                key = (row['wid'], row['target'])
                decisions[key] = max(decisions.get(key, 0), row['created'])
        waiting = {}
        for row in rows:
            if not row['required']:
                continue
            wid, ident = row['wid'], row['id']
            if row['state'] in WORKER_HELD_STATES:
                pending[wid].add(ident)
            elif row['state'] == 'succeeded' and decisions.get((wid, ident), 0) <= row['updated']:
                pending[wid].add(ident)
                waiting[ident] = wid
        for ident in controller_resolutions(db, waiting):
            pending[waiting[ident]].discard(ident)
    return pending


class ReviewCapacity:
    """One scheduler pass. Count non-review use so a running review consumes its reservation."""

    def __init__(self, service, queued):
        self.options = service.review_limits
        self.global_limit = service.concurrency - self.options['reserve']
        self.agent_limits = service.per_agent_concurrency
        self.used = Counter(t['agent'] for t in service.active.values() if not t.get('review'))
        self.total = sum(self.used.values())
        self.pending = defaultdict(set)
        if self.options['max_pending']:
            items = {t['work_item_id'] for t in queued if t.get('review_required')}
            if items:
                with service.store.connection() as db:
                    db.execute('BEGIN')
                    self.pending = pending_development(db, items)

    def wait_reason(self, task):
        if is_review(task):
            return None
        if self.options['max_pending'] and task.get('review_required'):
            if len(self.pending[task['work_item_id']]) >= self.options['max_pending']:
                return '工作项待审已达上限，等待审核或主控处置'
        if self.options['reserve'] and self.total >= self.global_limit:
            return '已为审核预留全局并发'
        agent = task['agent']
        reserve = self.options['per_agent'].get(agent, 0)
        if reserve and self.used[agent] >= self.agent_limits.get(agent, DEFAULT_PER_AGENT_CONCURRENCY) - reserve:
            return '已为审核预留执行器并发'
        return None

    def started(self, task):
        if not is_review(task):
            self.total += 1
            self.used[task['agent']] += 1
        if task.get('review_required'):
            self.pending[task['work_item_id']].add(task['id'])
