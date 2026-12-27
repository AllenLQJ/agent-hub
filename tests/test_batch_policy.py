import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_hub.client import Client
from agent_hub.models import HubError
from agent_hub.review_queue import effective_limits
from agent_hub.service import Service
from test_shared_readonly import Held, wait_for


class BatchPolicyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.adapters = {key: Held(True) for key in ('dev', 'check')}

    def start(self, total=6, **kw):
        self.hub = Service(self.root / 'data', self.adapters, concurrency=total, **kw)
        self.addCleanup(self.close_hub, self.hub)
        return self.hub

    def close_hub(self, hub):
        if not hub.stopping.is_set():
            hub.close()

    def new(self, key, **policy):
        args = dict(request_id=key)
        if policy:
            args['batch_policy'] = policy
        return self.hub.call('create_work_item', args)['work_item_id']

    def submit(self, key, wid, *, agent='dev', role='development', prompt=None, **extra):
        return self.hub.call('submit_task', dict(request_id=key, agent=agent, prompt=prompt or key,
                                                 work_item_id=wid, mode='read_only', relation=role,
                                                 cwd=str(self.repo), **extra))['id']

    def read(self, key):
        return self.hub.store.get(key)['state']

    def finish(self, key):
        task = self.hub.store.get(key)
        self.adapters[task['agent']].gate(task['prompt']).set()
        self.assertTrue(wait_for(lambda: self.read(key) == 'succeeded'))

    def test_create_is_strict_idempotent_and_preserves_legacy_digest_and_response(self):
        self.start()
        for invalid in ({}, [], {'cap': 2}, {'capacity': 0}, {'capacity': 33}, {'reserve': 1},
                        {'reserve': 2, 'capacity': 2}, {'max_pending': 10001}, {'reserve': -1},
                        {'category': '/path'}, {'category': 3}, {'category': 'a' * 65},
                        {'capacity': True}, {'max_pending': False}, {'reserve': 0.0}):
            with self.subTest(invalid=invalid), self.assertRaises(HubError) as exc:
                self.hub.call('create_work_item', dict(request_id='bad', batch_policy=invalid))
            self.assertEqual(exc.exception.code, 'INVALID_ARGUMENT')
        args = dict(request_id='new', batch_policy={'category': '后端', 'capacity': 3, 'reserve': 1})
        receipt = self.hub.call('create_work_item', args)
        self.assertEqual(receipt['batch_policy'], args['batch_policy'])
        self.assertEqual(receipt, self.hub.call('create_work_item', args))
        with self.assertRaises(HubError) as exc:
            self.new('new', capacity=2)
        self.assertEqual(exc.exception.code, 'REQUEST_CONFLICT')
        old = self.hub.call('create_work_item', dict(request_id='old'))
        self.assertNotIn('batch_policy', old)
        content = dict(tool='create_work_item', title='工作项', acceptance=None)
        digest = hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        with self.hub.store.connection() as db:
            stored = db.execute("SELECT digest FROM work_item_requests WHERE request_id='old'").fetchone()
        self.assertEqual(digest, stored[0])
        client = Client(self.root)
        client.call = Mock()
        client.create_work_item('x')
        client.call.assert_called_once_with('create_work_item', dict(request_id='x', title='工作项'))
        client.create_work_item('new', batch_policy=args['batch_policy'])
        client.call.assert_called_with('create_work_item', dict(args, title='工作项'))

    def test_pool_is_local_to_one_batch_and_review_cannot_exceed_cap(self):
        self.start()
        batch = self.new('item', capacity=3, reserve=1)
        outside = self.new('other')
        with self.hub.lock:
            dev = [self.submit(str(i), batch) for i in range(4)]
            free = self.submit('free', outside)
            reviews = [self.submit('audit' + str(i), batch, agent='check', role='review') for i in range(2)]
        self.assertTrue(wait_for(lambda: len(self.hub.active) == 4 and reviews[1] in self.hub.review_waits))
        self.assertEqual([self.read(i) for i in dev], ['running'] * 2 + ['queued'] * 2)
        self.assertEqual(self.read(free), 'running')
        self.assertEqual(self.read(reviews[0]), 'running')
        self.assertIn('批次并发', self.hub.review_waits[reviews[1]])
        self.finish(reviews[0])
        self.assertTrue(wait_for(lambda: self.read(reviews[1]) == 'running'))
        self.finish(reviews[1])
        self.assertTrue(wait_for(lambda: '预留' in self.hub.review_waits.get(dev[2], '')))
        self.finish(dev[0])
        self.assertTrue(wait_for(lambda: self.read(dev[2]) == 'running'))
        self.assertEqual(self.read(dev[3]), 'queued')
        self.assertGreater(self.hub.store.get(dev[2])['slot_started'], 0)

    def test_pending_receipt_and_batch_policy_survive_restart_and_resolution_wakes_scheduler(self):
        hub = self.start()
        batch = self.new('item', capacity=3, reserve=1, max_pending=1)
        first = self.submit('first', batch, review_required=True)
        self.finish(first)
        hub.close()
        self.start(total=1)
        self.assertEqual(self.new('item', capacity=3, reserve=1, max_pending=1), batch)
        second = self.submit('second', batch, review_required=True)
        self.assertTrue(wait_for(lambda: '待审' in self.hub.review_waits.get(second, '')))
        with self.hub.lock, patch.object(self.hub.scheduler_wakeup, 'set', wraps=self.hub.scheduler_wakeup.set) as wake:
            self.hub.call('record_activity', dict(request_id='resolved', event_id='receipt', task_id=first,
                          activity=dict(kind='system', operation_id='attention.resolved',
                                        status='completed', title='明确处置')))
            self.assertTrue(wake.called)
        self.assertTrue(wait_for(lambda: self.read(second) == 'running'))

    def test_strictest_pending_rule_wins_and_exact_receipt_releases_it(self):
        self.start(review_limits={'max_pending': 1})
        batch = self.new('item', capacity=4, reserve=1, max_pending=3)
        a, b = (self.submit(key, batch, review_required=True) for key in ('first', 'second'))
        self.finish(a)
        other = self.submit('plain', batch)
        self.assertTrue(wait_for(lambda: self.read(other) == 'running' and b in self.hub.review_waits))
        review = self.submit('review', batch, role='review', agent='check', related_task_id=a,
                             prompt='VERDICT: FAIL ' + 'c' * 40)
        self.finish(review)
        self.assertTrue(wait_for(lambda: self.read(b) == 'running'))
        self.assertEqual(effective_limits(dict(max_pending=2), 6, 3)['max_pending'], 2)
        self.assertEqual(effective_limits(dict(capacity=4, reserve=3), 1, 0),
                         dict(capacity=1, reserve=0, max_pending=0))
