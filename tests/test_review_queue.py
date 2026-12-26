import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_hub.config import scheduler_options
from agent_hub.dashboard_live import LiveView
from agent_hub.models import HubError
from agent_hub.review_queue import pending_development
from agent_hub.service import Service
from hub_fixtures import ensure_work_item
from test_shared_readonly import Held, wait_for


class ReviewQueueTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()

    def start(self, limits, total=10, agents=None):
        self.adapters = {key: Held(True) for key in ('a', 'b', 'c', 'r')}
        self.hub = Service(self.root / 'data', self.adapters, concurrency=total,
                           per_agent_concurrency=agents, review_limits=limits)
        self.addCleanup(self.hub.close)
        self.wid = ensure_work_item(self.hub)

    def submit(self, key, agent='a', role='development', parent=None, **options):
        args = dict(request_id=key, agent=agent, relation=role, related_task_id=parent,
                    prompt=key, work_item_id=self.wid, mode='read_only', cwd=str(self.repo))
        args.update(options)
        return self.hub.call('submit_task', args)['id']

    def state(self, ident):
        return self.hub.store.get(ident)['state']

    def finish(self, ident):
        task = self.hub.store.get(ident)
        self.adapters[task['agent']].gate(task['prompt']).set()
        self.assertTrue(wait_for(lambda: self.state(ident) == 'succeeded'), self.hub.store.get(ident))

    def test_opt_in_late_review_starts_at_nine_and_does_not_double_reserve(self):
        self.start({'reserve': 1})
        work = [self.submit(str(i), 'abc'[i % 3]) for i in range(15)]
        self.assertTrue(wait_for(lambda: len(self.hub.active) == 9 and len(self.hub.review_waits) == 6))
        snapshot = LiveView(self.hub).snapshot()
        self.assertTrue(all('预留全局' in q['queue_reason'] for q in snapshot['queued']))
        review = self.submit('review', 'r', 'review')
        self.assertTrue(wait_for(lambda: self.state(review) == 'running'))
        self.assertEqual(len(self.hub.active), 10)
        self.finish(work[0])
        self.assertTrue(wait_for(lambda: self.state(work[9]) == 'running'))
        self.assertEqual(len(self.hub.active), 10)
        self.finish(review)
        self.assertTrue(wait_for(lambda: len(self.hub.active) == 9))

    def test_agent_reservation_and_default_behaviour(self):
        self.start({'per_agent': {'r': 1}}, total=5, agents={'r': 2})
        first, second = self.submit('one', 'r'), self.submit('two', 'r')
        other = self.submit('unrelated', 'a')
        self.assertTrue(wait_for(lambda: second in self.hub.review_waits and self.state(other) == 'running'))
        self.assertEqual((self.state(first), self.state(second)), ('running', 'queued'))
        self.assertIn('执行器', self.hub.review_waits[second])
        review = self.submit('audit', 'r', 'review')
        self.assertTrue(wait_for(lambda: self.state(review) == 'running'))
        self.finish(first)
        self.assertTrue(wait_for(lambda: self.state(second) == 'running'))

    def test_default_does_not_reserve_or_limit_marked_candidates(self):
        self.start({}, total=2)
        first, second = [self.submit(str(i), review_required=True) for i in range(2)]
        self.assertTrue(wait_for(lambda: self.state(first) == self.state(second) == 'running'))

    def test_pending_admission_separates_items_and_requires_real_review_evidence(self):
        self.start({'max_pending': 1})
        first = self.submit('one', review_required=True)
        second = self.submit('two', review_required=True)
        self.assertTrue(wait_for(lambda: second in self.hub.review_waits))
        self.finish(first)
        other = self.submit('other', 'b', work_item_id=ensure_work_item(self.hub, 'other'), review_required=True)
        fix = self.submit('fix', 'c', 'rework', first)
        self.assertTrue(wait_for(lambda: self.state(other) == self.state(fix) == 'running'))
        self.assertEqual(self.state(second), 'queued')
        sha = 'a' * 40
        for index, text in enumerate(('PASS', 'VERDICT: FAIL\nVERDICT: PASS ' + sha)):
            bad = self.submit('invalid' + str(index), 'r', 'review', first, prompt=text)
            self.finish(bad)
            self.assertEqual(self.state(second), 'queued')
            self.assertNotIn('review_decision', self.hub.store.get(bad)['result'])
        review = self.submit('audit', 'r', 'review', first, prompt='VERDICT: FAIL ' + sha)
        self.finish(review)
        self.assertTrue(wait_for(lambda: self.state(second) == 'running'))
        self.assertEqual(self.hub.store.get(review)['result']['review_decision'], 'FAIL')
        with self.hub.store.connection() as db:
            self.assertEqual(pending_development(db, {self.wid})[self.wid], {second})

    def test_resolved_by_controller_not_executor_and_cancelled_development_releases_limit(self):
        self.start({'max_pending': 1})
        first, second, third = [self.submit(str(i), review_required=True) for i in range(3)]
        self.finish(first)
        note = dict(kind='system', operation_id='attention.resolved', status='completed', title='已处置')
        self.hub.store.event(first, 'activity', dict(note, provenance='executor_reported'))
        self.hub.call('record_activity', dict(request_id='early', task_id=first, event_id='working',
                                               activity=dict(note, status='started')))
        self.assertTrue(wait_for(lambda: second in self.hub.review_waits))
        with self.hub.store.connection() as db:
            self.assertEqual(pending_development(db, {self.wid})[self.wid], {first})
        with self.hub.lock, mock.patch.object(self.hub.scheduler_wakeup, 'set',
                                              wraps=self.hub.scheduler_wakeup.set) as wake:
            self.hub.call('record_activity', dict(request_id='note', task_id=first, event_id='done', activity=note))
            wake.assert_called_once_with()
        self.assertTrue(wait_for(lambda: self.state(second) == 'running'))
        self.hub.call('cancel_task', dict(task_id=second))
        self.assertTrue(wait_for(lambda: self.state(third) == 'running'))
        self.assertEqual(self.state(second), 'cancelled')

    def test_review_required_is_strict_and_replay_safe(self):
        self.start({'max_pending': 1})
        first = self.submit('one')
        self.assertEqual(first, self.submit('one', review_required=False))
        with self.assertRaises(HubError) as ctx:
            self.submit('one', review_required=True)
        self.assertEqual(ctx.exception.code, 'REQUEST_CONFLICT')
        for role, flag in [('development', 1), ('review', True), ('rework', True)]:
            with self.assertRaises(HubError) as ctx:
                self.submit('bad', 'r', role, first, review_required=flag)
            self.assertEqual(ctx.exception.code, 'INVALID_ARGUMENT')

    def test_review_config_leaves_development_capacity(self):
        config = self.root / 'config.json'
        self.assertNotIn('review_limits', scheduler_options(self.root))
        for value in (False, {'typo': 1}, {'reserve': 2}, {'reserve': True}, {'reserve': -1},
                      {'per_agent': {'a': 3}}, {'per_agent': {'b': 5}}, {'max_pending': False},
                      {'max_pending': -1}, {'max_pending': 1.1}):
            config.write_text(json.dumps({'concurrency': {'global': 2, 'per_agent': {'a': 3}, 'review': value}}))
            with self.subTest(value=value), self.assertRaises(HubError):
                scheduler_options(self.root)
        valid = dict(reserve=1, per_agent={'a': 2}, max_pending=2)
        config.write_text(json.dumps({'concurrency': {'global': 2, 'per_agent': {'a': 3}, 'review': valid}}))
        self.assertEqual(scheduler_options(self.root)['review_limits'], valid)
