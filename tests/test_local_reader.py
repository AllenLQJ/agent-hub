import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub.local_reader import LABEL, prepare, reader_files


@unittest.skipUnless(os.name == 'posix', 'macOS delivery protocol')
class HandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.request = self.root / 'reader.request'

    def deliver(self, cmd, **kwargs):
        self.assertEqual(cmd, ['/bin/launchctl', 'kickstart', f'gui/{os.getuid()}/{LABEL}'])
        nonce = self.request.read_text()
        self.assertRegex(nonce, r'^[0-9a-f]{32}$')
        self.request.unlink()
        reply = self.root / ('reply-' + nonce)
        reply.write_bytes(self.payload)
        reply.chmod(0o600)

    def test_roundtrip(self):
        with patch('agent_hub.local_reader.subprocess.run', side_effect=self.deliver):
            self.payload = b'{"pending":[]}'
            self.assertEqual(prepare(self.root), self.payload.decode())
            self.payload = b'failed'
            with self.assertRaises(RuntimeError):
                prepare(self.root)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_busy_and_timeout(self):
        with patch('agent_hub.local_reader.subprocess.run') as run:
            self.request.write_text('busy')
            with self.assertRaises(FileExistsError):
                prepare(self.root)
            run.assert_not_called()
            self.request.unlink()
            with self.assertRaises(TimeoutError):
                prepare(self.root, timeout=0)
            self.assertFalse(self.request.exists())

    def test_program_pinned(self):
        plist = self.root / 'Library/LaunchAgents' / (LABEL + '.plist')
        plist.parent.mkdir(parents=True)
        plist.write_bytes(plistlib.dumps(dict(Label=LABEL, ProgramArguments=['other'])))
        with self.assertRaises(PermissionError):
            reader_files(self.root)
