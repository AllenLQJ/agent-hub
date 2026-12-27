"""Read-only cross-attempt handoff. No claims, execution, prompt excerpts or raw result bodies."""
import json
import re
import subprocess
from collections import Counter
from pathlib import Path

from . import build_info
from .dashboard import _text, review_task_ids
from .delivery_evidence import NAME, SHA, digest, feature_rows, item_rows, stage_head
from .models import HubError, TERMINAL
from .review_queue import controller_resolutions, pending_development
from .review_verdict import review_verdict
from .workspaces import run_safe_git

PAGE_BYTES = 28 * 1024
REJECTED = frozenset({'REVISION_REQUIRED', 'REJECT', 'REJECTED', 'FAIL', 'FAILED'})
ACTIONS = {
    'intervene': '处理待人工介入的任务',
    'resolve': '核对未解决的失败、阻断或无结论审核',
    'review': '先审核已完成的候选，复审须明确关联原失败',
    'monitor': '等待在途任务，接管后核实原请求再续办',
    'inspect': '核对缺失或不可用的交付证据',
    'deliver': '继续交付未合入的条目',
    'define': '补充未覆盖的功能联合验收场景',
    'verify': '在当前 stage 运行 deliver verify',
    'confirm': '核对当前提交的全量验证和独立终审',
}
LABELS = {
    'waiting_for_user': '等待人工介入', 'execution_failed': '执行异常', 'merge_blocked': '合并被阻断',
    'review_failed': '审核未通过', 'review_inconclusive': '审核结论待核对', 'verification_required': '验收待处理',
    'queued': '排队中', 'running': '执行中', 'cancelling': '取消中', 'awaiting_review': '待审核',
    'passed': '联合验收通过', 'incomplete': '组件未齐', 'unverified': '尚未联合验收', 'stale': '须重验',
    'pending': '待交付', 'failed': '验收未通过', 'rejected': '审核未通过', 'inconclusive': '结论待核对',
    'approved': '待集成', 'landed': '已集成',
}


def _plain(value, limit):
    printable = ''.join(c if c.isprintable() else ' ' for c in _text(value))
    return ' '.join(printable.split())[:limit]


