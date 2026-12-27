import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub.deliver import Delivery, init_batch
from agent_hub.models import HubError
from agent_hub.seatbelt import seatbelt_available
from agent_hub.service import Service
from agent_hub.work_item_summary import read_handoff, render_handoff
from hub_fixtures import Fake, ensure_work_item
from test_deliver import git


class SummaryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.hub = Service(self.root / 'data', {'fake': Fake()}, per_agent_concurrency={'fake': 0})
        self.addCleanup(self.hub.close)
        self.wid = ensure_work_item(self.hub)
        self.index = 0

    def add(self, role='development', target=None, answer='ok', state='succeeded', **extra):
        self.index += 1
        args = dict(request_id='task-' + str(self.index), agent='fake', mode='read_only', cwd=str(self.root),
                    prompt='secret body', work_item_id=self.wid, relation=role, related_task_id=target)
        task = self.hub.call('submit_task', dict(args, **extra))
        if state:
            self.hub.store.finish(task['id'], state, {'answer': answer})
        return task['id']

    def read(self, **args):
        return self.hub.call('get_work_item_summary', dict({'work_item_id': self.wid}, **args))

    def test_summary_is_read_only_and_not_limited_by_one_attempt_or_recent_events(self):
        dev = [self.add() for _ in range(15)]
        reviews = [self.add('review', dev[i % 15], 'FAIL' if not i else 'PASS') for i in range(75)]
        self.add(work_item_id=ensure_work_item(self.hub, 'outside'))
        for _ in range(25):
            self.hub.store.event(dev[0], 'progress', {'message': 'PRIVATE_BODY'})
        self.hub.call('claim_controller', dict(request_id='owner', task_id=self.wid, controller_id='owner'))
        token = self.hub.store.change_token()
        rows, cursor = [], None
        with patch.object(self.hub, 'submit', side_effect=AssertionError('read must not dispatch')):
            while True:
                page = self.read(limit=17, cursor=cursor)
                self.assertLess(len(json.dumps(page, ensure_ascii=False).encode()), 32768)
                self.assertNotIn('PRIVATE_BODY', str(page))
                self.assertNotIn('secret body', str(page))
                self.assertNotIn(str(self.root), str(page))
                rows.extend(page['rows'])
                cursor = page['next_cursor']
                if not cursor:
                    break
        self.assertEqual((len(rows), len(set(t['task_id'] for t in rows))), (90, 90))
        self.assertEqual({t['task_id'] for t in rows}, set(dev + reviews))
        self.assertEqual((rows[0]['task_id'], rows[0]['attention']), (reviews[0], 'review_failed'))
        self.assertEqual((page['totals']['reviews'], page['totals']['open_rejections']), (75, 1))
        self.assertEqual((page['states'], page['controller_epoch']), ({'succeeded': 90}, 1))
        self.assertEqual(self.hub.store.change_token(), token)
        self.assertEqual(len(self.hub.call('get_work_item', {'task_id': dev[0]})['attempts']), 1)
        self.assertIn(reviews[0], render_handoff(self.hub, self.wid))

    def test_strict_inputs_and_no_mixing_changed_snapshots(self):
        for args in ({}, {'work_item_id': ''}, {'work_item_id': self.wid, 'limit': True},
                     {'work_item_id': self.wid, 'limit': 101}, {'work_item_id': self.wid, 'include_events': True},
                     {'work_item_id': self.wid, 'cursor': 'abc:1'}, {'work_item_id': self.wid, 'limit': 0}):
            with self.subTest(args=args), self.assertRaises(HubError) as err:
                self.hub.call('get_work_item_summary', args)
            self.assertEqual(err.exception.code, 'INVALID_ARGUMENT')
        self.assertEqual(self.read()['rows'], [])
        self.assertEqual(self.read()['next_action'], 'inspect')
        a = self.add()
        self.add()
        with self.assertRaises(HubError) as err:
            self.read(work_item_id=a)
        self.assertEqual(err.exception.code, 'WORK_ITEM_NOT_FOUND')
        cursor = self.read(limit=1)['next_cursor']
        self.add()
        with self.assertRaises(HubError) as err:
            self.read(cursor=cursor)
        self.assertEqual(err.exception.code, 'SUMMARY_CHANGED')

    def test_review_failures_need_exact_resolution_and_full_untruncated_verdict(self):
        dev = self.add(review_required=True)
        failed = self.add('review', dev, 'FAIL')
        self.add('review', dev, 'PASS')
        sha = 'a' * 40
        bad = self.add('review', failed, f'VERDICT: FAIL\n{"x" * 8000}\nVERDICT: PASS {sha}',
                       prompt='当前目录检出的提交应为 ' + sha)
        rows = {r['task_id']: r for r in self.read()['rows']}
        self.assertEqual(rows[bad]['attention'], 'review_inconclusive')
        self.assertEqual(rows[failed]['attention'], 'review_failed')
        self.assertTrue(rows[dev]['awaiting_review'])
        proper = self.add('review', failed, f'VERDICT: PASS {sha}', prompt='审核 ' + sha)
        self.hub.call('record_activity', dict(request_id='stop', event_id='e', task_id=bad,
                                               activity=dict(kind='system', operation_id='attention.resolved',
                                                             status='completed', title='已核实')))
        rows = {r['task_id']: r for r in self.read()['rows']}
        self.assertEqual(rows[failed]['resolved_by'], proper)
        self.assertEqual(rows[bad]['resolution'], 'controller')
        self.assertEqual(self.read()['totals']['open_rejections'], 0)

    def test_task_linked_after_execution_and_quarantine_are_visible(self):
        task = self.hub.submit('historic', 'fake', 'ignored', str(self.root), 'read_only')
        self.hub.store.update(task['id'], workspace_quarantined=True)
        self.hub.store.finish(task['id'], 'succeeded', {'answer': 'ignored'})
        self.hub.call('link_task', dict(request_id='attach', work_item_id=self.wid, task_id=task['id']))
        row = self.read()['rows'][0]
        self.assertEqual((row['task_id'], row['attention']), (task['id'], 'merge_blocked'))

    def test_complete_json_handoff_aborts_on_snapshot_change(self):
        self.wid = self.hub.call('create_work_item', dict(request_id='budget',
                                 batch_policy={'capacity': 3, 'reserve': 1}))['work_item_id']
        ids = [self.add() for _ in range(103)]
        full = read_handoff(self.hub, self.wid)
        self.assertIsNone(full['next_cursor'])
        self.assertCountEqual(ids, [r['task_id'] for r in full['rows']])
        self.assertEqual(full['batch_policy']['reserve'], 1)
        self.assertIn('agent-hub report', render_handoff(self.hub, self.wid))

        def get_page(tool, args):
            if 'cursor' in args:
                self.add()
            return self.hub.call(tool, args)

        with patch('agent_hub.client.Client.call', side_effect=get_page):
            from agent_hub.client import Client
            with self.assertRaises(HubError) as err:
                read_handoff(Client(self.root), self.wid)
            self.assertEqual(err.exception.code, 'SUMMARY_CHANGED')

    @unittest.skipUnless(seatbelt_available(), 'needs macOS sandbox-exec')
    def test_summary_reads_current_evidence_and_never_runs_acceptance(self):
        repo = self.root / 'repo'
        repo.mkdir()
        git(repo, 'init', '-q', '-b', 'main')
        (repo / 'a').write_text('old')
        git(repo, 'add', 'a')
        git(repo, 'commit', '-qm', 'base')
        base = git(repo, 'rev-parse', 'HEAD')
        git(repo, 'branch', 'stage/test')
        (repo / 'a').write_text('new')
        git(repo, 'commit', '-qam', 'new')
        head = git(repo, 'rev-parse', 'HEAD')
        manifest = dict(batch='test', stage='stage/test', repo=str(repo), work_item_id=self.wid,
                        items=[dict(id='i', base=base, allow=['a'], checks=['true'])])
        init_batch(manifest, self.hub.root)
        self.assertEqual(self.read()['totals']['uncovered_items'], 1)
        manifest['features'] = [dict(id='F1', action='open\x1b[2J /Users/private token=SECRET',
                                     expected='新内容 api_key=SECRET', counterexample='旧内容 /Users/private',
                                     items=['i'], checks=['test "$(cat a)" = new # DO_NOT_PRINT'])]
        init_batch(manifest, self.hub.root, replace=True)
        self.assertEqual(self.read()['rows'][1]['missing'], ['i'])
        report = Delivery(self.hub, self.hub.root, 'test', 'i', 60).run(commit=head, land=True)
        self.assertTrue(report['landed'], report)
        with patch('agent_hub.deliver.run_acceptance', side_effect=AssertionError('must not execute')):
            page = self.read()
        self.assertEqual((page['next_action'], page['totals']['passed_features']), ('confirm', 1))
        self.assertEqual(page['rows'][1]['items'], ['i'])
        self.assertTrue(page['rows'][1]['checked_passed'])
        self.assertNotIn('\x1b', render_handoff(self.hub, self.wid))
        self.assertIn('联合验收通过', render_handoff(self.hub, self.wid))
        self.assertIn('预期  新内容', render_handoff(self.hub, self.wid))
        self.assertIn('反例  旧内容', render_handoff(self.hub, self.wid))
        self.assertEqual((page['rows'][1]['checked_sha'], page['rows'][2]['landed_sha']), (head, head))
        for forbidden in ('DO_NOT_PRINT', 'SECRET', '/Users/private', str(self.root)):
            self.assertNotIn(forbidden, str(page))
        (repo / 'b').write_text('another change')
        git(repo, 'add', 'b')
        git(repo, 'commit', '-qm', 'advance')
        git(repo, 'update-ref', 'refs/heads/stage/test', 'HEAD', head)
        page = self.read()
        self.assertEqual((page['rows'][1]['state'], page['next_action']), ('stale', 'verify'))
        (self.hub.root / 'deliveries/test/feature-F1.json').write_text('broken')
        page = self.read()
        self.assertEqual((page['totals']['unavailable_batches'], page['next_action']), (1, 'inspect'))
