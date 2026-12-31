"""No installed scheduling state, launch agents, models or user data."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import test_dashboard_http
from agent_hub.dashboard_automation import notices


DAILY = dict(id='daily-review', recipe='reconcile', weekday=None, at='18:30', zone='Asia/Shanghai',
             enabled=True, max_attempts=2, provider='codex', billing='subscription-only')
WEEKLY = dict(DAILY, id='weekly-training', recipe='training', weekday=7, at='21:00', max_attempts=3)
SUNDAY = datetime(2027, 1, 3, 13, 0, tzinfo=timezone.utc)


def private(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    path.chmod(0o600)


def consent(folder, job, since):
    private(folder / 'consent.json', dict(jobs=[job], since={job['id']: since.timestamp()}, digest='0'*64))


@unittest.skipUnless(os.name == 'posix', 'Local macOS automation')
class DashboardAutomationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.week = self.root / 'automation'
        self.day = self.week / 'daily'
        self.daily = self.day / 'daily-review.state'
        self.due = SUNDAY - timedelta(hours=2, minutes=30)

    def test_grace_period_previous_success_and_no_scheduler(self):
        self.assertEqual(notices(self.root, SUNDAY), [])
        self.assertEqual(list(self.root.iterdir()), [])
        consent(self.week, WEEKLY, SUNDAY)
        consent(self.day, DAILY, self.due)
        private(self.daily, dict(status='done', slot=(self.due-timedelta(days=1)).timestamp(),
                                 counts=dict(reviewed=1)))
        before = {p:p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        self.assertEqual(notices(self.root, self.due + timedelta(seconds=599)), [])
        late = notices(self.root, self.due + timedelta(seconds=600))
        self.assertEqual(len(late), 1)
        self.assertIn('日任务已逾期', late[0])
        both = notices(self.root, SUNDAY + timedelta(minutes=11))
        self.assertEqual(len(both), 2)
        self.assertIn('周任务已逾期', both[-1])
        self.assertEqual(before, {p:p.read_bytes() for p in self.root.rglob('*') if p.is_file()})

    def test_role_activation_and_no_replay(self):
        consent(self.week, dict(WEEKLY, enabled=False), SUNDAY-timedelta(days=8))
        consent(self.day, DAILY, self.due+timedelta(seconds=1))
        self.assertEqual(notices(self.root, SUNDAY+timedelta(hours=1)), [])
        self.assertIn('逾期', notices(self.root, self.due+timedelta(days=1, minutes=11))[0])
        (self.day/'consent.json').unlink()
        self.assertEqual(notices(self.root, self.due+timedelta(days=3)), [])

    def test_preflight_block_and_missed_retry(self):
        consent(self.week, WEEKLY, SUNDAY)
        consent(self.day, DAILY, self.due)
        marker = self.daily.with_suffix('.health')
        private(marker, dict(slot=self.due.timestamp(), status='blocked', reason='private reason'))
        self.assertIn('已阻塞', notices(self.root, SUNDAY)[0])
        self.assertNotIn('private', notices(self.root, SUNDAY)[0])
        private(marker, dict(slot=self.due.timestamp()-86400, status='blocked'))
        self.assertIn('已逾期', notices(self.root, SUNDAY)[0])
        private(self.daily, dict(slot=self.due.timestamp(), status='done', counts={'reviewed': 1}))
        private(self.week/'weekly-training.state',
                dict(slot=SUNDAY.timestamp(), status='retry', error='model_timeout',
                     retry_at=SUNDAY.timestamp()+900, attempts=1))
        self.assertEqual(notices(self.root, SUNDAY+timedelta(minutes=16)), [])
        self.assertIn('重试已逾期', notices(self.root, SUNDAY+timedelta(minutes=25))[0])

    def test_correctly_interpret_old_receipts_and_remove_recovered_warning(self):
        consent(self.week, WEEKLY, SUNDAY)
        consent(self.day, DAILY, self.due)
        for counts, expected in [({'partial':1}, '部分'), ({'empty_scan':1}, '来源'),
                                 ({'reviewed':0}, None), ({'reviewed':3}, None)]:
            private(self.daily, dict(status='done', slot=self.due.timestamp(), counts=counts,
                                     error='private text /Users/sample', message='private text'))
            warnings = notices(self.root, SUNDAY)
            if expected:
                self.assertIn(expected, warnings[0])
                self.assertNotIn('private', warnings[0])
            else:
                self.assertEqual(warnings, [])

    def test_unsafe_data_does_not_leak_or_mask_another_problem(self):
        consent(self.week, WEEKLY, SUNDAY)
        consent(self.day, DAILY, self.due)
        outside = self.root / 'other'
        private(outside, dict(status='done', slot=self.due.timestamp(), counts={'reviewed':1}))
        self.daily.symlink_to(outside)
        now = SUNDAY + timedelta(minutes=11)
        self.assertIn('状态待核', notices(self.root, now)[0])
        self.daily.unlink()
        for bad in ('bad private', 'x'*65537, '{"slot":0,"slot":1}', '{"status":"done","slot":NaN}'):
            self.daily.write_text(bad)
            self.daily.chmod(0o600)
            self.assertEqual(notices(self.root, now), ['本机日任务状态待核，请查看本机诊断',
                                                       '本机周任务已逾期，未见本期执行记录'])
        self.daily.unlink()
        os.mkfifo(self.daily)
        self.assertIn('待核', notices(self.root, now)[0])

    def test_authenticated_receipts_only(self):
        http = test_dashboard_http.DashboardHTTPTests()
        http.setUp()
        self.addCleanup(http.tearDown)
        url = '/dashboard/api/v1/automation-health'
        header = {'Origin':http.origin}
        self.assertEqual(http.request(url, headers=header)[0], 401)
        header['Cookie'] = http.session()
        folder = http.service.root / 'automation'
        folder.mkdir(mode=0o700)
        consent(folder/'daily', DAILY, self.due)
        with (patch('agent_hub.dashboard_automation.datetime') as clock,
              patch('agent_hub.automation_runtime.Runtime._run', side_effect=AssertionError),
              patch('agent_hub.automation_cli.TrustedCLI.verify', side_effect=AssertionError)):
            clock.now.return_value = SUNDAY
            status, headers, body = http.request(url, headers=header)
            self.assertEqual(status, 200)
            self.assertEqual(headers['Cache-Control'], 'no-store')
            self.assertEqual(json.loads(body), ['本机日任务已逾期，未见本期执行记录'])
            self.assertEqual(http.request(url+'?path=private', headers=header)[0], 400)
            self.assertEqual(http.request(url, 'POST', {}, headers=header)[0], 404)
