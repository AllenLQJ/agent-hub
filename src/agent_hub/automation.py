"""Opt-in, device-bound weekly automation. Run as python -m agent_hub.automation."""
import argparse
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .automation_runtime import SAMPLE, Runtime, unique, validate
from .automation_view import render_status
from .calendar_rules import latest_slot

UTC = timezone.utc
FINAL = {'done', 'empty', 'failed'}
KEYS = {'id', 'provider', 'recipe', 'enabled', 'weekday', 'at', 'zone', 'max_attempts', 'billing'}


def read_jobs(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 32768:
        raise ValueError('invalid manifest')
    text = path.read_text(encoding='utf-8')
    blocks = re.findall(r'(?ms)^```json\n(.*?)\n```$', text)
    if len(blocks) != 1:
        raise ValueError('expected one JSON block')
    jobs = json.loads(blocks[0], object_pairs_hook=unique)
    if not isinstance(jobs, list) or not 1 <= len(jobs) <= 32:
        raise ValueError('invalid job list')
    seen = set()
    for job in jobs:
        if (not isinstance(job, dict) or set(job) != KEYS or not isinstance(job['id'], str)
                or not re.fullmatch('[a-z][a-z0-9-]{0,47}', job['id']) or job['id'] in seen
                or type(job['enabled']) is not bool or type(job['max_attempts']) is not int
                or not 1 <= job['max_attempts'] <= 3 or job['billing'] != 'subscription-only'
                or job['zone'] != 'Asia/Shanghai' or type(job['weekday']) is not int
                or not 1 <= job['weekday'] <= 7 or not isinstance(job['at'], str)
                or not re.fullmatch('(?:[01][0-9]|2[0-3]):[0-5][0-9]', job['at'])
                or job['provider'] not in ('codex', 'gemini')
                or job['recipe'] not in ('training', 'demo')):
            raise ValueError('invalid job')
        if job['recipe'] == 'training' and (job['provider'] != 'codex' or job['id'] != 'weekly-training'):
            raise PermissionError('training requires approved Codex recipe')
        seen.add(job['id'])
    return jobs


def atomic(path, obj):
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as f:
        json.dump(obj, f, ensure_ascii=False, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def read(path):
    return json.loads(path.read_text(), object_pairs_hook=unique)


def slot(job, now):
    return latest_slot(now, job['weekday'], job['at'], job['zone'])


class Center:
    def __init__(self, root, manifest, runtime):
        self.root, self.manifest, self.runtime = root, manifest, runtime
        self.pin = root / 'consent.json'

    def fingerprint(self, jobs):
        programs = [self.runtime.programs(job) for job in jobs]
        data = [str(self.manifest.resolve()), jobs, programs]
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def approve(self, expected, now):
        jobs = read_jobs(self.manifest)
        if expected != self.fingerprint(jobs):
            raise PermissionError('review current fingerprint first')
        atomic(self.pin, {'digest': expected, 'since': now.timestamp(), 'jobs': jobs})

    def authorized(self, jobs):
        consent = read(self.pin)
        if self.fingerprint(jobs) != consent['digest'] or jobs != read_jobs(self.manifest):
            raise PermissionError('configuration or runtime changed')
        return consent['since']

    def record(self, path, state):
        atomic(path, state)
        with (self.root / 'events.jsonl').open('a') as out:
            out.write(json.dumps(dict(state, job=path.stem)) + '\n')

    def execute(self, jobs, job, state, path, now):
        attempts = state['attempts']
        if state['status'] in FINAL or state['retry_at'] > now.timestamp():
            return
        if attempts >= job['max_attempts']:
            state['status'] = 'failed'
            self.record(path, state)
            return
        state.update(status='running', last_run=now.isoformat(), attempts=attempts + 1,
                     retry_at=now.timestamp() + 1800)
        self.record(path, state)
        try:
            self.authorized(jobs)
            training = job['recipe'] == 'training'
            packet = self.runtime.fetch() if training else dict(SAMPLE)
            if packet is None:
                result = 'empty'
            else:
                snapshot = packet.pop('snapshot', None)
                self.authorized(jobs)
                answer = validate(self.runtime.analyze(job['provider'], packet))
                self.authorized(jobs)
                result = self.runtime.publish(snapshot, answer) if training else 'done'
                if result not in ('done', 'empty'):
                    raise ValueError('unverified result')
            state.update(status=result, retry_at=0)
            state.pop('error', None)
        except Exception as exc:
            state.update(status='failed' if attempts + 1 >= job['max_attempts'] else 'retry',
                         retry_at=now.timestamp() + 900 * (attempts + 1), error=type(exc).__name__)
        self.record(path, state)

    def rows(self, now, tick=False):
        jobs = read_jobs(self.manifest)
        # Tick is cheap between due slots. Verify all executable bytes immediately
        # before dispatch and again before publication, not every minute.
        since = read(self.pin)['since'] if tick else self.authorized(jobs)
        if tick and read(self.pin)['jobs'] != jobs:
            raise PermissionError('configuration changed')
        rows = []
        for job in jobs:
            path = self.root / (job['id'] + '.state')
            current = slot(job, now)
            state = read(path) if path.exists() else {}
            if tick and job['enabled'] and current.timestamp() >= since:
                if state.get('slot', 0) < current.timestamp():
                    state = dict(slot=current.timestamp(), status='idle', attempts=0, retry_at=0)
                if state['slot'] == current.timestamp():
                    self.execute(jobs, job, state, path, now)
            following = current + timedelta(days=7)
            row = dict(job, **state)
            if row.get('last_run'):
                row['last_run'] = datetime.fromisoformat(row['last_run']).astimezone(current.tzinfo).isoformat()
            row.setdefault('status', 'idle')
            row.setdefault('attempts', 0)
            if row['status'] in ('running', 'retry'):
                following = datetime.fromtimestamp(row['retry_at'], current.tzinfo)
            row['next_run'] = following.isoformat() if job['enabled'] else '—'
            rows.append(row)
        return rows


def main():
    import fcntl

    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('inspect', 'approve', 'status', 'tick', 'check', 'probe'))
    parser.add_argument('--digest')
    args = parser.parse_args()
    os.umask(0o077)
    home = Path.home()
    root = home / '.agent-hub/automation'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink() or root.stat().st_mode & 0o077 or root.stat().st_uid != os.getuid():
        raise PermissionError('private state required')
    manifest = home / 'kb/生活与健康/健身训练/自动化中心.md'
    rt = Runtime(home)
    center = Center(root, manifest, rt)
    with (root / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        now = datetime.now(UTC)
        jobs = read_jobs(manifest)
        if args.action == 'inspect':
            print(json.dumps(jobs), center.fingerprint(jobs))
        elif args.action == 'approve':
            center.approve(args.digest, now)
        elif args.action == 'probe':
            center.authorized(jobs)
            print(json.dumps(rt.analyze('codex', SAMPLE), ensure_ascii=False))
        elif args.action == 'check':
            center.authorized(jobs)
            print('Bridge preview OK' if rt.fetch(check=True) else 'Bridge empty OK')
        else:
            rows = center.rows(now, tick=args.action == 'tick')
            print(render_status(rows))
            if any(row['status'] in ('retry', 'failed') and row['enabled'] for row in rows):
                return 1
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except BlockingIOError:
        raise SystemExit('busy') from None
    except Exception as exc:
        raise SystemExit('Automation blocked: ' + type(exc).__name__) from None
