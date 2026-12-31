"""Opt-in, device-bound scheduled automation. Run as python -m agent_hub.automation."""
import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .automation_cli import POLICY, ApprovalChanged
from .automation_runtime import REPLAYED, SAMPLE, Runtime, unique, validate
from .automation_view import render_status
from .calendar_rules import latest_daily_slot, latest_slot

UTC = timezone.utc
FINAL = {'done', 'empty', 'failed'}
KEYS = {'id', 'provider', 'recipe', 'enabled', 'weekday', 'at', 'zone', 'max_attempts', 'billing'}


def read_jobs(path, *, daily=False):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 32768:
        raise ValueError('invalid manifest')
    text = path.read_text(encoding='utf-8')
    blocks = re.findall(r'(?ms)^```json\n(.*?)\n```$', text)
    if len(blocks) != 1:
        raise ValueError('expected one JSON block')
    jobs = json.loads(blocks[0], object_pairs_hook=unique)
    if not isinstance(jobs, list) or not 1 <= len(jobs) <= 32:
        raise ValueError('invalid job list')
    if daily and (len(jobs) != 1 or path.stat().st_mode & 0o077 or path.stat().st_uid != os.getuid()):
        raise PermissionError('one private local daily job required')
    seen = set()
    for job in jobs:
        if (not isinstance(job, dict) or set(job) != KEYS or not isinstance(job['id'], str)
                or not re.fullmatch('[a-z][a-z0-9-]{0,47}', job['id']) or job['id'] in seen
                or type(job['enabled']) is not bool or type(job['max_attempts']) is not int
                or not 1 <= job['max_attempts'] <= 3 or job['billing'] != 'subscription-only'
                or job['zone'] != 'Asia/Shanghai'
                or not isinstance(job['at'], str)
                or not re.fullmatch('(?:[01][0-9]|2[0-3]):[0-5][0-9]', job['at'])
                or job['provider'] not in ('codex', 'gemini')
                or job['recipe'] not in ('training', 'demo', 'reconcile')):
            raise ValueError('invalid job')
        if daily:
            if (job['recipe'] != 'reconcile' or job['id'] != 'daily-review' or job['provider'] != 'codex'
                    or job['weekday'] is not None or job['max_attempts'] > 2):
                raise PermissionError('daily review policy')
        elif (job['recipe'] == 'reconcile' or type(job['weekday']) is not int
              or not 1 <= job['weekday'] <= 7):
            raise ValueError('weekly policy')
        if job['recipe'] == 'training' and (job['provider'] != 'codex' or job['id'] != 'weekly-training'):
            raise PermissionError('training requires approved Codex recipe')
        seen.add(job['id'])
    return jobs


def atomic(path, obj):
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as f:
        json.dump(obj, f, ensure_ascii=False, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def read(path):
    return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique)


def slot(job, now):
    if job['recipe'] == 'reconcile':
        return latest_daily_slot(now, job['at'], job['zone'])
    return latest_slot(now, job['weekday'], job['at'], job['zone'])


def cli_names(jobs):
    return ['codex', 'agy'] if any(j['provider'] == 'codex' for j in jobs) else ['agy']


