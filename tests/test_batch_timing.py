import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub.batch_timing import measure
from agent_hub.store import Store
from agent_hub.work_items import WorkItems


class BatchTimingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / 'tasks.db')
        WorkItems(self.store)
        timer = patch('agent_hub.store.time.time', return_value=1)
        self.clock = timer.start()
        self.addCleanup(timer.stop)

    def create(self, name, wid='a', **fields):
        self.clock.return_value = 1
        return self.store.create(name, dict(work_item_id=wid, **fields))['id']

    def event(self, task, at, state):
        self.clock.return_value = at
        self.store.event(task, 'state', dict(state=state))

    def finish(self, task, at, state='succeeded'):
        self.clock.return_value = at
        self.store.finish(task, state, {})

    def measure(self):
        with self.store.connection() as db:
            db.execute('BEGIN')
            db.execute('PRAGMA query_only=ON')
            return measure(db, 'a')

    def test_parallel_roles_and_links(self):
        review = self.create('review', work_relation='review', slot_started=2)
        child = self.create('child', parent_id=review)
        fix = self.create('fix', parent_id=child, work_relation='rework', slot_started=4)
        last = self.create('last', slot_started=7)
        other = self.create('other', 'b', work_relation='review', slot_started=1)
        self.finish(other, 90)
        with self.store.connection(write=True) as db:
            db.execute("INSERT INTO work_item_members VALUES ('a',?,'linked',NULL,91,NULL)", (other,))
        self.event(review, 3, 'running')
        self.event(child, 3, 'running')
        self.event(child, 4, 'waiting_for_user')
        self.event(child, 5, 'running')
        self.finish(review, 5)
        self.finish(child, 6)
        self.finish(fix, 7, 'failed')
        self.finish(last, 9)
        self.assertEqual(self.measure(), dict(
            total_tasks=4, linked_tasks=1, timed_tasks=4, active_tasks=0, untimed_tasks=0,
            review_count=2, rework_count=1, explicit_rework_count=1, event_fallback_tasks=1, elapsed_seconds=8,
            queue_seconds=12, review_queue_seconds=3, worker_seconds=11,
            review_worker_seconds=6, development_worker_seconds=5, busy_seconds=7,
            overlap_seconds=3, peak_parallel=3))

    def test_empty_and_untrusted(self):
        self.assertIsNone(self.measure()['elapsed_seconds'])
        task = self.create('retry')
        self.store.update(task, state='running', slot_started=2)
        self.store.update(task, state='queued', slot_started=None)
        self.finish(task, 3, 'cancelled')
        for name, slot in [('bad', '2'), ('early', 0.5), ('late', 8), ('bool', True)]:
            task = self.create(name, slot_started=slot)
            self.event(task, 2, 'running')
            self.finish(task, 5)
        task = self.create('reverse')
        self.event(task, 4, 'running')
        self.event(task, 3, 'running')
        self.finish(task, 6)
        self.store.update(self.create('silent', slot_started=2), state='failed')
        self.store.update(self.create('restart', slot_started=2), state='running')
        self.store.recover()
        task = self.create('remote', slot_started=2)
        self.event(task, 9, 'delivery_unknown')
        self.finish(task, 100)
        self.create('pending')
        result = self.measure()
        self.assertEqual(result['active_tasks'], 1)
        self.assertEqual(result['untimed_tasks'], 9)
        self.assertIsNone(result['elapsed_seconds'])
        self.assertEqual(result['peak_parallel'], 0)

    def test_retry_and_touching_slots(self):
        task = self.create('retry')
        self.store.update(task, state='running', slot_started=2)
        self.store.update(task, state='queued', slot_started=None)
        self.store.update(task, state='running', slot_started=5)
        self.finish(task, 7, 'cancelled')
        self.finish(self.create('next', slot_started=7), 9)
        result = self.measure()
        self.assertEqual(result['queue_seconds'], 10)
        self.assertEqual(result['peak_parallel'], 1)
        self.assertEqual(result['overlap_seconds'], 0)
        self.assertEqual(result['worker_seconds'], 4)
