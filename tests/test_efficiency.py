import json
import os
import subprocess
import sys
from unittest.mock import patch

from agent_hub.efficiency import report
from hub_fixtures import PausedServiceTestCase, ensure_work_item


class EfficiencyTest(PausedServiceTestCase):
    def sample(self, request, wid, *, relation='development', target=None, state='succeeded', timed=True):
        store = self.service.store
        args = dict(request_id=request, agent='fake', prompt='never disclose the payload ' + request,
                    mode='edit_worktree', cwd=str(self.root), work_item_id=wid,
                    relation=relation, related_task_id=target)
        task = self.service.call('submit_task', args)
        if timed:
            store.update(task['id'], state='running', slot_started=task['created'] + 7,
                         model='test-v1', resume_receipts={'a': 'resume', 'b': 'resume'})
        if state:
            with patch('agent_hub.store.time.time', return_value=task['created'] + 19):
                store.finish(task['id'], state, {})
        return task['id']

    def test_roles_missing_times_and_interventions(self):
        wid = ensure_work_item(self.service)
        a = self.sample('one', wid, state='failed')
        public = self.service.call('get_task', {'task_id': a})
        self.assertFalse({'slot_started', '_scope_repo'} & public.keys())
        self.sample('fix', wid, relation='rework', target=a)
        self.sample('old', wid, timed=False)
        another = ensure_work_item(self.service, 'other')
        self.sample('live', another, state=None)
        with self.service.store.connection() as db:
            result = report(db, {})
        self.assertEqual((result['work_items'], result['reworks'], result['interventions']), (1, 1, 2))
        rows = {(r['relation'], r['model']): r for r in result['groups']}
        dev = rows['development', 'test-v1']
        self.assertEqual((dev['median_queue_s'], dev['median_run_s'], dev['succeeded']), (7, 12, 0))
        self.assertIsNone(rows['development', 'unknown']['median_run_s'])
        self.assertNotIn('never disclose', str(result))
        self.assertNotIn(str(self.root), str(result))

    def test_recent_limit_and_explicit_selection_and_cli(self):
        jobs = []
        for i in range(11):
            wid = ensure_work_item(self.service, f'item{i}')
            jobs.append(wid)
            self.sample(f'task{i}', wid)
        with self.service.store.connection() as db:
            self.assertEqual(report(db, {})['work_items'], 10)
            self.assertEqual(report(db, {'work_items': [jobs[0], jobs[0]]})['work_items'], 1)
        old = self.service.store.change_token()
        out = subprocess.check_output([sys.executable, '-m', 'agent_hub', 'efficiency',
                                       '--data-dir', str(self.service.root)],
                                      env=dict(os.environ, AGENT_HUB_DATA_DIR=str(self.service.root)))
        self.assertEqual(json.loads(out)['work_items'], 10)
        self.assertEqual(self.service.store.change_token(), old)

    def test_boolean_or_fallback_starts_do_not_count_as_exact_timings(self):
        from agent_hub.batch_timing import measure
        wid = ensure_work_item(self.service)
        store = self.service.store
        for name, slot in [('invalid', True), ('legacy', None)]:
            with patch('agent_hub.store.time.time', return_value=1):
                task = self.sample(name, wid, timed=False, state=None)
                store.update(task, slot_started=slot)
            with patch('agent_hub.store.time.time', return_value=2):
                store.event(task, 'state', {'state': 'running'})
            with patch('agent_hub.store.time.time', return_value=4):
                store.finish(task, 'succeeded', {})
        with store.connection() as db:
            batch = measure(db, wid)
            data = report(db, {})
        self.assertEqual((batch['untimed_tasks'], batch['event_fallback_tasks']), (1, 1))
        self.assertEqual((data['groups'][0]['attempts'], data['groups'][0]['timed']), (2, 0))

    def test_late_links_and_unknown_remote_intervals_do_not_inflate_work(self):
        wid = ensure_work_item(self.service)
        self.sample('uncertain', wid, state='delivery_unknown')
        task = self.service.submit('legacy', 'fake', 'old', str(self.root), 'read_only')
        self.service.call('link_task', dict(request_id='link', work_item_id=wid, task_id=task['id']))
        with self.service.store.connection() as db:
            data = report(db, {})
        self.assertEqual(len(data['groups']), 1)
        self.assertEqual(data['groups'][0]['timed'], 0)
        self.assertEqual(data['work_items'], 1)
