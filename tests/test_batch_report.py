import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub.batch_report import render_report
from agent_hub.models import HubError
from agent_hub.service import Service
from agent_hub.ssh_client import TOOLS
from test_shared_readonly import Held, wait_for


class BatchReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.agents = {}
        for model in ('gpt-test', 'gemini-test', 'claude-review-only'):
            adapter = Held(True)
            adapter.model = model
            if 'review-only' not in model:
                adapter.capabilities = ['read_only', 'edit_worktree']
            self.agents[model] = adapter
        self.hub = Service(self.root / 'data', self.agents, concurrency=3, review_limits={'max_pending': 2})
        self.addCleanup(self.hub.close)
        self.wid = self.work('current')
        self.n = 0

    def work(self, name, category='ui'):
        return self.hub.call('create_work_item', dict(request_id='wi-' + name,
                             batch_policy=dict(category=category, capacity=5, reserve=3, max_pending=4)))['work_item_id']

    def report(self, wid=None):
        return self.hub.call('get_batch_report', {'work_item_id': wid or self.wid})

    def task(self, wid, role, model, state='succeeded', decision=None, **extra):
        self.n += 1
        with self.hub.lock:
            spec = dict(work_item_id=wid, work_relation=role, model=model, agent='historical-alias',
                        prompt='PRIVATE_PROMPT', cwd='PRIVATE_PATH',
                        mode='read_only' if role == 'review' else 'edit_worktree')
            ident = self.hub.store.create('task-' + str(self.n), dict(spec, **extra))['id']
            self.hub.store.finish(ident, state, {'review_decision': decision, 'answer': 'PRIVATE_ANSWER'})
            return ident

    def pair(self, wid, model, decision, reviewer='claude-review-only'):
        dev = self.task(wid, 'development', model)
        self.task(wid, 'review', reviewer, decision=decision, work_related_task_id=dev)
        return dev

    def series(self, model, outcomes, batches=3):
        for i, decision in enumerate(outcomes):
            self.pair(self.work('history-' + str(i % batches)), model, decision)

    def test_no_category_does_not_read_other_work_items_or_run_anything(self):
        wid = self.hub.call('create_work_item', {'request_id': 'old'})['work_item_id']
        self.assertNotIn('get_batch_report', TOOLS)
        token = self.hub.store.change_token()
        with patch('agent_hub.batch_report._history', side_effect=AssertionError), \
                patch.object(self.hub.store, 'read_result', side_effect=AssertionError), \
                patch.object(self.hub, 'submit', side_effect=AssertionError), \
                patch.object(self.agents['gpt-test'], 'diagnose', side_effect=AssertionError):
            report = self.report(wid)
            self.assertEqual(report['advice']['status'], 'no_category')
            self.assertIsNone(report['advice']['recommended_model'])
            self.assertIn('暂无有效时间区间', render_report(report))
        self.assertEqual(self.hub.store.change_token(), token)
        self.assertEqual(self.hub.store.list(), [])
        for args in ({}, {'work_item_id': 1}, {'work_item_id': ''}, {'work_item_id': self.wid, 'agent': 'a'}):
            with self.assertRaises(HubError) as err:
                self.hub.call('get_batch_report', args)
            self.assertEqual(err.exception.code, 'INVALID_ARGUMENT')
        with self.assertRaises(HubError) as err:
            self.report('unknown')
        self.assertEqual(err.exception.code, 'WORK_ITEM_NOT_FOUND')

    def test_only_clear_separation_across_batches_and_models_yields_advice(self):
        self.series('gpt-test', ['PASS'] * 5)
        self.series('gemini-test', ['FAIL'] * 4)
        self.assertEqual(self.report()['advice']['status'], 'insufficient_data')
        self.pair(self.work('history-1'), 'gemini-test', 'FAIL')
        self.series('retired', ['PASS'] * 6)
        self.series('claude-review-only', ['PASS'] * 6)
        self.pair(self.wid, 'gpt-test', 'FAIL')
        self.pair(self.work('other', 'cli'), 'gpt-test', 'FAIL')
        self.pair(self.work('stale'), 'gpt-test', 'FAIL')
        with self.hub.store.connection(write=True) as db:
            db.execute("UPDATE tasks SET created=? WHERE json_extract(data,'$.work_item_id')=?",
                       (time.time() - 91 * 86400, self.work_id('stale')))
        token = self.hub.store.change_token()
        with patch.object(self.hub.store, 'read_result', side_effect=AssertionError), \
                patch.object(self.hub, 'submit', side_effect=AssertionError):
            report = self.report()
        self.assertEqual(report['effective_limits'], dict(capacity=3, reserve=2, max_pending=2))
        self.assertEqual(report['advice']['recommended_model'], 'gpt-test')
        self.assertEqual(report['advice']['unclassified'], 12)
        self.assertEqual([r['samples'] for r in report['advice']['models']], [5, 5])
        self.assertIn('gpt-test', render_report(report))
        self.assertEqual(self.hub.store.change_token(), token)
        for private in (self.work_id('history-1'), 'PRIVATE_', 'historical-alias', str(self.root)):
            self.assertNotIn(private, json.dumps(report))
        self.series('gemini-test', ['PASS'] * 6)
        self.assertEqual(self.report()['advice']['status'], 'inconclusive')

    def work_id(self, name):
        with self.hub.store.connection() as db:
            row = db.execute('SELECT response FROM work_item_requests WHERE request_id=?', ('wi-' + name,)).fetchone()
        return json.loads(row[0])['work_item_id']

    def test_exclusions_cannot_inflate_success_or_mask_missing_evidence(self):
        wid = self.work('history-0')
        first = self.pair(wid, 'gemini-test', 'FAIL')
        self.task(wid, 'review', 'gpt-test', decision='PASS', work_related_task_id=first)
        self.task(wid, 'rework', 'gemini-test', work_related_task_id=first)
        self.task(wid, 'development', 'gemini-test', state='timed_out')
        self.task(wid, 'development', 'gemini-test', mode='read_only')
        self.task(wid, 'development', 'gemini-test', merge_blocked=True)
        self.pair(wid, 'gemini-test', 'PASS', reviewer='gemini-other')
        self.pair(wid, 'gemini-test', None)
        self.pair(wid, 'gemini-test', 'PASS', reviewer='unknown')
        other = self.task(wid, 'development', 'gemini-test')
        self.task(self.work('history-1'), 'review', 'gpt-test', decision='PASS', work_related_task_id=other)
        self.series('gemini-test', ['PASS'] * 6)
        self.series('gpt-test', ['FAIL'] * 6)
        advice = self.report()['advice']
        self.assertIsNone(advice['recommended_model'])
        row = next(g for g in advice['models'] if g['model'] == 'gemini-test')
        self.assertEqual((row['samples'], row['passed'], row['rejected']), (7, 6, 1))
        self.assertEqual((row['execution_failed'], row['invalid'], row['unreviewed']), (1, 4, 1))
        self.assertIn('low_coverage', row['exclusions'])

    def test_one_large_batch_does_not_supply_the_whole_comparison(self):
        self.series('gemini-test', ['PASS'] * 5, batches=1)
        self.series('gpt-test', ['FAIL'] * 5)
        data = self.report()['advice']
        self.assertEqual(data['status'], 'insufficient_data')
        self.assertIn('concentrated', data['models'][0]['exclusions'])
        self.assertIn('few_batches', data['models'][0]['exclusions'])

    def test_live_service_timestamps_do_not_appear_in_legacy_task_responses(self):
        task = self.hub.call('submit_task', dict(request_id='a', work_item_id=self.wid, agent='gpt-test',
                          mode='read_only', prompt='ok', cwd=str(self.root)))
        self.assertTrue(wait_for(lambda: self.hub.store.get(task['id'])['state'] == 'running'))
        self.assertNotIn('slot_started', self.hub.call('get_task', {'task_id': task['id']}))
        self.assertEqual(self.report()['timing']['active_tasks'], 1)
        self.agents['gpt-test'].gate('ok').set()
        self.assertTrue(wait_for(lambda: self.hub.store.get(task['id'])['state'] == 'succeeded'))
        timing = self.report()['timing']
        self.assertEqual(timing['timed_tasks'], 1)
        self.assertEqual(timing['peak_parallel'], 1)
        self.assertGreaterEqual(timing['worker_seconds'], 0)
        self.assertEqual(timing['event_fallback_tasks'], 0)
