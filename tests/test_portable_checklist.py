import io
import os
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub import deliver
from agent_hub.models import HubError
from agent_hub.workspaces import run_safe_git


class PortableChecklist(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

        def git(*args):
            return run_safe_git(self.root, *args, check=True)

        git('init', '-b', 'stage/test')
        git('-c', 'user.name=test', '-c', 'user.email=test@example.org', 'commit', '--allow-empty', '-m', 'base')
        self.head = git('rev-parse', 'HEAD').stdout.strip()
        self.raw = dict(batch='demo', stage='stage/test', repo=str(self.root),
                        items=[dict(id=i, base=self.head, allow=['src/'], checks=['true']) for i in 'ab'])
        self.feature = dict(id='F1', items=['a'], action='打开', checks=['true'])
        self.directory = self.root / 'deliveries/demo'
        self.path = self.directory / 'manifest.json'

    def file(self, name='list', **fields):
        path = self.root / name
        path.write_text(json.dumps({'version': 1, 'features': [self.feature], **fields}), encoding='utf-8')
        return path

    def cli(self, *args):
        with patch.object(deliver, 'data_dir', return_value=self.root), patch.object(deliver, 'Client'), \
                patch('signal.signal'), patch('sys.stdout', new_callable=io.StringIO):
            return deliver.main(list(map(str, args)))

    def test_reuse_order_and_coverage(self):
        first = self.file()
        second = self.file('second', features=[dict(self.feature, id='F2', items=['b'], expected='成功')])
        raw = dict(self.raw, features=[dict(self.feature, id='inline', counterexample='失败')])
        source = self.root / 'batch'
        source.write_text(json.dumps(raw))
        self.assertEqual(self.cli('init', source, '--require-coverage', '--checklist', first, '--checklist', second), 0)
        frozen = json.loads(self.path.read_text())
        self.assertEqual([f['id'] for f in frozen['features']], ['inline', 'F1', 'F2'])
        self.assertEqual(frozen['features'][0]['counterexample'], '失败')
        self.assertEqual(frozen['features'][2]['expected'], '成功')
        deliver.init_batch(dict(self.raw, batch='another'), self.root, checklists=[first, second],
                           require_coverage=True)
        for paths in ([], [first]):
            with self.assertRaisesRegex(HubError, '未覆盖'):
                deliver.init_batch(self.raw, self.root, replace=True, checklists=paths, require_coverage=True)
        self.assertEqual(json.loads(self.path.read_text()), frozen)

    def test_invalid_files(self):
        path = self.root / 'input'
        for data in [b'[]', b'{', b'\xff', b'{"version":1,"version":1,"features":[]}',
                     b'{"version":1,"features":[{"id":"x","id":"y","items":["a"],"action":"x","checks":["x"]}]}']:
            path.write_bytes(data)
            with self.assertRaises(HubError):
                deliver.init_batch(self.raw, self.root, checklists=[path])
        size = len(self.file().read_bytes())
        path.write_bytes(self.file().read_bytes().ljust(1024 * 1024 + 1))
        for bad in (path, self.root, self.root / 'missing'):
            with self.assertRaises(HubError):
                deliver.init_batch(self.raw, self.root, checklists=[bad])
        self.assertFalse(self.directory.exists())
        path.write_bytes(self.file().read_bytes() + b' ' * (1024 * 1024 - size))
        deliver.init_batch(self.raw, self.root, checklists=[path])

    def test_schema(self):
        first = self.file()
        bad_specs = [dict(self.feature, **{key: value}) for key, value in
                     [('id', 'f1'), ('items', ['z']), ('items', ['a', 'a']), ('checks', [])]]
        bad_specs.extend(dict(self.feature, **{key: None}) for key in
                         ('env', 'network', 'links', 'read', 'check_timeout', 'cwd', 'include', 'replace', 'allow'))
        for key in ('expected', 'counterexample'):
            for value in (None, 1, ' ', 'x\x00', 'x' * 501):
                spec = dict(self.feature, **{key: value})
                with self.assertRaises(HubError):
                    deliver.init_batch(dict(self.raw, features=[spec]), self.root)
                bad_specs.append(spec)
        cases = [dict(version=v) for v in (True, 1.0, '1', 2)]
        cases.extend([dict(extra=True), dict(features=[]), dict(features=None)])
        cases.extend(dict(features=[spec]) for spec in bad_specs)
        for fields in cases:
            with self.subTest(fields=fields), self.assertRaises(HubError):
                deliver.init_batch(self.raw, self.root, checklists=[first, self.file('bad', **fields)])
        for inline in (None, [], {}, [dict(self.feature, id='f1')]):
            with self.assertRaises(HubError):
                deliver.init_batch(dict(self.raw, features=inline), self.root, checklists=[first])
        self.assertFalse(self.directory.exists())

    @unittest.skipUnless(os.name == 'posix', 'POSIX links and FIFOs')
    def test_only_explicit_regular_files(self):
        path = self.file()
        alias = self.root / 'alias'
        alias.symlink_to(path)
        pipe = self.root / 'pipe'
        os.mkfifo(pipe)
        for invalid in (alias, pipe):
            with self.assertRaises(HubError):
                deliver.init_batch(self.raw, self.root, checklists=[invalid])
        self.assertFalse(self.directory.exists())

    def test_frozen_evidence(self):
        raw = dict(self.raw, features=[self.feature])
        deliver.init_batch(raw, self.root)
        old = json.loads(self.path.read_text())
        self.assertEqual(set(old['features'][0]),
                         set(self.feature) | {'env', 'links', 'network', 'read', 'check_timeout'})
        source = self.file()
        deliver.init_batch(self.raw, self.root, checklists=[source])
        record = dict(digest=deliver.plan_digest(old), inputs={'a': self.head}, commit=self.head,
                      passed=True, checks=[dict(command='true', exit_code=0)])
        (self.directory / 'feature-F1.json').write_text(json.dumps({'records': {self.head: record}}))
        self.file(features=[dict(self.feature, expected='新版')])

        def state():
            batch = deliver.Delivery(None, self.root, 'demo', 'a', 60)
            return deliver.feature_rows(self.directory, batch.manifest, self.head, [], incoming='a')[0]['state']

        self.assertEqual(state(), 'passed')
        with self.assertRaises(HubError):
            deliver.init_batch(self.raw, self.root, checklists=[source])
        deliver.init_batch(self.raw, self.root, replace=True, checklists=[source])
        self.assertEqual(state(), 'unverified')

    def test_corrupt(self):
        deliver.init_batch(self.raw, self.root)
        frozen = json.loads(self.path.read_text())
        incomplete = json.loads(self.path.read_text())
        del incomplete['items'][0]['core']
        del frozen['repo']
        with patch.object(deliver.Delivery, 'advance') as advance, \
                patch.object(deliver.Delivery, 'check_features') as check:
            for content in (json.dumps(frozen), json.dumps(incomplete), '{', 'null'):
                self.path.write_text(content)
                self.assertEqual(self.cli('run', 'demo', 'a', '--commit', self.head, '--land'), 3)
                self.assertEqual(self.cli('verify', 'demo'), 3)
            advance.assert_not_called()
            check.assert_not_called()
        self.assertEqual(run_safe_git(self.root, 'rev-parse', 'stage/test').stdout.strip(), self.head)
