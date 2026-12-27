"""Match active writers using existing task data and optional, in-memory conversation metadata."""
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path, PurePosixPath, PureWindowsPath

from .models import HubError
from .workspaces import git_common_dir, workspace_key


def project_key(cwd):
    # Run Git before taking a database lock. Linked worktrees share the same identity.
    try:
        directory = git_common_dir(cwd)
    except (HubError, OSError, subprocess.SubprocessError):
        directory = cwd
    return hashlib.sha256(os.fsencode(workspace_key(directory))).hexdigest()


def _file(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 1000 or '\0' in value
            or PureWindowsPath(value).anchor):
        return ''
    name = PurePosixPath(value.replace('\\', '/'))
    if '..' in name.parts or not name.parts:
        return ''
    return os.path.normcase(str(name))


def scope(value, prompt=''):
    if not isinstance(value, dict):
        raise HubError('INVALID_ARGUMENT', 'work_scope 需要对象')
    goal, files = value.get('goal', ''), value.get('files', [])
    if not isinstance(goal, str) or len(goal) > 500 or not isinstance(files, list) or len(files) > 100:
        raise HubError('INVALID_ARGUMENT', 'goal 最多 500 字，files 最多 100 个仓库相对路径')
    paths = {_file(path) for path in files}
    if '' in paths:
        raise HubError('INVALID_ARGUMENT', 'files 只接受仓库相对路径')
    text = re.sub(r'\s+', ' ', goal.strip() or prompt.strip()).casefold()
    # Short generic prompts ("fix", "继续") are not evidence of duplicate work.
    return (text if goal.strip() or len(text) >= 8 else ''), paths


def task_scope(task):
    data = (task.get('context') or {}).get('payload', {}).get('work_scope', {})
    return scope(data, task.get('prompt', ''))


def _changed(db, task_id):
    rows = db.execute("""
        SELECT json_extract(data, '$.operation.path') FROM events
        WHERE task_id=? AND kind='activity' AND json_extract(data,'$.kind')='file_change'
        AND json_extract(data,'$.operation.path_scope')='workspace'
        AND coalesce(json_extract(data,'$.status'),'') != 'failed'
    """, (task_id,))
    return {_file(row[0]) for row in rows} - {''}


def match(intent, other):
    goal, files = intent
    other_goal, other_files = other
    common = files & other_files
    if common:
        return dict(reason='same_file', file_count=len(common))
    if goal and goal == other_goal:
        return dict(reason='same_goal')
    return None


def active_matches(db, task, repo, *, exclude=None):
    intent = task_scope(task)
    if not any(intent):
        return
    for ident, encoded in db.execute("""
        SELECT id, data FROM tasks WHERE state IN ('queued','running','waiting_for_user','cancelling')
        AND json_extract(data,'$.mode')='edit_worktree'
        AND (json_extract(data,'$._scope_repo')=? OR json_extract(data,'$.cwd')=?)
        ORDER BY created, id""", (repo, task['cwd'])):
        if ident == exclude:
            continue
        other = json.loads(encoded)
        if other.get('node_id') != task.get('node_id') or other.get('work_relation') == 'review':
            continue
        try:
            goal, files = task_scope(other)
        except HubError:  # Legacy payload before work_scope was defined.
            goal, files = '', set()
        if intent[1]:
            files.update(_changed(db, ident))
        hit = match(intent, (goal, files))
        if hit:
            yield dict(source='hub', task_id=ident, **hit)


def guard(db, spec, repo, ident):
    """Called in the insert transaction. An exception rolls back both task and links."""
    hit = next(active_matches(db, spec, repo, exclude=ident), None)
    if hit:
        raise HubError('TASK_OVERLAP', '已有在途写任务涉及相同目标或文件，请复用原任务或拆分范围', hit)


def check(db, request):
    """Direct controllers can supply only the active scopes they are authorized to see."""
    cwd = str(Path(request.get('cwd') or '.').resolve())
    intent = scope(request)
    if not any(intent):
        raise HubError('INVALID_ARGUMENT', '请提供本次目标或文件')
    threads = request.get('threads', [])
    if not isinstance(threads, list) or not all(isinstance(t, dict) for t in threads):
        raise HubError('INVALID_ARGUMENT', 'threads 需要会话范围列表')
    task = dict(cwd=cwd, context={'payload': {'work_scope': request}})
    hits = list(active_matches(db, task, project_key(cwd))) if db is not None else []
    for i, thread in enumerate(threads):
        if (thread.get('status') not in ('active', 'running', 'queued', 'waiting_for_user', 'cancelling')
                or thread.get('mode') in ('read_only', 'text_only')):
            continue
        if thread.get('id') and thread['id'] == request.get('self'):
            continue
        if hit := match(intent, scope(thread)):
            hits.append(dict(source='thread', index=i, **hit))
    return dict(hub_checked=db is not None, threads_supplied='threads' in request, overlaps=hits)