def _task_rows(store, wid):
    with store.connection() as db:
        db.execute('BEGIN')
        item = db.execute("SELECT json_extract(data, '$.batch_policy') FROM work_items WHERE id=?", (wid,)).fetchone()
        if not item:
            raise HubError('WORK_ITEM_NOT_FOUND', '工作项不存在')
        policy = json.loads(item[0]) if item[0] else {}
        if 'category' in policy:
            policy['category'] = _plain(policy['category'], 64)
        controller = db.execute('SELECT epoch FROM work_item_controllers WHERE work_item_id=?', (wid,)).fetchone()
        # Include link_task targets as well as pre-membership rows with a direct item ID.
        raw = db.execute("""
            WITH members AS (
                SELECT task_id, relation, related_task_id FROM work_item_members WHERE work_item_id=?
                UNION ALL
                SELECT id, json_extract(data,'$.work_relation'), json_extract(data,'$.work_related_task_id')
                FROM tasks t WHERE json_extract(data,'$.work_item_id')=?
                  AND NOT EXISTS (SELECT 1 FROM work_item_members WHERE task_id=t.id)
            )
            SELECT t.id, t.state, t.created, t.updated, m.relation, m.related_task_id, v.state AS verification,
                   json_extract(t.data,'$.parent_id') AS parent,
                   json_extract(t.data,'$.agent') AS agent,
                   json_extract(t.data,'$.reviewed_task_id') AS fix,
                   json_extract(t.data,'$.merge_blocked') OR json_extract(t.data,'$.ref_integrity.merge_blocked')
                     OR t.workspace_quarantined AS blocked
            FROM members m JOIN tasks t ON t.id=m.task_id LEFT JOIN verifications v ON v.task_id=t.id
            ORDER BY t.created, t.id
        """, (wid, wid)).fetchall()
        ids = {r['id'] for r in raw}
        reviews = review_task_ids((r['id'], r['parent'], r['relation']) for r in raw)
        pending = pending_development(db, {wid})[wid]
        settled = controller_resolutions(db, ids)
        verdicts, explicit, signed = {}, {}, {}
        review_ids = sorted(reviews)
        for start in range(0, len(review_ids), 400):
            group = review_ids[start:start + 400]
            marks = ','.join('?' for _ in group)
            for item in db.execute(f"SELECT * FROM tasks WHERE id IN ({marks}) AND state='succeeded'", group):
                task = store.decode(item)
                result = store.read_result(task)
                answer = result.get('answer')
                if not isinstance(answer, str) or result.get('workspace_modified'):
                    continue
                lines = answer.splitlines()
                verdict, line = review_verdict(lines, task.get('prompt'))
                verdicts[task['id']] = verdict
                if (verdict and line is not None and task.get('mode') == 'read_only'
                        and not result.get('merge_blocked') and not task.get('workspace_quarantined')):
                    from .deliver import model_family
                    target = lines[line].strip().strip(' \t*`')
                    # review_verdict already validated the formal line, target and allowed whitespace.
                    if target.startswith('VERDICT:'):
                        signed[task['id']] = target[-40:], model_family(task.get('model'), {})
        for item in raw:
            if (item['relation'] == 'review' and not item['fix'] and not item['blocked']
                    and verdicts.get(item['id']) == 'PASS' and item['related_task_id'] in reviews):
                explicit[item['related_task_id']] = item
    rows = []
    for item in raw:
        ident = item['id']
        state = item['state']
        review = ident in reviews
        row = dict(kind='task', task_id=ident, relation='review' if review else item['relation'] or 'linked',
                   state=state, agent=_plain(item['agent'], 64), verification=item['verification'] or 'not_requested')
        for name, field in (('related_task_id', 'related_task_id'), ('reviewed_task_id', 'fix'),
                            ('parent_id', 'parent')):
            if item[field] in ids:
                row[name] = item[field]
        if review:
            row['verdict'] = verdicts.get(ident)
            if ident in signed and not item['blocked']:
                row['review_sha'], row['review_family'] = signed[ident]
        if ident in pending and state == 'succeeded':
            row['awaiting_review'] = True
        reason = None
        if state == 'waiting_for_user':
            reason = 'waiting_for_user'
        elif state in TERMINAL and state not in {'succeeded', 'cancelled'}:
            reason = 'execution_failed'
        elif item['blocked']:
            reason = 'merge_blocked'
        elif review and state == 'succeeded':
            if row['verdict'] in REJECTED:
                reason = 'review_failed'
            elif not row['verdict']:
                reason = 'review_inconclusive'
        elif item['verification'] in {'rejected', 'needs_review', 'rework_required'}:
            reason = 'verification_required'
        if reason and ident in settled:
            row['resolution'] = 'controller'
        elif reason == 'review_failed' and ident in explicit and explicit[ident]['created'] > item['updated']:
            row['resolution'] = 'rereview'
            row['resolved_by'] = explicit[ident]['id']
        elif reason:
            row['attention'] = reason
        rows.append(row)
    return rows, controller[0] if controller else None, policy


def _batch_facts(repo, head, items, features, authors):
    """Report separate facts. A local remote-tracking ref never proves a live push."""
    landed = all(i['state'] == 'landed' for i in items)
    covered = {key for f in features for key in f['inputs']}
    tested = (landed and all(i['id'] in covered for i in items)
              and all(f['state'] == 'passed' and f['checked_sha'] == head for f in features))
    tracking = run_safe_git(repo, 'rev-parse', '--verify', '--quiet', 'refs/remotes/origin/main^{commit}', timeout=3)
    cached = tracking.stdout.strip() if not tracking.returncode else ''
    failed = any(i['state'] == 'failed' for i in items) or any(f['state'] == 'failed' for f in features)
    if not landed or head not in {i['landed_sha'] for i in items}:
        authors = set()
    return dict(tests='passed' if tested else 'failed' if failed else 'unverified',
                origin_main=('matched' if head == cached else 'different') if SHA.fullmatch(cached) else 'unverified',
                authors=authors, is_hub=Path(repo).resolve() == build_info.REPO_DIR.resolve())


