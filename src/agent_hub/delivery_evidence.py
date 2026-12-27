"""Read-only projection of frozen batch items and SHA-bound feature checks."""
import hashlib
import json
import re

from .review_verdict import review_verdict
from .workspaces import run_safe_git

POLICY_VERSION = 2  # Changing sandbox or landing rules invalidates old authorizations.
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')
SHA = re.compile(r'[0-9a-f]{40}')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def item_digest(manifest, item):
    return digest([POLICY_VERSION, manifest['repo'], 'refs/heads/' + manifest['stage'],
                   manifest['work_item_id'], item])


def plan_digest(manifest):
    return digest([POLICY_VERSION, manifest])


def checks_passed(commands, entry):
    checks = entry.get('checks')
    return (entry.get('passed') is True and bool(commands) and isinstance(checks, list) and len(checks) == len(commands)
            and all(isinstance(c, dict) and c.get('command') == command
                    and type(c.get('exit_code')) is int and c['exit_code'] == 0
                    for c, command in zip(checks, commands)))


def certified_verdict(review, commit):
    """A cached verdict needs both the original full-answer decision and its matching line."""
    if review.get('verified_sha') != commit or not review.get('task_id'):
        return None
    text = review.get('verdict_line') if review.get('answer_truncated') else review.get('answer')
    if not isinstance(text, str):
        return None
    verdict, _ = review_verdict(text.splitlines(), commit=commit)
    return verdict if verdict == review.get('verdict') else None


def proven(item, fingerprint, commit, record):
    """An approved candidate alone says nothing about its presence in the stage."""
    if (record.get('digest') != fingerprint or record.get('commit') != commit
            or not checks_passed(item['checks'], record.get('acceptance') or {})):
        return False
    return not item['core'] or certified_verdict(record.get('review') or {}, commit) == 'PASS'


def records(path):
    if path.is_symlink():
        raise ValueError('交付证据不能是符号链接')
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    rows = data.get('records') if isinstance(data, dict) else None
    if not isinstance(rows, dict) or any(not SHA.fullmatch(sha) or not isinstance(row, dict)
                                        for sha, row in rows.items()):
        raise ValueError('交付证据格式无效')
    return rows


def stage_head(manifest):
    stage = manifest['stage']
    if not re.fullmatch(r'stage/[A-Za-z0-9][A-Za-z0-9._/-]*', stage):
        raise ValueError('stage 无效')
    repo = manifest['repo']
    ref = 'refs/heads/' + stage
    if run_safe_git(repo, 'symbolic-ref', '-q', ref, timeout=3).returncode != 1:
        raise ValueError('stage 引用不可用或为符号引用')
    result = run_safe_git(repo, 'rev-parse', '--verify', '--quiet', '--end-of-options',
                          ref + '^{commit}', timeout=3)
    head = result.stdout.strip()
    if result.returncode or not SHA.fullmatch(head):
        raise ValueError('找不到 stage 提交')
    return head


def item_rows(directory, manifest, head, *, authors=None):
    """Validate membership against Git. One small history scan serves even a large batch."""
    repo = manifest['repo']
    history = run_safe_git(repo, 'rev-list', '--max-count=4096', head, timeout=5, check=True)
    ancestors = set(history.stdout.splitlines())
    result = []
    for item in manifest['items']:
        ident = item['id']
        if not NAME.fullmatch(ident) or type(item['core']) is not bool:
            raise ValueError('条目编号无效')
        fingerprint = item_digest(manifest, item)
        rows = records(directory / f'item-{ident}.json')
        row = dict(id=ident, core=item['core'], state='pending', landed_sha=None, checked_sha=None)
        for sha, entry in reversed(rows.items()):
            if entry.get('digest') != fingerprint:
                continue
            ok = proven(item, fingerprint, sha, entry)
            if 'candidate_sha' not in row:
                check = entry.get('acceptance') or {}
                review = entry.get('review') or {}
                verdict = review.get('verdict')
                state = 'pending'
                if ok:
                    state = 'approved'
                elif check.get('passed') is False:
                    state = 'failed'
                elif check.get('passed') is True:
                    state = 'rejected' if verdict == 'FAIL' else 'inconclusive' if verdict else 'awaiting_review'
                row.update(state=state, candidate_sha=sha, checked_sha=sha if check.get('checks') else None,
                           task_id=entry.get('task_id'), review_task_id=review.get('task_id'))
            if not ok:
                continue
            if sha not in ancestors:
                match = run_safe_git(repo, 'merge-base', '--is-ancestor', sha, head, timeout=3)
                if match.returncode == 1:
                    continue
                if match.returncode:
                    raise ValueError('无法核实条目与 stage 的祖先关系')
            row['landed_sha'] = sha
            if authors is not None:
                families = set(entry.get('authors', [])) | set(item.get('authors', []))
                authors.update(families or {'unknown'})
            if row['candidate_sha'] == sha:
                row['state'] = 'landed'
            break
        result.append(row)
    return result


def feature_rows(directory, manifest, head, items, incoming=None):
    """A feature is current only for the same inputs, frozen plan and actual integration commit."""
    included = {r['id']: r['landed_sha'] for r in items if r.get('landed_sha')}
    if incoming:
        included[incoming] = head
    fingerprint = plan_digest(manifest)
    result = []
    for feature in manifest.get('features', []):
        ident = feature['id']
        if (not NAME.fullmatch(ident) or not isinstance(feature.get('items'), list) or not feature['items']
                or any(not NAME.fullmatch(name) for name in feature['items'])):
            raise ValueError('功能编号无效')
        inputs = {key: included.get(key) for key in feature['items']}
        missing = [key for key, sha in inputs.items() if not sha]
        rows = records(directory / f'feature-{ident}.json')
        last = next((sha for sha, r in reversed(rows.items()) if r.get('digest') == fingerprint), None)
        entry = rows.get(head, {})
        current = (entry.get('digest') == fingerprint and entry.get('inputs') == inputs
                   and entry.get('commit') == head)
        if missing:
            state = 'incomplete'
        elif not current:
            state = 'stale' if last else 'unverified'
        else:
            state = 'passed' if checks_passed(feature['checks'], entry) else 'failed'
        checked = head if current else last
        proof = rows.get(checked)
        passed = (proof.get('commit') == checked and checks_passed(feature['checks'], proof)) if proof else None
        result.append(dict(id=ident, action=feature['action'], state=state, inputs=inputs, missing=missing,
                           checked_sha=checked, checked_passed=passed, target_sha=head))
    return result
