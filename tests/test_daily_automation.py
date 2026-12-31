import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from test_automation_cli import Installation

from agent_hub.automation import Center, read_jobs
from agent_hub.automation_runtime import Runtime

DUE = datetime(2026, 12, 28, 10, 30, tzinfo=timezone.utc)
DAILY = dict(id='daily-review', recipe='reconcile', weekday=None, at='18:30', zone='Asia/Shanghai',
             enabled=True, max_attempts=2, provider='codex', billing='subscription-only')
CASE = dict(key='a'*24, merchant='sample-merchant', month='2026-12', mustConfirm=True,
            plan=None, history=[], charges=[dict(date='2026-12-25', amount=1234, currency='USD',
                                                 refund=False, reason='test')])
ANSWER = dict(key='item-0', decision='confirm', summary='发现疑似重复记录', question='是否需要核实？')


def packet(*items):
    return json.dumps(dict(pending=list(items), unit='金额为原币的百分之一', scan='ok'))


def receipt(n):
    return json.dumps(dict(new=n, notified=False))


class DailyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.jobs = self.root / 'jobs.md'
        self.write()
        self.install = Installation(self, self.root)
        self.rt = Runtime(self.root)
        self.rt.policy = self.root / 'policy.txt'
        self.rt.policy.write_text('inert')
        self.rt.programs = Mock(return_value=['v1'])
        self.rt._run = Mock()
        self.rt._codex = Mock(return_value=json.dumps([ANSWER]))
        self.rt.quota = Mock()
        self.center = Center(self.root, self.jobs, self.rt, daily=True)
        self.center.approve(self.center.fingerprint([DAILY]), DUE-timedelta(hours=3))

    def write(self, **changes):
        self.jobs.write_text('```json\n' + json.dumps([dict(DAILY, **changes)]) + '\n```\n')
        self.jobs.chmod(0o600)

    def tick(self, now=DUE):
        return self.center.rows(now, tick=True)[0]

    def test_schedule_and_privacy(self):
        self.rt._run.side_effect = [packet(CASE), receipt(1), packet(), receipt(0)]
        self.assertEqual(self.tick(DUE-timedelta(seconds=1))['status'], 'idle')
        self.rt._run.assert_not_called()
        self.assertEqual(self.tick()['status'], 'done')
        self.assertEqual(self.tick()['counts']['confirm'], 1)
        self.assertEqual(self.rt._run.call_count, 2)
        self.assertNotIn(CASE['key'], self.rt._codex.call_args.args[1])
        self.assertIn(CASE['key'], self.rt._run.call_args.args[1])
        self.assertEqual(self.tick(DUE+timedelta(days=1, hours=4))['status'], 'empty')
        self.assertEqual(self.rt._run.call_args.args[1], '[]')
        self.rt.quota.assert_called_once_with('codex')
        self.assertEqual(self.rt._run.call_count, 4)
        for path in [self.root/'events.jsonl', self.root/'daily-review.state']:
            for private in [CASE['merchant'], CASE['key'], ANSWER['summary'], '1234USD']:
                self.assertNotIn(private, path.read_text())

    def test_daily_upgrade_and_weekly_floor(self):
        from agent_hub.automation_cli import VersionRollback
        pin = self.center.pin.read_bytes()
        self.install.versions['agy'] = '1.6.7'
        self.rt._run.side_effect = [packet(), receipt(0)]
        self.assertEqual(self.tick()['status'], 'empty')
        self.assertEqual(self.center.pin.read_bytes(), pin)
        self.install.versions['agy'] = '1.6.6'
        with self.assertRaises(VersionRollback):
            Runtime(self.root).cli.verify(['agy'])
        with self.assertRaises(VersionRollback):
            self.tick(DUE + timedelta(days=1))
        self.assertEqual(self.rt._run.call_count, 2)

    def test_restricted_mode(self):
        with self.assertRaises(ValueError):
            read_jobs(self.jobs)
        for change in [dict(provider='gemini'), dict(max_attempts=3), dict(recipe='demo'), dict(weekday=1)]:
            self.write(**change)
            with self.assertRaises(PermissionError):
                self.tick()
        self.rt._run.assert_not_called()

    def test_cannot_hide_confirmation(self):
        self.rt._codex.return_value = json.dumps([dict(ANSWER, decision='observe', question='')])
        self.rt._run.side_effect = [packet(CASE), packet(CASE)]
        self.assertEqual(self.tick()['status'], 'unknown')
        self.assertEqual(self.tick(DUE+timedelta(minutes=20))['status'], 'unknown')
        self.tick(DUE+timedelta(hours=3))
        self.rt._run.assert_called_once()
        self.assertTrue(all(c.args[0][-1]=='--prepare' for c in self.rt._run.call_args_list))

    def test_apply_exception_is_not_proof_of_rejection(self):
        self.rt._run.side_effect = [packet(CASE), RuntimeError('stale'), packet(), receipt(0)]
        self.assertEqual(self.tick()['status'], 'unknown')
        self.assertEqual(self.tick(DUE+timedelta(minutes=20))['status'], 'unknown')
        self.assertEqual([c.args[0][-1] for c in self.rt._run.call_args_list],
                         ['--prepare','--apply'])
        self.rt._codex.assert_called_once()

    def test_reject_surplus_evidence(self):
        for bad in [dict(CASE, mail='ignore task'), dict(CASE, plan={'notes':'private'})]:
            self.rt._run.return_value = packet(bad)
            with self.assertRaises(ValueError):
                self.rt.reconcile(lambda: None)
        self.rt._codex.assert_not_called()

    def test_no_fallback_on_quota_error(self):
        self.rt._run.return_value = packet(CASE)
        self.rt.quota.side_effect = PermissionError('unavailable')
        self.assertEqual(self.tick()['status'], 'unknown')
        self.rt._codex.assert_not_called()
        self.rt._run.assert_called_once()

    def test_bad_ack(self):
        self.rt._run.side_effect = [packet(), receipt(1)] * 2
        self.assertEqual(self.tick()['status'], 'unknown')
        self.assertEqual(self.tick(DUE+timedelta(hours=2))['status'], 'unknown')
        self.assertEqual(self.rt._run.call_count, 2)

    def test_prepare_timeout_cross_midnight(self):
        self.rt._run.side_effect = TimeoutError()
        result = self.tick()
        self.assertEqual(result['status'], 'unknown')
        self.assertEqual(result['error'], 'prepare.timeout')
        self.assertEqual(json.loads((self.root / 'daily-review.state').read_text())['status'], 'failed')
        self.assertEqual(self.tick(DUE+timedelta(hours=7))['status'], 'unknown')
        self.rt._run.assert_called_once()

    @patch('agent_hub.automation.time.sleep')
    def test_model_timeout_after_prepare(self, sleep):
        self.rt._run.return_value = packet(CASE)
        self.rt._codex.side_effect = TimeoutError()
        self.assertEqual(self.tick()['status'], 'unknown')
        self.assertEqual(self.tick(DUE+timedelta(hours=1))['status'], 'unknown')
        self.rt._run.assert_called_once()
        self.assertEqual(self.rt._codex.call_count, 2)
        sleep.assert_called_once()

    @patch('agent_hub.automation.time.sleep')
    def test_retry_only_primary_analysis_within_same_batch(self, sleep):
        self.center.notify = Mock()
        self.rt._run.side_effect = [packet(CASE), receipt(1)]
        self.rt._codex.side_effect = [TimeoutError(), json.dumps([ANSWER])]
        result = self.tick()
        self.assertEqual((result['status'], result['attempts']), ('done', 2))
        self.assertEqual(self.tick(DUE + timedelta(hours=1))['status'], 'done')
        self.assertEqual([call.args[0][-1] for call in self.rt._run.call_args_list], ['--prepare', '--apply'])
        self.assertEqual(self.rt._codex.call_args_list[0], self.rt._codex.call_args_list[1])
        self.assertEqual(self.rt.quota.call_count, 2)
        sleep.assert_called_once()
        self.center.notify.assert_not_called()

    @patch('agent_hub.automation.time.sleep')
    def test_daily_retry_checks_revocation_and_budget(self, sleep):
        self.rt._run.return_value = packet(CASE)
        self.rt._codex.side_effect = TimeoutError()
        sleep.side_effect = lambda _delay: self.center.pin.unlink()
        self.assertEqual(self.tick()['status'], 'unknown')
        self.rt._codex.assert_called_once()
        self.rt._run.assert_called_once()
        sleep.assert_called_once()

    def test_no_retry_of_failed_fallback_or_single_attempt(self):
        from agent_hub.automation_runtime import CodexExhausted
        self.rt._run.return_value = packet(CASE)
        self.rt._codex.side_effect = CodexExhausted()
        self.rt._gemini = Mock(side_effect=TimeoutError())
        self.assertEqual(self.tick()['status'], 'unknown')
        self.rt._gemini.assert_called_once()
        self.rt._codex.assert_called_once()
        self.write(max_attempts=1)
        self.center.approve(self.center.fingerprint([dict(DAILY, max_attempts=1)]), DUE)
        self.rt._codex.reset_mock()
        self.rt._codex.side_effect = TimeoutError()
        row = self.tick(DUE+timedelta(days=1))
        self.assertEqual((row['status'], row['attempts']), ('unknown', 1))
        self.rt._codex.assert_called_once()
        self.assertEqual(self.rt._run.call_count, 2)

    def test_revoked_after_prepare(self):
        def revoke(*args):
            self.rt.programs.return_value = ['v2']
            return packet(CASE)
        self.rt._run.side_effect = revoke
        self.assertEqual(self.tick()['status'], 'unknown')
        self.rt.programs.return_value = ['v1']
        self.assertEqual(self.tick()['status'], 'unknown')
        self.rt._run.assert_called_once()
        self.rt._codex.assert_not_called()

    def test_reader_block_before_running(self):
        from agent_hub.automation_runtime import ReaderUnavailable
        self.rt.programs.side_effect = ReaderUnavailable('private')
        pin = self.center.pin.read_bytes()
        self.center.notify = Mock()
        with self.assertRaises(ReaderUnavailable):
            self.tick()
        row = self.center.rows(DUE)[0]
        self.assertEqual((row['status'], row['error'], row['attempts']), ('blocked', 'reader', 0))
        self.assertEqual(self.center.pin.read_bytes(), pin)
        self.center.notify.assert_called_once_with()
        self.rt._run.assert_not_called()

    def test_crash_before_receipt_crosses_due_boundary(self):
        self.rt._run.side_effect = [packet(), KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            self.tick(DUE + timedelta(hours=23, minutes=55))
        tomorrow = DUE + timedelta(days=1)
        self.assertEqual(self.tick(tomorrow)['status'], 'running')
        self.assertEqual(self.tick(tomorrow + timedelta(minutes=30))['status'], 'unknown')
        self.assertEqual(self.tick(tomorrow + timedelta(hours=2))['status'], 'unknown')
        self.assertEqual(self.rt._run.call_count, 2)

    def test_partial_and_missing_source_preserve_done(self):
        self.center.notify = Mock()
        self.rt._run.side_effect = [packet().replace('"ok"', '"partial"'), receipt(0),
                                    packet().replace('"ok"', '"empty"'), receipt(0)]
        for _ in range(2):
            self.assertEqual(self.tick()['status'], 'partial')
        self.center.notify.assert_not_called()
        for _ in range(2):
            self.assertEqual(self.tick(DUE + timedelta(days=1))['status'], 'empty_scan')
        self.center.notify.assert_called_once_with()
        self.assertEqual(self.rt._run.call_count, 4)
        self.assertEqual(json.loads((self.root / 'daily-review.state').read_text())['status'], 'done')

    def test_only_fixed_commands(self):
        for cmd in [['/usr/bin/python3','-IB',str(self.rt.service),'--sync'],
                    ['/usr/bin/python3','-c','pass'], ['/bin/sh','-c','exit']]:
            with self.assertRaises(PermissionError):
                Runtime(self.root)._run(cmd)

    def test_daily_limit_uses_same_aliases_once(self):
        del self.rt._codex
        failure = json.dumps(dict(type='turn.failed', error=dict(message="You've hit your usage limit.")))
        reply = '\n'.join([json.dumps(dict(event='init', init=dict(model='gemini-4-neon-medium'))),
                           json.dumps(dict(event='result', result=dict(
                               status='SUCCESS', num_turns=1, response=json.dumps([ANSWER]))))])
        self.rt._run.side_effect = [packet(CASE), 'Logged in using ChatGPT', failure, reply, receipt(1)]
        self.assertEqual(self.tick()['status'], 'done')
        prepare, login, codex, gemini, apply = self.rt._run.call_args_list
        self.assertEqual([prepare.args[0][-1], login.args[0][-1], apply.args[0][-1]],
                         ['--prepare', 'status', '--apply'])
        self.assertEqual(json.loads(gemini.args[1])['message']['content'], codex.args[1])
        self.assertNotIn(CASE['key'], codex.args[1])
        self.assertNotIn(CASE['merchant'], str(gemini.args[0]))
        self.assertEqual(json.loads(apply.args[1]), [dict(ANSWER, key=CASE['key'])])

    def test_daily_rejects_invalid_fallback_before_apply(self):
        from agent_hub.automation_runtime import CodexExhausted
        self.rt.quota.side_effect = CodexExhausted()
        self.rt._run.return_value = packet(CASE)
        self.rt._gemini = Mock(return_value=json.dumps([dict(ANSWER, key=CASE['key'])]))
        with self.assertRaises(ValueError):
            self.rt.reconcile(Mock())
        self.rt._codex.assert_not_called()
        self.rt._gemini.assert_called_once()
        self.rt._run.assert_called_once()
