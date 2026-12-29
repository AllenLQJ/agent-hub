"""Read-only repair counts from original task metadata, never from prompt text."""

# Project the same small fields on the existing batch and dashboard scans.
TASK_LINKS = """
    json_extract(data,'$.work_item_id') AS work_item_id,
    json_extract(data,'$.work_relation') AS work_relation,
    json_extract(data,'$.parent_id') AS parent_id,
    json_extract(data,'$.work_related_task_id') AS related,
    json_extract(data,'$.reviewed_task_id') AS reviewed_task_id,
    json_extract(data,'$.mode') AS mode,
    json_extract(data,'$.result.review_decision') AS decision
"""


def _descends_from(tasks, fix, target):
    """Follow implementation ancestry only, with a cycle guard for old data."""
    current = fix
    seen = {fix['id']}
    while current['work_relation'] in ('continuation', 'switch', 'rework'):
        parent = tasks.get(current['parent_id'] or current['related'])
        if (not parent or parent['id'] in seen or parent['work_item_id'] != fix['work_item_id']
                or parent['mode'] != 'edit_worktree'):
            return False
        if parent['id'] == target:
            return True
        seen.add(parent['id'])
        current = parent
    return False


def reviewed_fix_ids(tasks):
    """Additional edits explicitly named by a re-review of a failed implementation."""
    fixes = set()
    for review in tasks.values():
        wid = review['work_item_id']
        if (not wid or review['work_relation'] != 'review' or review['mode'] != 'read_only'
                or not review['reviewed_task_id'] or review['reviewed_task_id'] in fixes):
            continue
        failed = tasks.get(review['related'])
        fix = tasks.get(review['reviewed_task_id'])
        if (not failed or failed['work_item_id'] != wid or failed['work_relation'] != 'review'
                or failed['mode'] != 'read_only' or failed['state'] != 'succeeded' or failed['decision'] != 'FAIL'
                or not fix or fix['work_item_id'] != wid or fix['work_relation'] not in ('continuation', 'switch')
                or fix['mode'] != 'edit_worktree' or fix['state'] != 'succeeded'
                or not failed['created'] <= fix['created'] <= review['created']):
            continue
        # A second rejection points at the previous review AND its revised implementation.
        # Never cross into a sibling lane. Retries can leave intermediate continuations.
        target = failed['reviewed_task_id'] or failed['related']
        if target and _descends_from(tasks, fix, target):
            fixes.add(fix['id'])
    return fixes
