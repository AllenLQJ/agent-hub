import io
import json
import os
import plistlib
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from pathlib import Path
from unittest.mock import Mock, patch

from agent_hub import automation_cli as cli
from agent_hub.automation import Center, read
from agent_hub.automation_runtime import Runtime


def native(path, content=b'signed'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes.fromhex('cffaedfe') + content)
    path.chmod(0o755)


class Installation:
    """Synthetic files and a substitute for the OS signature/help commands."""
    def __init__(self, test, home):
        self.home = home
        self.bin = home / '.local/bin'
        self.versions = {'codex': 'codex-cli 0.180.0', 'agy': '1.6.6'}
        self.help = {
            'codex': '  --ephemeral\n  --ignore-user-config\n  --ignore-rules\n  --skip-git-repo-check\n'
                     '  --no-subagents\n  --no-read-memories\n  -s, --sandbox read-only\n'
                     '  --disable <FEATURE>\n  -c, --config <key=value>\n  --json\n',
            'agy': 'Usage of agy:\n  --sandbox\n  --no-server\n  --disable-slash-commands\n'
                   '  --settings\n  --model\n  --output-format stream-json\n  --print\n  --input-format stream-json\n',
        }
        self.flags = b'CodeDirectory v=20500 size=123 flags=0x10000(runtime) hashes=42\n'
        self.rights = b''
        self.verified = set()
        for name in self.versions:
            native(self.bin / name)
        commands = patch('agent_hub.automation_cli.subprocess.run', side_effect=self.respond)
        self.run = commands.start()
        test.addCleanup(commands.stop)

    def respond(self, argv, **kw):
        assert kw['stdin'] == subprocess.DEVNULL and kw['check'] and 0 < kw['timeout'] <= 15
        cwd = Path(kw['cwd'])
        assert kw['env'] == {'HOME': str(cwd), 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin', 'TMPDIR': str(cwd)}
        assert not list(cwd.iterdir())
        path = Path(argv[-1] if argv[0] in ('/usr/bin/codesign', '/bin/cp') else argv[0])
        assert path.name in self.versions and path.parent not in (cwd, self.bin)
        assert path.parent.stat().st_mode & 0o077 == 0
        name = path.name
        out = err = b''
        if argv[0] == '/bin/cp':
            assert argv[1] == '-cP' and len(argv) == 4 and not path.exists()
            source = Path(argv[2])
            assert source.is_relative_to(self.home) and source.name == path.name
            path.write_bytes(source.read_bytes())
            path.chmod(0o700)
        elif argv[0] == '/usr/bin/codesign':
            if argv[1] == '--verify':
                identifier, team = ('codex', '2DC432GLL2') if name == 'codex' else ('cli', 'EQHXZ8M8AV')
                assert argv[1:-1] == ['--verify', '--strict', '--all-architectures',
                                      f'-R=identifier "{identifier}" and anchor apple generic and '
                                      'certificate 1[field.1.2.840.113635.100.6.2.6] and '
                                      'certificate leaf[field.1.2.840.113635.100.6.1.13] and '
                                      f'certificate leaf[subject.OU] = "{team}"']
                if not path.read_bytes()[4:].startswith(b'signed'):
                    raise subprocess.CalledProcessError(1, argv)
                self.verified.add(path)
            else:
                assert argv[1:-1] == ['--display', '--entitlements', '-', '--xml', '--verbose=3']
                out, err = self.rights, self.flags
        else:
            assert path in self.verified
            if argv[1:] == ['--version']:
                out = self.versions[name].encode()
            elif name == 'codex':
                assert argv[1:] == ['exec', '--help']
                out = self.help[name].encode()
            else:
                assert argv[1:] == ['--help']
                err = self.help[name].encode()
        return subprocess.CompletedProcess(argv, 0, out, err)


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.rt = Runtime(self.home)
        self.install = Installation(self, self.home)
        self.codex = self.rt.bin / 'codex'
        self.agy = self.rt.bin / 'agy'
        self.water = self.rt.cli.root / 'cli-versions'

    def npm(self, version):
        package = self.home / f'.local/opt/node-v{version}-darwin-arm64/lib/node_modules/@openai/codex'
        script = package / 'bin/codex.js'
        script.parent.mkdir(parents=True)
        script.write_text('never executed')
        self.codex.unlink()
        self.codex.symlink_to(os.path.relpath(script, self.rt.bin))
        native(package / cli.BUNDLE)
        return package


class TrustTest(Fixture):
    def test_npm_and_snapshot_execution(self):
        self.npm('24.1.0')
        with patch('agent_hub.automation_runtime.subprocess.Popen') as popen:
            proc = popen.return_value.__enter__.return_value
            proc.returncode = 0
            proc.communicate.side_effect = [(b'Logged in using ChatGPT', b''),
                                            (b'{"type":"turn.completed"}', b'')]
            with self.assertRaisesRegex(ValueError, 'incomplete analysis'):
                self.rt._codex('p', 'd')
            self.assertEqual(popen.call_count, 2)
            for call in popen.call_args_list:
                path = Path(call.args[0][0])
                self.assertIn(path, self.install.verified)
                self.assertNotEqual(path.parent, Path(call.kwargs['cwd']))
                self.assertEqual(call.kwargs['env']['PATH'], cli.PATH)
                self.assertFalse(path.exists())
            self.assertEqual(len(self.install.verified), 1)
        self.assertFalse(self.water.exists())

    def test_npm_bin_link_must_stay_in_package(self):
        package = self.npm('24.1.0')
        link = package.parents[3] / 'bin/codex'
        link.parent.mkdir()
        link.symlink_to('../lib/node_modules/@openai/codex/bin/codex.js')
        self.codex.unlink()
        self.codex.symlink_to(link)
        self.rt.cli.verify(['codex'])
        link.unlink()
        link.symlink_to(self.agy)
        with self.assertRaises(cli.ApprovalChanged):
            self.rt.cli.verify(['codex'])

    def test_invalid_paths(self):
        package = self.npm('22.1.1')
        target = package / cli.BUNDLE
        for item in [target, target.parent, self.rt.bin, package / 'bin/codex.js']:
            mode = item.stat().st_mode
            item.chmod(0o777)
            with self.assertRaises(cli.ApprovalChanged):
                self.rt.cli.verify(['codex'])
            item.chmod(mode)
        target.chmod(0o600)
        with self.assertRaises(cli.ApprovalChanged):
            self.rt.cli.verify(['codex'])
        target.unlink()
        target.symlink_to(self.agy)
        with self.assertRaises(cli.ApprovalChanged):
            self.rt.cli.verify(['codex'])
        self.codex.unlink()
        self.codex.symlink_to(self.agy)
        with self.assertRaises(cli.ApprovalChanged):
            self.rt.cli.verify(['codex'])
        self.agy.unlink()
        os.mkfifo(self.agy)
        with self.assertRaises(cli.ApprovalChanged):
            self.rt.cli.verify(['agy'])
        self.install.run.assert_not_called()

    def test_signature_before_any_execution(self):
        native(self.codex, b'other publisher')
        with patch('agent_hub.automation_runtime.subprocess.Popen') as popen:
            with self.assertRaises(cli.SignatureRejected):
                self.rt._run([str(self.codex), 'exec'])
            popen.assert_not_called()
        self.assertEqual([call.args[0][0] for call in self.install.run.call_args_list],
                         ['/bin/cp', '/usr/bin/codesign'])

        def timeout(argv, **kw):
            if argv[0] == '/usr/bin/codesign':
                raise subprocess.TimeoutExpired('private', 10)
            return self.install.respond(argv, **kw)
        self.install.run.side_effect = timeout
        with self.assertRaises(cli.SignatureRejected):
            self.rt._codex('p', 'd')

    def test_clone_failure_cannot_use_installed_executable(self):
        self.install.run.side_effect = subprocess.TimeoutExpired('/bin/cp', 10)
        with self.assertRaises(cli.ApprovalChanged):
            self.rt._run([str(self.agy), '--version'])
        self.assertEqual(self.install.run.call_count, 1)
        self.assertFalse(self.install.verified)

    def test_swapped_after_signing(self):
        def swap(argv, **kwargs):
            result = self.install.respond(argv, **kwargs)
            if argv[1] == '--display':
                native(self.codex, b'signed update')
            return result
        self.install.run.side_effect = swap
        with self.assertRaises(cli.ApprovalChanged):
            self.rt._codex('p', 'd')
        self.assertEqual(self.install.run.call_count, 3)

    def test_fallback_verifies_before_input(self):
        self.rt.quota = Mock()
        native(self.agy, b'wrong team')
        with patch('agent_hub.automation_runtime.subprocess.Popen') as popen:
            with self.assertRaises(cli.SignatureRejected):
                self.rt._gemini('p', 'd')
            popen.assert_not_called()

    def test_entitlements(self):
        self.install.rights = plistlib.dumps(dict.fromkeys(cli.ENTITLEMENTS, True))
        self.rt.cli.verify(['codex'])
        with self.assertRaises(cli.SignatureRejected):
            self.rt.cli.verify(['agy'])
        for rights in [b'not plist', plistlib.dumps({'other': True}),
                       plistlib.dumps({'com.apple.security.cs.allow-jit': 1})]:
            self.install.rights = rights
            with self.assertRaises(cli.SignatureRejected):
                self.rt.cli.verify(['codex'])
        self.install.rights = b''
        self.install.flags = b'CodeDirectory v=1 flags=0x0(none)'
        with self.assertRaises(cli.SignatureRejected):
            self.rt.cli.verify(['agy'])

    def test_exact_protocol(self):
        for name, token in [('codex', '--json'), ('agy', '--print'), ('agy', 'stream-json'),
                            ('agy', 'Usage of agy:'), ('codex', 'read-only')]:
            old = self.install.help[name]
            self.install.help[name] = old.replace(token, token + '-other')
            with self.assertRaises(cli.IncompatibleCLI):
                self.rt.cli.verify([name])
            self.install.help[name] = old
        self.install.help['codex'] = self.install.help['codex'].replace(
            '--no-read-memories', 'Removed option --no-read-memories')
        with self.assertRaises(cli.IncompatibleCLI):
            self.rt.cli.verify(['codex'])
        for version in ['1.6.6-beta', '1.6', 'agy 1.6.6', '1.6.5']:
            self.install.versions['agy'] = version
            with self.assertRaises(cli.ApprovalChanged):
                self.rt.cli.verify(['agy'])

    def test_concurrent_advances_preserve_both_floors(self):
        ready = Barrier(2, timeout=5)
        self.install.versions.update(codex='codex-cli 0.182.0', agy='1.6.8')

        def advance(name):
            policy = Runtime(self.home).cli
            with policy.session():
                policy.verify([name])
                ready.wait()
                policy.verify(advance=True)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(advance, ('codex', 'agy')))
        self.install.versions.update(codex='codex-cli 0.181.0', agy='1.6.7')
        for name in ('codex', 'agy'):
            with self.assertRaises(cli.VersionRollback):
                self.rt.cli.verify([name])

    def test_protocol_must_still_support_both_stream_directions(self):
        self.install.help['agy'] = self.install.help['agy'].replace(
            '--input-format stream-json', '--input-format text')
        with self.assertRaises(cli.IncompatibleCLI):
            self.rt.cli.verify(['agy'])

    def test_shared_floor_and_damage(self):
        self.install.versions['agy'] = '1.6.10'
        self.rt.cli.verify(['agy'], advance=True)
        self.install.versions['codex'] = 'codex-cli 0.181.0'
        Runtime(self.home).cli.verify(['codex'], advance=True)
        self.install.versions['agy'] = '1.6.9'
        with self.assertRaises(cli.VersionRollback):
            self.rt.cli.verify(['agy'], advance=True)
        self.water.chmod(0o644)
        with self.assertRaises(cli.ApprovalChanged):
            self.rt.cli.verify(['codex'])
        self.water.chmod(0o600)
        self.water.write_bytes(self.water.read_bytes().replace(b'181', b'180'))
        with self.assertRaises(cli.InvalidWatermark):
            self.rt.cli.verify(['codex'], advance=True)


