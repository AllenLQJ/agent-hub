import unittest
from datetime import timedelta

from test_automation import JOB, SUNDAY
from test_daily_automation import DAILY, DUE

from agent_hub.automation_health import current_status
from agent_hub.automation_view import render_status


class HealthTest(unittest.TestCase):
    def test_slot_boundaries(self):
        for job, due, interval in [(JOB, SUNDAY, 7), (DAILY, DUE, 1)]:
            activation = due.timestamp()
            previous = dict(slot=activation, status='done', counts={'reviewed': 1})
            following = due + timedelta(days=interval)
            self.assertEqual(current_status(job, previous, activation, due), 'done')
            self.assertEqual(current_status(job, {}, activation + 1, due + timedelta(hours=1)), 'idle')
            self.assertEqual(current_status(dict(job, enabled=False), {}, activation, following), 'idle')
            for seconds, status in [(0, 'waiting'), (599, 'waiting'), (600, 'overdue'), (3600, 'overdue')]:
                now = following + timedelta(seconds=seconds)
                self.assertEqual(current_status(job, previous, activation, now), status)
                self.assertEqual(current_status(job, {}, activation, now), status)

    def test_receipt_evidence(self):
        for counts, expected in [
            ({'reviewed': 0, 'partial': 1}, 'partial'),
            ({'reviewed': 1, 'empty_scan': 1}, 'empty_scan'),
            ({'reviewed': 0, 'partial': 0, 'empty_scan': 0}, 'empty'),
            ({'reviewed': 2}, 'done'), ({}, 'unknown')]:
            state = dict(slot=DUE.timestamp(), status='done', counts=counts)
            self.assertEqual(current_status(DAILY, state, 0, DUE), expected)

    def test_old_ambiguous_retry_or_expired_running(self):
        for status in ('retry', 'running'):
            state = dict(slot=SUNDAY.timestamp(), status=status, error='RuntimeError',
                         retry_at=SUNDAY.timestamp())
            self.assertEqual(current_status(JOB, state, 0, SUNDAY), 'unknown')

    def test_safe_guidance(self):
        message = render_status([dict(status='unknown', error='publish.timeout')])
        self.assertIn('训练发布', message)
        self.assertIn('超时', message)
        self.assertNotIn('secret', render_status([dict(status='unknown', error='publish.secret')]))
        for status, hint in [('running', '等待回执'), ('failed', '请检查'), ('unknown', '勿重复提交'),
                             ('partial', '遗漏'), ('empty_scan', '读取权限'), ('blocked', '授权')]:
            output = render_status([dict(status=status, error='secret')])
            self.assertNotIn('secret', output)
            self.assertIn(hint, output)