def _release(head, tasks, build, *, authors, is_hub, tests, origin_main):
    # Execution state and batch evidence come from different snapshots. Do not expose internal fields.
    reviews = [t for t in tasks if t.get('review_sha') == head]
    review = 'unverified'
    if any(t.get('attention') or t.get('awaiting_review') or t['state'] not in TERMINAL for t in tasks):
        review = 'blocked'
    elif (authors and authors <= {'gpt', 'claude', 'gemini'}
          and any(r['verdict'] == 'PASS' and r['review_family'] and r['review_family'] not in authors
                  for r in reviews)):
        review = 'passed'
    runtime = 'unverified'
    if build and is_hub:
        commit = build.get('commit') or ''
        if build.get('dirty') is True:
            runtime = 'dirty'
        elif build.get('dirty') is False and re.fullmatch(r'[0-9a-f]{12,40}', commit):
            runtime = 'matched' if head.startswith(commit) else 'different'
    return dict(tests=tests, review=review, runtime=runtime, origin_main=origin_main)


def _batch_rows(directory, manifest, task_ids):
    batch = directory.name
    if (manifest.get('batch') != batch or not NAME.fullmatch(batch)
            or not isinstance(manifest.get('items'), list) or not manifest['items']):
        raise ValueError('invalid batch')
    head = stage_head(manifest)
    authors = set()
    items = item_rows(directory, manifest, head, authors=authors)
    features = feature_rows(directory, manifest, head, items)
    covered = {key for f in features for key in f['inputs']}
    rows = [dict(kind='batch', batch=batch, stage_sha=head, state='observed')]
    descriptions = {f['id']: f for f in manifest.get('features', [])}
    for feature in features:
        missing = feature['missing']
        members = list(feature['inputs'])
        source = descriptions[feature['id']]
        details = {key: _plain(source[key], 500) for key in ('expected', 'counterexample') if key in source}
        rows.append(dict(kind='feature', batch=batch, id=feature['id'], action=_plain(feature['action'], 240),
                         state=feature['state'], checked_sha=feature['checked_sha'], target_sha=head,
                         checked_passed=feature['checked_passed'],
                         item_count=len(members), items=members[:20], missing_count=len(missing), missing=missing[:10],
                         **details))
    for item in items:
        for key in ('task_id', 'review_task_id'):
            if item.get(key) not in task_ids:
                item.pop(key, None)
        rows.append(dict(item, kind='item', batch=batch, covered=item['id'] in covered))
    rows[0]['facts'] = _batch_facts(manifest['repo'], head, items, features, authors)
    if stage_head(manifest) != head or json.loads((directory / 'manifest.json').read_text(encoding='utf-8')) != manifest:
        raise ValueError('batch changed')
    return rows


def _deliveries(root, wid, task_ids):
    parent = root / 'deliveries'
    if not parent.is_dir() or parent.is_symlink():
        return []
    rows = []
    for directory in sorted(parent.iterdir()):
        path = directory / 'manifest.json'
        if (not NAME.fullmatch(directory.name) or directory.is_symlink()
                or not path.is_file() or path.is_symlink()):
            continue
        try:
            manifest = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue  # Can't attribute this directory to any particular work item.
        if not isinstance(manifest, dict) or manifest.get('work_item_id') != wid:
            continue
        try:
            rows.extend(_batch_rows(directory, manifest, task_ids))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, HubError, subprocess.SubprocessError):
            rows.append(dict(kind='batch', batch=directory.name, state='unavailable'))
    return rows


