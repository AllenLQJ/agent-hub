import os
from pathlib import Path
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/check_automation_release.py'
LABEL = 'local.agent-hub.ledger-reader'
READER = (ROOT / 'src/agent_hub/local_reader.py').read_text(encoding='utf-8')
DEVICE = READER.replace('[str(binary)]', "[str(binary), '--read']")
UPDATES = ('automation.py', 'automation_runtime.py', 'automation_view.py',
           'automation_alerts.py', 'automation_health.py')


def snapshot(root):
    result = {}
    for path in root.rglob('*'):
        info = path.lstat()
        result[path] = (info.st_mode, info.st_mtime_ns, info.st_ino,
                        path.read_bytes() if stat.S_ISREG(info.st_mode) else None)
    return result


@unittest.skipUnless(os.name == 'posix', 'private POSIX release')
class ReleaseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve() / 'private-marker'
        self.old, self.new, self.src = [self.base / name / 'agent_hub'
                                        for name in ('old', 'new', 'src')]
        self.home = self.base / 'home'
        for package in (self.old, self.src):
            package.mkdir(parents=True)
            package.parent.chmod(0o700)
        for name in (*UPDATES[:3], '__init__.py', 'automation_cli.py', 'calendar_rules.py',
                     'review_batch.py', 'client.py', 'processes.py', 'custom.py'):
            (self.old / name).write_text('raise RuntimeError("private-marker")')
        (self.old / 'local_reader.py').write_text(DEVICE)
        shutil.copytree(self.old.parent, self.new.parent)
        (self.src / 'local_reader.py').write_text(READER)
        (self.src / 'dashboard.py').write_text('raise AssertionError')
        for name in UPDATES:
            data = f'# {name}\nopen("executed", "w").close()\n'
            (self.src / name).write_text(data)
            (self.new / name).write_text(data)
        app = self.home / 'Applications/HubLedgerReader.app/Contents'
        self.binary = app / 'MacOS/HubLedgerReader'
        self.binary.parent.mkdir(parents=True)
        self.binary.write_bytes(b'#!/bin/sh\ntouch executed\n')
        self.binary.chmod(0o700)
        self.info = app / 'Info.plist'
        self.info.write_bytes(plistlib.dumps(dict(CFBundleExecutable=self.binary.name,
                                                  CFBundleIdentifier=LABEL)))
        self.plist = self.home / 'Library/LaunchAgents' / (LABEL + '.plist')
        self.plist.parent.mkdir(parents=True)
        self.launch('--read')

    def launch(self, *args, **extra):
        settings = dict(Label=LABEL, ProgramArguments=[str(self.binary), *args],
                        ProcessType='Background', **extra)
        self.plist.write_bytes(plistlib.dumps(settings))

    def check(self, success=False):
        before = snapshot(self.base)
        result = subprocess.run(
            [sys.executable, '-IB', str(SCRIPT), '--installed', str(self.old.parent),
             '--candidate', str(self.new.parent), '--source', str(self.src.parent),
             '--home', str(self.home)], cwd=self.base, env={'HOME': str(self.home)},
            capture_output=True, text=True, timeout=10)
        self.assertEqual(snapshot(self.base), before)
        self.assertEqual(result.returncode, 0 if success else 1, result)
        self.assertNotIn('private-marker', result.stdout + result.stderr)
        self.assertIn('一致性通过' if success else '拒绝发布', result.stdout + result.stderr)

    def test_device_and_legacy_must_match(self):
        self.check(True)
        self.launch()
        self.check()
        for folder in (self.old, self.new):
            (folder / 'local_reader.py').write_text(READER)
        self.check(True)
        self.launch('--read')
        self.check()

    def test_launch_contract(self):
        self.launch('--probe')
        self.check()
        self.launch('--read', RunAtLoad=True)
        self.check()
        self.launch('--read')
        self.plist.write_bytes(self.plist.read_bytes().replace(b'/MacOS/', b'/other/'))
        self.check()
        self.launch('--read')
        for folder in (self.old, self.new):
            (folder / 'local_reader.py').write_text(DEVICE.replace('!= expected', '== expected'))
        self.check()

    def test_bundle(self):
        self.binary.chmod(0o600)
        self.check()
        self.binary.chmod(0o700)
        self.info.write_bytes(plistlib.dumps(dict(CFBundleExecutable='private-marker')))
        self.check()
        self.plist.write_text('private-marker')
        self.check()

    def test_inventory_and_bytes(self):
        for name in (*UPDATES, 'automation_cli.py', 'calendar_rules.py', 'custom.py', 'local_reader.py'):
            with self.subTest(name=name):
                path = self.new / name
                data = path.read_bytes()
                path.write_bytes(READER.encode() if name == 'local_reader.py' else data + b' ')
                self.check()
                path.unlink()
                self.check()
                path.write_bytes(data)
        shutil.rmtree(self.new)
        shutil.copytree(self.src, self.new)
        self.check()

    def test_existing_dashboard_dependencies_are_immutable(self):
        for package in (self.old, self.new):
            (package / 'dashboard.py').write_text('# shipped dependency')
            (package / 'dashboard_http.py').write_text('# installed dependency')
        self.check(True)
        (self.new / 'dashboard.py').write_text('# different')
        self.check()
        (self.new / 'dashboard.py').unlink()
        self.check()

    def test_missing_source_and_extra(self):
        for name in UPDATES[3:]:
            data = (self.src / name).read_bytes()
            (self.src / name).unlink()
            self.check()
            (self.new / name).unlink()
            self.check()
            (self.src / name).write_bytes(data)
            (self.new / name).write_bytes(data)
            self.check(True)
        for name in ('dashboard.py', 'extra.py', 'jobs.md', 'x.pyc', '.git', 'state.json'):
            path = self.new / name
            path.touch()
            self.check()
            path.unlink()
        (self.new.parent / 'docs').mkdir()
        self.check()

    def test_parent_link_and_missing_baseline(self):
        agents = self.plist.parent
        other = self.base / 'redirect'
        agents.rename(other)
        agents.symlink_to(other, target_is_directory=True)
        self.check()
        agents.unlink()
        other.rename(agents)
        self.check(True)
        for folder in (self.old, self.new):
            (folder / 'calendar_rules.py').unlink()
        self.check()

    def test_permissions_and_links(self):
        self.new.parent.chmod(0o755)
        self.check()
        self.new.parent.chmod(0o700)
        for path in (self.plist, self.binary, self.src / UPDATES[0], self.new / 'custom.py'):
            original = path.stat().st_mode
            path.chmod(0o666)
            self.check()
            path.chmod(original)
            other = self.base / 'other'
            path.rename(other)
            path.symlink_to(other)
            self.check()
            path.unlink()
            path.hardlink_to(other)
            self.check()
            path.unlink()
            other.rename(path)
        self.check(True)
        (self.new / 'custom.py').unlink()
        os.mkfifo(self.new / 'custom.py')
        self.check()
