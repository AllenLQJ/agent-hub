import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from test_automation import JOB, SUNDAY

from agent_hub.automation import Center, read
from agent_hub.automation_alerts import notify_mac, observe
from agent_hub.automation_cli import SignatureRejected


class IncidentTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.manifest = self.root / 'jobs.md'
        self.manifest.write_text('```json\n' + json.dumps([JOB]) + '\n```\n')
        self.rt = MagicMock()
        self.rt.programs.return_value = ['ok']
        self.rt.fetch.return_value = None
        self.notify = Mock()
        center = self.center()
        center.approve(center.fingerprint([JOB]), SUNDAY)
        self.pin = center.pin.read_bytes()
        self.marker = self.root / 'weekly-training.health'

    def center(self):
        return Center(self.root, self.manifest, self.rt, notify=self.notify)

    def test_persistent_block_and_recovery(self):
        self.rt.cli.verify.side_effect = SignatureRejected('private')
        for minute in range(17):
            with self.assertRaises(SignatureRejected):
                self.center().rows(SUNDAY + timedelta(minutes=minute), tick=True)
        self.assertEqual(self.center().rows(SUNDAY)[0]['status'], 'blocked')
        self.assertFalse((self.root / 'weekly-training.state').exists())
        self.assertEqual(read(self.marker)['reason'], 'signature')
        self.assertNotIn('private', self.marker.read_text())
        with self.assertRaises(SignatureRejected):
            self.center().rows(SUNDAY + timedelta(days=7), tick=True)
        self.notify.assert_called_once_with()
        self.rt.fetch.assert_not_called()
        self.rt.cli.verify.side_effect = None
        self.center().rows(SUNDAY + timedelta(days=7), tick=True)
        self.assertFalse(self.marker.exists())
        self.rt.cli.verify.side_effect = SignatureRejected()
        with self.assertRaises(SignatureRejected):
            self.center().rows(SUNDAY + timedelta(days=14), tick=True)
        self.assertEqual(self.notify.call_count, 2)
        self.assertEqual(self.center().pin.read_bytes(), self.pin)

    def test_manifest_never_supplies_due_time(self):
        self.manifest.write_text(self.manifest.read_text().replace('21:00', '20:00'))
        with self.assertRaises(PermissionError):
            self.center().rows(SUNDAY - timedelta(minutes=10), tick=True)
        self.notify.assert_not_called()
        with self.assertRaises(PermissionError):
            self.center().rows(SUNDAY, tick=True)
        self.notify.assert_called_once_with()
        self.rt.fetch.assert_not_called()

    def test_undue_tick_does_not_probe(self):
        self.rt.programs.reset_mock()
        self.rt.cli.verify.reset_mock()
        self.center().rows(SUNDAY - timedelta(seconds=1), tick=True)
        self.rt.programs.assert_not_called()
        self.rt.cli.verify.assert_not_called()
        self.notify.assert_not_called()

    def test_no_valid_consent(self):
        self.center().pin.write_text('{}')
        with self.assertRaises(KeyError):
            self.center().rows(SUNDAY, tick=True)
        self.notify.assert_not_called()

    def test_bad_incident_identifies_state_without_reauthorizing(self):
        from agent_hub.automation_view import render_status
        for data, mode in [('private invalid json', 0o600), ('{}', 0o644)]:
            with self.subTest(mode=mode):
                self.marker.write_text(data)
                self.marker.chmod(mode)
                row = self.center().rows(SUNDAY)[0]
                self.assertEqual((row['status'], row['error']), ('blocked', 'state'))
                text = render_status([row])
                self.assertIn('状态读取', text)
                self.assertIn('本机状态文件', text)
                self.assertNotIn('核对授权', text)
                self.assertNotIn('核准或程序检查', text)
                self.assertNotIn('private', text)
                self.assertEqual(self.marker.read_text(), data)
                self.assertEqual(self.center().pin.read_bytes(), self.pin)
        self.rt.fetch.assert_not_called()
        self.notify.assert_not_called()

    def test_delivery_failure_does_not_replay(self):
        self.notify.side_effect = TimeoutError('private')
        self.rt.fetch.side_effect = TimeoutError()
        for _ in range(3):
            self.assertEqual(self.center().rows(SUNDAY, tick=True)[0]['status'], 'unknown')
        self.rt.fetch.assert_called_once()
        self.notify.assert_called_once_with()

    def test_status_and_retry_silent(self):
        self.rt.fetch.return_value = {'snapshot': 'a'*64}
        self.rt.analyze.side_effect = TimeoutError()
        self.assertEqual(self.center().rows(SUNDAY)[0]['status'], 'waiting')
        self.rt.fetch.assert_not_called()
        self.assertEqual(self.center().rows(SUNDAY, tick=True)[0]['status'], 'retry')
        self.notify.assert_not_called()
        late = SUNDAY + timedelta(minutes=30)
        self.assertEqual(self.center().rows(late)[0]['status'], 'retry_overdue')
        self.notify.assert_not_called()
        self.rt.analyze.assert_called_once()

    def test_empty_or_redirected_receipt_does_not_allow_replay(self):
        receipt = self.root / 'weekly-training.state'
        receipt.write_text('{}')
        receipt.chmod(0o600)
        with self.assertRaises(ValueError):
            self.center().rows(SUNDAY, tick=True)
        self.assertEqual(self.center().rows(SUNDAY)[0]['status'], 'blocked')
        receipt.unlink()
        receipt.symlink_to(self.center().pin)
        self.assertEqual(self.center().rows(SUNDAY)[0]['status'], 'blocked')
        self.rt.fetch.assert_not_called()
        self.assertEqual(self.pin, self.center().pin.read_bytes())
        self.notify.assert_called_once()

    def test_scan_persistence_is_measured_in_slots(self):
        for _ in range(17):
            observe(self.marker, 1, 'partial', None, self.notify)
        self.notify.assert_not_called()
        for stamp in [2, 2, 3]:
            observe(self.marker, stamp, 'empty_scan', None, self.notify)
        self.notify.assert_called_once_with()
        observe(self.marker, 4, 'empty', None, self.notify)
        self.assertFalse(self.marker.exists())

    @patch('agent_hub.automation_alerts.subprocess.run')
    def test_fixed_command(self, run):
        notify_mac()
        argv, = run.call_args.args
        self.assertEqual(argv[:2], ['/usr/bin/osascript', '-e'])
        self.assertEqual(len(argv), 3)
        self.assertNotIn(JOB['id'], argv[-1])