def release_line(row, observation=None):
    """Fresh remote and non-Hub runtime observations stay in this controller invocation."""
    checks = row['checks']
    labels = {'passed': '通过', 'failed': '失败', 'blocked': '待处理', 'unverified': '未核实',
              'different': '不一致', 'dirty': '启动时有改动', 'matched': '一致'}
    head = row['stage_sha']
    remote = '未核实（本地缓存' + labels[checks['origin_main']] + '）'
    running = checks['runtime']
    if observation is not None:
        if not isinstance(observation, dict) or observation.get('stage_sha') != head:
            raise HubError('SUMMARY_CHANGED', '交付核对目标有变化，请重新读取当前版本')
        if 'ls_remote' in observation:
            value = observation['ls_remote']
            if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{40}\s+refs/heads/main', value.strip()):
                raise HubError('INVALID_ARGUMENT', '需要本次主控只读查询的唯一 main 引用')
            remote = '主控核对一致' if value.split()[0] == head else '主控核对不一致'
        if 'runtime_sha' in observation:
            commit = observation['runtime_sha']
            if not isinstance(commit, str) or not SHA.fullmatch(commit):
                raise HubError('INVALID_ARGUMENT', '需要实际运行版本的完整提交号')
            if running == 'unverified' or commit != head:
                running = 'matched' if commit == head else 'different'
    return (f"联合测试{labels[checks['tests']]}  独立审核{labels[checks['review']]}  "
            f"推送{remote}  运行版本{labels[running]}")


def check_observations(client, wid, observations):
    """Check just the supplied batches and reject moved or missing snapshots."""
    pending, lines = dict(observations), []
    for page in _pages(client, wid):
        for row in page['rows']:
            if row.get('checks') and row['batch'] in pending:
                observed = pending.pop(row['batch'])
                if not observed:
                    raise HubError('INVALID_ARGUMENT', '缺少本次版本证据')
                lines.append(row['batch'] + '  ' + release_line(row, observed))
        if not pending:
            break
    if pending:
        raise HubError('INVALID_ARGUMENT', '提交证据未能对应本次交付批次')
    return '\n'.join(lines)


def _action(counts, states):
    if states.get('waiting_for_user'):
        return 'intervene'
    if counts['attention']:
        return 'resolve'
    if counts['awaiting_review']:
        return 'review'
    if counts['active']:
        return 'monitor'
    if not counts['batches'] or counts['unavailable_batches']:
        return 'inspect'
    if counts['landed'] != counts['items']:
        return 'deliver'
    if counts['uncovered_items']:
        return 'define'
    if counts['passed_features'] != counts['features']:
        return 'verify'
    return 'confirm'


def summary(service, work_item_id, cursor=None, limit=50):
    if (not isinstance(work_item_id, str) or not work_item_id.strip() or len(work_item_id) > 200
            or type(limit) is not int or not 1 <= limit <= 100
            or (cursor is not None and (not isinstance(cursor, str)
                or not re.fullmatch(r'[0-9a-f]{24}:[0-9]{1,12}', cursor)))):
        raise HubError('INVALID_ARGUMENT', '需要工作项 ID、有效游标及 1–100 的整数 limit')
    tasks, epoch, policy = _task_rows(service.store, work_item_id)
    deliveries = _deliveries(service.root, work_item_id, {row['task_id'] for row in tasks})
    states = dict(Counter(t['state'] for t in tasks))
    counts = dict(tasks=len(tasks), reviews=sum(t['relation'] == 'review' for t in tasks),
                  active=sum(t['state'] not in TERMINAL for t in tasks),
                  attention=sum('attention' in t for t in tasks),
                  open_rejections=sum(t.get('attention') == 'review_failed' for t in tasks),
                  awaiting_review=sum(bool(t.get('awaiting_review')) for t in tasks),
                  batches=sum(r['kind'] == 'batch' for r in deliveries),
                  unavailable_batches=sum(r['state'] == 'unavailable' for r in deliveries),
                  items=sum(r['kind'] == 'item' for r in deliveries),
                  landed=sum(r['state'] == 'landed' for r in deliveries),
                  uncovered_items=sum(r.get('covered') is False for r in deliveries),
                  features=sum(r['kind'] == 'feature' for r in deliveries),
                  passed_features=sum(r['state'] == 'passed' for r in deliveries))
    for batch in deliveries:
        if 'facts' in batch:
            batch['checks'] = _release(batch['stage_sha'], tasks, service.build, **batch.pop('facts'))
    action = _action(counts, states)
    # Never combine pages from different snapshots. Opaque cursor is scoped to this item and revision.
    urgent = [t for t in tasks if 'attention' in t or t.get('awaiting_review')]
    rows = urgent + deliveries + [t for t in tasks if 'attention' not in t and not t.get('awaiting_review')]
    revision = digest([work_item_id, epoch, rows] + ([policy] if policy else []))[:24]
    start = 0
    if cursor:
        key, offset = cursor.split(':')
        if key != revision:
            raise HubError('SUMMARY_CHANGED', '工作项已变化，请从第一页重新读取')
        start = int(offset)
        if not 0 < start < len(rows):
            raise HubError('INVALID_ARGUMENT', '摘要游标超出范围')
    page, used = [], 0
    for row in rows[start:start + limit]:
        size = len(json.dumps(row, ensure_ascii=False).encode())
        if page and used + size > PAGE_BYTES:
            break
        page.append(row)
        used += size
    end = start + len(page)
    return dict(contract_version='1.0', work_item_id=work_item_id, controller_epoch=epoch, totals=counts,
                states=states, next_action=action, recommendation=ACTIONS[action], rows=page,
                next_cursor=f'{revision}:{end}' if end < len(rows) else None,
                **({'batch_policy': policy} if policy else {}))


