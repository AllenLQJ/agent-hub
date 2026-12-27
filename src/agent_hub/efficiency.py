"""On-demand projection of completed development work. No prompt, raw result or new log."""
import json
from collections import defaultdict
from statistics import median

from .models import HubError, TERMINAL, redact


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
    for wid in items:
        for role, state, agent, model, created, started, ended, receipts in db.execute("""
            SELECT m.relation,t.state,json_extract(t.data,'$.agent'),json_extract(t.data,'$.model'),t.created,
                   json_extract(t.data,'$.slot_started'),
                   (SELECT timestamp FROM events e WHERE e.task_id=t.id AND kind='state'
                       AND json_extract(e.data,'$.state') IN ('succeeded','failed','cancelled','timed_out')
                       AND json_extract(e.data,'$.via') IS NULL ORDER BY seq LIMIT 1),
                   json_extract(t.data,'$.resume_receipts')
            FROM work_item_members m JOIN tasks t ON t.id=m.task_id WHERE m.work_item_id=?
              AND m.work_item_id=json_extract(t.data,'$.work_item_id')
        """, (wid,)):
            if state not in TERMINAL:
                continue
            ok = isinstance(started, (float, int)) and ended is not None and created <= started <= ended
            groups[role, redact(agent)[:80], redact(model)[:100] if model else 'unknown'].append(
                (wid, state, started-created if ok else None, ended-started if ok else None,
                 len(set(json.loads(receipts or '{}').values()))))
    rows = []
    for (role, agent, model), attempts in sorted(groups.items()):
        timed = [a for a in attempts if a[2] is not None]
        rows.append(dict(relation=role, agent=agent, model=model, work_items=len({a[0] for a in attempts}),
                         attempts=len(attempts), succeeded=sum(a[1] == 'succeeded' for a in attempts),
                         timed=len(timed), interventions=sum(a[4] for a in attempts),
                         median_queue_s=round(median(a[2] for a in timed), 2) if timed else None,
                         median_run_s=round(median(a[3] for a in timed), 2) if timed else None))
    return dict(work_items=len(items), selection='explicit' if chosen else 'recent',
                reworks=sum(r['attempts'] for r in rows if r['relation'] == 'rework'),
                interventions=sum(r['interventions'] for r in rows), groups=rows)
