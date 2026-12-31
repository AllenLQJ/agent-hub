"""Opt-in, device-bound scheduled automation. Run as python -m agent_hub.automation."""
import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .automation_alerts import notify_mac, observe
from .automation_cli import POLICY, ApprovalChanged, SignatureRejected, IncompatibleCLI, VersionRollback, InvalidWatermark
from .automation_health import current_status, read_receipt as read, slot
from .automation_runtime import REPLAYED, SAMPLE, ReaderUnavailable, Runtime, transient_transport, unique, validate
from .automation_view import STAGES, render_status, safe_reason

UTC = timezone.utc
KEYS = {'id', 'provider', 'recipe', 'enabled', 'weekday', 'at', 'zone', 'max_attempts', 'billing'}


def read_jobs(path, *, daily=False):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 32768:
        raise ValueError('invalid manifest')
    if daily and (path.stat().st_mode & 0o077 or path.stat().st_uid != os.getuid()):
        raise PermissionError('private manifest required')
    text = path.read_text(encoding='utf-8')
    blocks = re.findall(r'(?ms)^```json\n(.*?)\n```$', text)
    if len(blocks) != 1:
        raise ValueError('expected one JSON block')
    jobs = json.loads(blocks[0], object_pairs_hook=unique)
    return validate_jobs(jobs, daily)


def validate_jobs(jobs, daily):
    if not isinstance(jobs, list) or not 1 <= len(jobs) <= 32:
        raise ValueError('invalid job list')
    if daily and len(jobs) != 1:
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


def block_reason(exc):
    if isinstance(exc, ReaderUnavailable):
        return 'reader'
    if isinstance(exc, SignatureRejected):
        return 'signature'
    if isinstance(exc, (IncompatibleCLI, VersionRollback, InvalidWatermark)):
        return 'version'
    return 'approval'


def cli_names(jobs):
    return ['codex', 'agy'] if any(j['provider'] == 'codex' for j in jobs) else ['agy']


def failure_reason(phase, exc):
    if isinstance(exc, ApprovalChanged):
        return phase + '.approval'
    if isinstance(exc, PermissionError):
        return phase + '.permission'
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return phase + '.timeout'
    if transient_transport(exc):
        return phase + '.connection'
    if isinstance(exc, (ValueError, UnicodeError)):
        return phase + '.validation'
    return phase