def _pages(client, wid):
    args = {'work_item_id': wid, 'limit': 100}
    while True:
        page = client.call('get_work_item_summary', args)
        yield page
        if not page['next_cursor']:
            return
        args['cursor'] = page['next_cursor']


def read_handoff(client, wid):
    """Collect the redacted projection. A changed snapshot aborts before any output."""
    pages = _pages(client, wid)
    first = next(pages)
    rows = list(first['rows'])
    for page in pages:
        rows.extend(page['rows'])
    return dict(first, rows=rows, next_cursor=None)


def render_handoff(client, wid):
    """Read all pages, retaining just the current work and the delivery checklist for display."""
    lines = []
    for page in _pages(client, wid):
        if not lines:
            n = page['totals']
            lines.extend([f'工作项 {wid}  主控轮次 {page["controller_epoch"] or "未接管"}',
                          f'任务 {n["tasks"]}  审核 {n["reviews"]}  待处理 {n["attention"]}  '
                          f'待审 {n["awaiting_review"]}  已集成 {n["landed"]}/{n["items"]}  '
                          f'功能通过 {n["passed_features"]}/{n["features"]}',
                          '建议  ' + page['recommendation']])
            if page.get('batch_policy'):
                lines.append('批次设置  ' + json.dumps(page['batch_policy'], ensure_ascii=False, sort_keys=True))
                lines.append(f'耗时与选模  agent-hub report {wid}')
        for row in page['rows']:
            if row['kind'] == 'task':
                if row.get('attention') or row.get('awaiting_review') or row['state'] not in TERMINAL:
                    reason = row.get('attention') or ('awaiting_review' if row.get('awaiting_review') else row['state'])
                    lines.append(f'{LABELS.get(reason, reason)}  {row["task_id"]}  {row["agent"]}')
            elif row['kind'] == 'batch':
                lines.append(f'批次 {row["batch"]}  stage {row.get("stage_sha") or "未确认"}')
                if row.get('checks'):
                    lines.append('  ' + release_line(row))
            else:
                label = row.get('action') or ('缺少联合场景' if row.get('covered') is False else '')
                parts = [row['id'], label, LABELS.get(row['state'], row['state'])]
                if row.get('missing'):
                    parts.append('缺少 ' + ', '.join(row['missing']) + (' 等' if row['missing_count'] > 10 else ''))
                parts.append('验收提交 ' + (row.get('checked_sha') or '无'))
                if row.get('checked_passed') is False and row['state'] != 'failed':
                    parts.append('该次未通过')
                lines.append('  ' + '  '.join(part for part in parts if part))
                for key, title in (('expected', '预期'), ('counterexample', '反例')):
                    if row.get(key):
                        lines.append(f'  {title}  {row[key]}')
    return '\n'.join(lines)
