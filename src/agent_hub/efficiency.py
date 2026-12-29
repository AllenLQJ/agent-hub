"""On-demand projection of completed development work. No prompt, raw result or new log."""
import json
from collections import defaultdict
from statistics import median

from .batch_timing import task_intervals
from .models import HubError, TERMINAL, redact
from .rework import reviewed_fix_ids


def report(db, request):
    chosen = request.get('work_items')
    if chosen is not None and (not isinstance(chosen, list) or not 1 <= len(chosen) <= 100
                               or not all(isinstance(x, str) and x for x in chosen)):
        raise HubError('INVALID_ARGUMENT', 'work_items 需要 1–100 个工作项 ID')
    # A work item, not a retry or another review, is the sampling unit.
    where = 'AND m.work_item_id IN (' + ','.join('?' for _ in chosen) + ')' if chosen else ''
    items = [r[0] for r in db.execute(f"""
        SELECT m.work_item_id FROM work_item_members m JOIN tasks t ON t.id=m.task_id
        WHERE m.work_item_id=json_extract(t.data,'$.work_item_id')
        {where} GROUP BY m.work_item_id
        HAVING max(t.state IN ('running','queued','waiting_for_user','cancelling'))=0
          AND max(m.relation='development' AND json_extract(t.data,'$.mode')='edit_worktree')=1
        ORDER BY max(t.updated) DESC, m.work_item_id LIMIT ?
    """, [*(chosen or ()), 100 if chosen else 10])]
    groups = defaultdict(list)
    reviewed = 0
    for wid in items:
        tasks, intervals = task_intervals(db, wid)
        fixes = reviewed_fix_ids({t['id']: t for t in tasks})
        for ident, role, state, agent, model, created, receipts in db.execute("""
            SELECT t.id,m.relation,t.state,json_extract(t.data,'$.agent'),json_extract(t.data,'$.model'),t.created,
                   json_extract(t.data,'$.resume_receipts')
            FROM work_item_members m JOIN tasks t ON t.id=m.task_id WHERE m.work_item_id=?
              AND m.work_item_id=json_extract(t.data,'$.work_item_id')
        """, (wid,)):
            if state not in TERMINAL:
                continue
            reviewed += ident in fixes and role != 'rework'
            span = intervals.get(ident)
            # Do not mix approximate legacy starts with measured queue and worker times.
            queue = runtime = None
            if span and not span[2]:
                queue, runtime = span[0] - created, span[1] - span[0]
            groups[role, redact(agent)[:80], redact(model)[:100] if model else 'unknown'].append(
                (wid, state, queue, runtime, len(set(json.loads(receipts or '{}').values()))))
    rows = []
    for (role, agent, model), attempts in sorted(groups.items()):
        timed = [a for a in attempts if a[2] is not None]
        rows.append(dict(relation=role, agent=agent, model=model, work_items=len({a[0] for a in attempts}),
                         attempts=len(attempts), succeeded=sum(a[1] == 'succeeded' for a in attempts),
                         timed=len(timed), interventions=sum(a[4] for a in attempts),
                         median_queue_s=round(median(a[2] for a in timed), 2) if timed else None,
                         median_run_s=round(median(a[3] for a in timed), 2) if timed else None))
    explicit = sum(r['attempts'] for r in rows if r['relation'] == 'rework')
    return dict(work_items=len(items), selection='explicit' if chosen else 'recent',
                reworks=explicit + reviewed, explicit_reworks=explicit,
                interventions=sum(r['interventions'] for r in rows), groups=rows)