class Center:
    def __init__(self, root, manifest, runtime, *, daily=False):
        self.daily = daily
        self.root, self.manifest, self.runtime = root, manifest, runtime
        self.pin = root / 'consent.json'

    def fingerprint(self, jobs):
        programs = [self.runtime.programs(job) for job in jobs]
        # Only the parsed job block is executable. Editing surrounding notes is harmless.
        data = [str(self.manifest.resolve()), jobs, programs]
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def approve(self, expected, now):
        jobs = read_jobs(self.manifest, daily=self.daily)
        if expected != self.fingerprint(jobs):
            raise PermissionError('review current fingerprint first')
        previous = read(self.pin) if self.pin.exists() else {'jobs': [], 'since': {}}
        # Explicit policy changes preserve activation for unchanged jobs.
        since = {j['id']: previous['since'][j['id']] if j in previous['jobs'] else now.timestamp()
                 for j in jobs}
        with self.runtime.cli.session():
            self.runtime.cli.verify(cli_names(jobs))
            if expected != self.fingerprint(jobs) or jobs != read_jobs(self.manifest, daily=self.daily):
                raise ApprovalChanged()
            self.runtime.cli.verify(advance=True)
        atomic(self.pin, {'digest': expected, 'since': since, 'jobs': jobs})

    def authorized(self, jobs):
        # Do not even probe the clients for an unapproved policy. Reading the
        # signed native programs may take seconds, so recheck before using data.
        self._approved_since(jobs)
        self.runtime.cli.verify(cli_names(jobs), required=True)
        return self._approved_since(jobs)

    def _approved_since(self, jobs):
        try:
            consent = read(self.pin)
            if (consent['jobs'] == jobs == read_jobs(self.manifest, daily=self.daily)
                    and self.fingerprint(jobs) == consent['digest']):
                return consent['since']
        except (OSError, ValueError, KeyError) as exc:
            raise ApprovalChanged('approval unavailable') from exc
        raise ApprovalChanged('configuration or runtime changed')

    def record(self, path, state):
        atomic(path, state)
        with (self.root / 'events.jsonl').open('a', encoding='utf-8') as out:
            out.write(json.dumps(dict(state, job=path.stem)) + '\n')

    def execute(self, jobs, job, state, path, now, started):
        if state['status'] in FINAL or state['retry_at'] > now.timestamp():
            return
        with self.runtime.cli.session():
            self._dispatch(jobs, job, state, path, now, started)

    def _dispatch(self, jobs, job, state, path, now, started):
        attempts = state['attempts']
        self.authorized(jobs)
        if attempts >= job['max_attempts']:
            state['status'] = 'failed'
            self.record(path, state)
            return
        self.runtime.cli.verify(advance=True, required=True)
        previous = dict(state)
        state.update(status='running', last_run=now.isoformat(), attempts=attempts + 1,
                     retry_at=now.timestamp() + 1800)
        self.record(path, state)
        try:
            self.authorized(jobs)
            if self.daily:
                counts = self.runtime.reconcile(lambda: self.authorized(jobs))
                state.update(status='done', retry_at=0, counts=counts)
                state.pop('error', None)
                # Do not transform a receipt logging failure into a repeated application.
            else:
                training = job['recipe'] == 'training'
                packet = self.runtime.fetch() if training else dict(SAMPLE)
                if packet is REPLAYED:
                    result = 'done'
                elif packet is None:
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
        except ApprovalChanged:
            self.record(path, previous)
            raise
        except Exception as exc:
            failed_at = now.timestamp() + (time.monotonic() - started)
            state.update(status='failed' if attempts + 1 >= job['max_attempts'] else 'retry',
                         retry_at=failed_at + 900 * (attempts + 1), error=type(exc).__name__)
        self.record(path, state)

    def rows(self, now, tick=False):
        started = time.monotonic()
        jobs = read_jobs(self.manifest, daily=self.daily)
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
            activation = since[job['id']]
            if state.get('slot', 0) < activation:
                state = {}
            if tick and job['enabled'] and current.timestamp() >= activation:
                if state.get('slot', 0) < current.timestamp():
                    state = dict(slot=current.timestamp(), status='idle', attempts=0, retry_at=0)
                if state['slot'] == current.timestamp():
                    self.execute(jobs, job, state, path, now, started)
                    # The daily caller may wake only once. On stale evidence or invalid
                    # answers rerun preparation once, never reuse an old decision.
                    if (self.daily and state['status'] == 'retry'
                            and state.get('error') in ('ValueError', 'JSONDecodeError', 'ReviewRejected')):
                        state['retry_at'] = 0
                        self.execute(jobs, job, state, path, now, started)
            following = current + timedelta(days=1 if self.daily else 7)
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
    parser.add_argument('--daily', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    home = Path.home()
    root = home / '.agent-hub/automation'
    if args.daily:
        root = root / 'daily'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink() or root.stat().st_mode & 0o077 or root.stat().st_uid != os.getuid():
        raise PermissionError('private state required')
    manifest = home / 'kb/生活与健康/健身训练/自动化中心.md'
    if args.daily:
        manifest = root / 'jobs.md'
    rt = Runtime(home)
    center = Center(root, manifest, rt, daily=args.daily)
    with (root / 'lock').open('a') as lock, rt.cli.session():
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        now = datetime.now(UTC)
        jobs = read_jobs(manifest, daily=args.daily)
        if args.action == 'inspect':
            versions = rt.cli.verify(cli_names(jobs))
            policy = {name: dict(identifier=identifier, team=team, minimum=minimum, version=versions[name])
                      for name, (identifier, team, minimum) in POLICY.items() if name in versions}
            print(json.dumps({'Developer ID + hardened runtime': policy}), file=sys.stderr)
            print(json.dumps(jobs), center.fingerprint(jobs))
        elif args.action == 'approve':
            center.approve(args.digest, now)
        elif args.daily and args.action in ('check', 'probe'):
            center.authorized(jobs)
            if args.action == 'probe':
                rt.review_probe()
            print('Daily synthetic probe OK' if args.action == 'probe' else 'Daily authorization OK')
        elif args.action == 'probe':
            if not any(j['provider'] == 'codex' and j['enabled'] for j in jobs):
                raise PermissionError('no active Codex recipe')
            center.authorized(jobs)
            print(json.dumps(rt.analyze('codex', SAMPLE), ensure_ascii=False))
        elif args.action == 'check':
            if not any(j['recipe'] == 'training' and j['enabled'] for j in jobs):
                raise PermissionError('no active training recipe')
            center.authorized(jobs)
            print('Bridge preview OK' if rt.fetch(check=True) else 'Bridge empty OK')
        else:
            rows = center.rows(now, tick=args.action == 'tick')
            print(render_status(rows))
            for row in rows:
                if 'counts' in row:
                    print(json.dumps(row['counts'], sort_keys=True))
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