class Center:
    def __init__(self, root, manifest, runtime, *, daily=False, notify=None):
        self.notify = notify
        self.last_rows = []
        self.problem = None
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
        except ReaderUnavailable:
            raise
        except (OSError, ValueError, KeyError) as exc:
            raise ApprovalChanged('approval unavailable') from exc
        raise ApprovalChanged('configuration or runtime changed')

    def record(self, path, state):
        atomic(path, state)
        with (self.root / 'events.jsonl').open('a', encoding='utf-8') as out:
            out.write(json.dumps(dict(state, job=path.stem)) + '\n')

    def _dispatch(self, jobs, job, state, path, now, started):
        attempts = state['attempts']
        self.authorized(jobs)
        if attempts >= job['max_attempts']:
            state.update(status='failed', retry_at=0, error='limit')
            self.record(path, state)
            return
        self.runtime.cli.verify(advance=True, required=True)
        previous = dict(state)
        state.pop('error', None)
        state.update(status='running', last_run=now.isoformat(), attempts=attempts + 1,
                     retry_at=now.timestamp() + 1800)
        self.record(path, state)
        phase = 'approval'

        def stage(name):
            nonlocal phase
            phase = name

        def retry_primary():
            # The prepared batch lives only in memory. Never restart prepare
            # to recover from a timeout and never reuse it for a later slot.
            if state['attempts'] >= job['max_attempts']:
                return False
            time.sleep(2)
            self.authorized(jobs)
            retry = now + timedelta(seconds=time.monotonic() - started)
            if slot(job, retry).timestamp() != state['slot']:
                return False
            state.update(attempts=state['attempts'] + 1, last_run=retry.isoformat(),
                         retry_at=retry.timestamp() + 1800)
            self.record(path, state)
            return True

        try:
            self.authorized(jobs)
            if self.daily:
                phase = 'prepare'
                counts = self.runtime.reconcile(lambda: self.authorized(jobs), stage, retry_primary=retry_primary)
                state.update(status='done', retry_at=0, counts=counts)
            else:
                training = job['recipe'] == 'training'
                phase = 'review'
                packet = self.runtime.fetch() if training else dict(SAMPLE)
                if packet is REPLAYED:
                    result = 'done'
                elif packet is None:
                    result = 'empty'
                else:
                    snapshot = packet.pop('snapshot', None)
                    phase = 'approval'
                    self.authorized(jobs)
                    phase = 'model'
                    answer = validate(self.runtime.analyze(job['provider'], packet))
                    phase = 'approval'
                    self.authorized(jobs)
                    phase = 'publish'
                    result = self.runtime.publish(snapshot, answer) if training else 'done'
                    if result not in ('done', 'empty'):
                        raise ValueError('unverified result')
                state.update(status=result, retry_at=0)
        except Exception as exc:
            # Only a validated incremental training snapshot (or demo) can be
            # regenerated before publication. Daily preparation can book entries.
            if phase == 'approval' or (phase == 'model' and isinstance(exc, ApprovalChanged)):
                self.record(path, previous)
                raise
            state.update(status='failed', retry_at=0, error=failure_reason(phase, exc))
            if phase == 'model' and transient_transport(exc) and attempts + 1 < job['max_attempts']:
                failed_at = now.timestamp() + (time.monotonic() - started)
                state.update(status='retry', error='model_timeout',
                             retry_at=failed_at + 900 * (attempts + 1))
        self.record(path, state)

    def _schedule(self):
        if self.pin.is_symlink() or not self.pin.is_file():
            raise ApprovalChanged()
        consent = read(self.pin)
        jobs = validate_jobs(consent['jobs'], self.daily)
        since = consent['since']
        if (not re.fullmatch('[a-f0-9]{64}', consent['digest'])
                or set(since) != {job['id'] for job in jobs}
                or any(type(t) not in (int, float) or not math.isfinite(t) or t < 0
                       for t in since.values())):
            raise ApprovalChanged()
        return jobs, since

    def _advance(self, jobs, job, path, state, status, stamp, now, started):
        if status in ('waiting', 'overdue'):
            state = dict(slot=stamp, status='idle', attempts=0, retry_at=0)
        if status in ('waiting', 'overdue', 'retry') and state['retry_at'] <= now.timestamp():
            with self.runtime.cli.session():
                self._dispatch(jobs, job, state, path, now, started)
        elif status == 'unknown' and state.get('status') in ('running', 'retry'):
            if state['slot'] < stamp:
                state = dict(slot=stamp, attempts=0)
            state.update(status='failed', retry_at=0, error='interrupted')
            self.record(path, state)
        return state

    def _row(self, job, current, state, status, reason):
        following = current + timedelta(days=1 if self.daily else 7)
        attempts = state.get('attempts', 0)
        row = dict(job, status=status, attempts=attempts if type(attempts) is int else 0, error=reason)
        for key in ('slot', 'retry_at'):
            if key in state:
                row[key] = state[key]
        if state.get('last_run'):
            row['last_run'] = datetime.fromisoformat(state['last_run']).astimezone(current.tzinfo).isoformat()
        if isinstance(state.get('counts'), dict):
            row['counts'] = {key: state['counts'][key]
                             for key in ('reviewed', 'confirm', 'notified', 'partial', 'empty_scan')
                             if type(state['counts'].get(key)) is int}
        if status in ('running', 'retry', 'retry_overdue'):
            following = datetime.fromtimestamp(state['retry_at'], current.tzinfo)
        elif status in ('waiting', 'overdue', 'blocked'):
            following = current
        row['next_run'] = following.isoformat() if job['enabled'] else '—'
        return row

    def rows(self, now, tick=False):
        self.last_rows = []
        self.problem = None
        started = time.monotonic()
        jobs, since = self._schedule()
        problem = None
        try:
            if jobs != read_jobs(self.manifest, daily=self.daily):
                raise ApprovalChanged()
            if not tick:
                self.authorized(jobs)
        except Exception as exc:
            problem = exc

        if problem:
            self.problem = block_reason(problem)
        rows = []
        # A shared signing failure can block all 32 jobs. Reserve each marker
        # independently but request the fixed system message just once per tick.
        notified = False

        def notify_once():
            nonlocal notified
            if not notified:
                notified = True
                self.notify()

        failure = problem
        for job in jobs:
            current = slot(job, now)
            stamp = current.timestamp()
            activation = since[job['id']]
            due = job['enabled'] and stamp >= activation
            path = self.root / (job['id'] + '.state')
            marker = path.with_suffix('.health')
            state = {}
            reading_state = True
            try:
                state = read(path, missing_ok=True)
                if state is None:
                    state = {}
                elif not state:
                    # An empty receipt could conceal a completed submission.
                    raise ValueError('invalid empty state')
                status = current_status(job, state, activation, now)
                reading_state = False
                if problem and status in ('waiting', 'overdue', 'retry'):
                    raise problem
                if tick and due:
                    state = self._advance(jobs, job, path, state, status, stamp, now, started)
                    status = current_status(job, state, activation, now)
                if (state.get('slot') != stamp or not due) and status not in ('running', 'unknown'):
                    state = {}
                # Record and presentation failures are distinct from approval
                # failures, including a damaged notification marker on status.
                reading_state = True
                reason = state.get('error')
                if not tick and status in ('waiting', 'overdue', 'retry'):
                    incident = read(marker, missing_ok=True) or {}
                    if incident.get('slot') == stamp and incident.get('status') == 'blocked':
                        status, reason = 'blocked', incident.get('reason')
                    elif status == 'retry' and now.timestamp() >= state['retry_at'] + 600:
                        status = 'retry_overdue'
                reason = safe_reason(reason)
                row = self._row(job, current, state, status, reason)
            except Exception as exc:
                failure = failure or exc
                status, reason = 'blocked', 'state' if reading_state else block_reason(exc)
                row = self._row(job, current, {}, status, reason)
            if tick and due:
                observe(marker, stamp, status, reason,
                        notify_once if self.notify is not None else None)
            rows.append(row)
        self.last_rows = rows
        if tick and failure:
            raise failure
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
    center = Center(root, manifest, rt, daily=args.daily,
                    notify=notify_mac if args.action == 'tick' else None)
    with (root / 'lock').open('a') as lock, rt.cli.session():
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        now = datetime.now(UTC)
        if args.action in ('status', 'tick'):
            try:
                rows = center.rows(now, tick=args.action == 'tick')
            except Exception:
                if center.last_rows:
                    print(render_status(center.last_rows))
                print('自动化阻塞，请检查核准、签名与本机状态', file=sys.stderr)
                return 2
            print(render_status(rows))
            for row in rows:
                if 'counts' in row:
                    print(json.dumps(row['counts'], sort_keys=True))
            if center.problem:
                print(STAGES[center.problem] + '未通过，请核对授权与本机组件', file=sys.stderr)
                return 2
            if any(row['status'] == 'blocked' for row in rows):
                return 2
            return int(any(row['status'] in ('retry', 'retry_overdue', 'failed', 'unknown', 'overdue', 'partial', 'empty_scan')
                           for row in rows))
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
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except BlockingIOError:
        raise SystemExit('busy') from None
    except Exception:
        raise SystemExit('自动化阻塞，请检查核准、签名与本机状态') from None