class DispatchTest(Fixture):
    def setUp(self):
        super().setUp()
        from test_automation import ANSWER, JOB, SUNDAY
        self.job, self.now = JOB, SUNDAY
        self.manifest = self.home / 'jobs.md'
        self.manifest.write_text('```json\n' + json.dumps([JOB]) + '\n```\n')
        for path in [self.rt.bridge, self.rt.bridge.with_name('weekly.py')]:
            native(path)
            path.chmod(0o700)
        self.rt.fetch = Mock(return_value={'snapshot': 'a'*64})
        self.rt.analyze = Mock(return_value=ANSWER)
        self.rt.publish = Mock(return_value='done')
        self.center = Center(self.rt.cli.root, self.manifest, self.rt)
        self.center.root.mkdir(mode=0o700, parents=True)
        self.digest = self.center.fingerprint([JOB])
        self.center.approve(self.digest, self.now)
        self.pin = self.center.pin.read_bytes()

    def tick(self):
        return self.center.rows(self.now, tick=True)[0]

    def test_upgrade_once(self):
        old = self.water.read_bytes()
        self.npm('23.1.2')
        self.install.versions.update(agy='1.6.7', codex='codex-cli 0.181.0')
        self.center.rows(self.now)
        self.assertEqual(self.water.read_bytes(), old)
        self.npm('24.7.8')
        self.assertEqual(self.tick()['status'], 'done')
        self.assertNotEqual(self.water.read_bytes(), old)
        self.install.run.reset_mock()
        self.assertEqual(self.tick()['attempts'], 1)
        self.install.run.assert_not_called()
        self.rt.publish.assert_called_once()
        self.assertEqual(self.pin, self.center.pin.read_bytes())

    def test_full_manifest_shares_one_pair_of_clients_per_tick(self):
        from datetime import datetime

        from agent_hub.automation import main
        from test_automation import ANSWER

        jobs = [dict(self.job, id=f'demo-{n}', recipe='demo',
                     provider='codex' if n % 2 else 'gemini') for n in range(32)]
        manifest = self.home / 'kb/生活与健康/健身训练/自动化中心.md'
        manifest.parent.mkdir(parents=True)
        manifest.write_text('```json\n' + json.dumps(jobs) + '\n```\n')
        center = Center(self.center.root, manifest, self.rt)
        center.approve(center.fingerprint(jobs), self.now)
        pin = center.pin.read_bytes()
        self.install.versions.update(agy='1.6.7', codex='codex-cli 0.181.0')
        self.install.run.reset_mock()
        with (patch('sys.argv', ['automation', 'tick']), patch.object(Path, 'home', return_value=self.home),
              patch('agent_hub.automation.datetime', wraps=datetime) as clock,
              patch.object(Runtime, 'analyze', return_value=ANSWER) as analyze,
              patch('agent_hub.automation.notify_mac') as notify,
              patch('sys.stdout', new_callable=io.StringIO), patch('os.umask')):
            clock.now.return_value = self.now
            self.assertEqual(main(), 0)
            self.assertEqual(analyze.call_count, len(jobs))
            checks = [c.args[0] for c in self.install.run.call_args_list if c.args[0][1] == '--verify']
            self.assertCountEqual([Path(args[-1]).name for args in checks], ['agy', 'codex'])
            self.install.run.reset_mock()
            self.assertEqual(main(), 0)
            self.install.run.assert_not_called()
            self.assertEqual(analyze.call_count, len(jobs))
            notify.assert_not_called()
            from datetime import timedelta
            clock.now.return_value += timedelta(days=7)
            native(self.agy, b'wrong publisher')
            with patch('sys.stderr', new_callable=io.StringIO):
                self.assertEqual(main(), 2)
                self.assertEqual(main(), 2)
            notify.assert_called_once_with()
            self.assertEqual(analyze.call_count, len(jobs))
        self.assertEqual(center.pin.read_bytes(), pin)

    def test_status_and_tick_diagnostics_under_lock(self):
        import fcntl
        from datetime import datetime
        from agent_hub.automation import main
        manifest = self.home / 'kb/生活与健康/健身训练/自动化中心.md'
        manifest.parent.mkdir(parents=True)
        self.manifest.rename(manifest)
        center = Center(self.center.root, manifest, self.rt)
        center.approve(center.fingerprint([self.job]), self.now)
        native(self.agy, b'wrong publisher')
        with (patch.object(Path, 'home', return_value=self.home), patch('os.umask'),
              patch('agent_hub.automation.datetime', wraps=datetime) as clock,
              patch('agent_hub.automation.notify_mac') as notify,
              patch('sys.stdout', new_callable=io.StringIO) as out,
              patch('sys.stderr', new_callable=io.StringIO) as err,
              patch.object(Runtime, 'fetch') as fetch):
            clock.now.return_value = self.now
            with patch('sys.argv', ['automation', 'status']):
                self.assertEqual(main(), 2)
                self.assertIn('签名检查', out.getvalue())
                notify.assert_not_called()
            with patch('sys.argv', ['automation', 'tick']):
                with (center.root / 'lock').open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    with self.assertRaises(BlockingIOError):
                        main()
                    notify.assert_not_called()
                self.assertEqual(main(), 2)
                notify.assert_called_once_with()
            self.assertNotIn(str(self.home), out.getvalue() + err.getvalue())
            fetch.assert_not_called()

    def test_bad_signature_or_protocol_before_input(self):
        old = self.water.read_bytes()
        native(self.agy, b'wrong publisher')
        with self.assertRaises(cli.SignatureRejected):
            self.tick()
        native(self.agy)
        self.install.versions['codex'] = 'codex-cli 0.181.0'
        self.install.help['agy'] = 'Usage of agy:'
        with self.assertRaises(cli.IncompatibleCLI):
            self.tick()
        self.rt.fetch.assert_not_called()
        self.assertFalse((self.center.root / 'weekly-training.state').exists())
        self.assertEqual(self.water.read_bytes(), old)

    def test_guard_before_input(self):
        old = self.water.read_bytes()
        self.install.versions['agy'] = '1.6.7'
        self.rt.bridge.write_text('change')
        with self.assertRaises(cli.ApprovalChanged):
            self.tick()
        self.rt.fetch.assert_not_called()
        self.assertEqual(self.water.read_bytes(), old)
        self.assertEqual(self.pin, self.center.pin.read_bytes())

    def test_swap_before_publish(self):
        def swap(*args):
            (self.rt.cli.directory / 'agy').unlink()
            native(self.rt.cli.directory / 'agy')
            return self.rt.analyze.return_value
        self.rt.analyze.side_effect = swap
        with self.assertRaises(cli.ApprovalChanged):
            self.tick()
        self.rt.publish.assert_not_called()
        self.assertEqual(read(self.center.root / 'weekly-training.state')['attempts'], 0)

    def test_only_executable_configuration_is_bound(self):
        self.manifest.write_bytes(self.manifest.read_bytes() + b'Updated notes.\n')
        self.assertEqual(self.center.authorized([self.job]), read(self.center.pin)['since'])
        self.manifest.write_bytes(self.manifest.read_bytes().replace(b'21:00', b'20:00'))
        with self.assertRaises(cli.ApprovalChanged):
            self.center.authorized([self.job])
        self.assertEqual(self.pin, self.center.pin.read_bytes())

    def test_reject_legacy_consent_before_any_probe(self):
        old = self.water.read_bytes()
        self.install.versions['agy'] = '1.6.7'
        legacy = self.pin.replace(self.digest.encode(), b'0'*64)
        self.center.pin.write_bytes(legacy)
        self.install.run.reset_mock()
        with self.assertRaises(cli.ApprovalChanged):
            self.tick()
        self.install.run.assert_not_called()
        self.rt.fetch.assert_not_called()
        self.assertEqual(self.water.read_bytes(), old)
        self.assertEqual(self.center.pin.read_bytes(), legacy)

    def test_inspect_preserves_digest_and_does_not_advance(self):
        from agent_hub.automation import main
        manifest = self.home / 'kb/生活与健康/健身训练/自动化中心.md'
        manifest.parent.mkdir(parents=True)
        self.manifest.rename(manifest)
        digest = Center(self.center.root, manifest, self.rt).fingerprint([self.job])
        old = self.water.read_bytes()
        self.install.versions['agy'] = '1.6.7'
        with (patch('sys.argv', ['automation', 'inspect']), patch.object(Path, 'home', return_value=self.home),
              patch('sys.stdout', new_callable=io.StringIO) as out,
              patch('sys.stderr', new_callable=io.StringIO) as err, patch('os.umask')):
            self.assertEqual(main(), 0)
        self.assertEqual(out.getvalue().split()[-1], digest)
        self.assertIn('1.6.7', err.getvalue())
        self.assertIn('2DC432GLL2', err.getvalue())
        self.assertEqual(self.pin, self.center.pin.read_bytes())
        self.assertEqual(old, self.water.read_bytes())

    def test_missing_watermark_blocked(self):
        self.water.unlink()
        with self.assertRaises(cli.InvalidWatermark):
            self.tick()
        self.assertFalse(self.water.exists())
        self.rt.fetch.assert_not_called()

    def test_missing_watermark_between_authorization_and_cli_launch(self):
        with self.rt.cli.session():
            self.center.authorized([self.job])
            self.water.unlink()
            with self.assertRaises(cli.InvalidWatermark):
                self.rt.cli.verify(['codex'])
            self.assertFalse(self.water.exists())

    def test_source_update_stops_publication(self):
        def update(*args):
            native(self.codex, b'signed update')
            return self.rt.analyze.return_value
        self.rt.analyze.side_effect = update
        with self.assertRaises(cli.ApprovalChanged):
            self.tick()
        self.rt.publish.assert_not_called()
        self.rt.analyze.side_effect = None
        self.assertEqual(self.tick()['attempts'], 1)
