import json
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from agent_hub import preflight
from agent_hub.models import HubError
from hub_fixtures import PausedServiceTestCase, ensure_work_item, git


class PreflightTest(PausedServiceTestCase):
    def setUp(self):
        super().setUp()
        self.wids = [ensure_work_item(self.service, f'w{i}') for i in range(3)]

    def send(self, index, goal='', files=(), **extra):
        args = dict(request_id=f'req{index}', mode='edit_worktree', agent='fake',
                    controller=f'ctrl{index}', prompt=f'private instruction {index}',
                    cwd=str(self.root), work_item_id=self.wids[index],
                    context={'contract_version': '1.0', 'payload': {
                        'work_scope': {'goal': goal, 'files': list(files)}}})
        return self.service.call('submit_task', dict(args, **extra))

    def test_concurrent_same_files_only_one_accepted_and_replay_is_safe(self):
        gate = threading.Barrier(2)

        def submit(i):
            gate.wait(5)
            try:
                return self.send(i, f'goal-{i}', ['./src/a.py'])
            except HubError as exc:
                return exc
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, range(2)))
        self.assertEqual(len(self.service.store.list()), 1)
        accepted = next(i for i, r in enumerate(results) if isinstance(r, dict))
        error = results[1 - accepted]
        self.assertEqual(error.code, 'TASK_OVERLAP')
        self.assertEqual(error.details['task_id'], results[accepted]['id'])
        self.assertEqual(error.details['reason'], 'same_file')
        self.assertNotIn('private', json.dumps(error.payload()))
        self.assertNotIn('src/a.py', json.dumps(error.payload()))
        self.assertEqual(self.service.work_items.members(self.wids[1 - accepted]), [])
        with patch.object(preflight, 'guard', side_effect=AssertionError('replay must bypass checks')):
            self.assertEqual(self.send(accepted, f'goal-{accepted}', ['./src/a.py'])['id'],
                             results[accepted]['id'])

    def test_scope_across_worktrees_and_independent_readers(self):
        git(self.root, 'init', '-q')
        git(self.root, '-c', 'user.name=A', '-c', 'user.email=a@test.local', 'commit', '--allow-empty', '-m', 'first')
        tree = self.root / 'alt'
        git(self.root, 'worktree', 'add', '--detach', str(tree), 'HEAD')
        first = self.send(0, '修复退费', ['src/a.py'])
        self.send(1, '独立任务', ['src/b.py'])
        self.send(2, '修复退费', ['src/a.py'], mode='read_only', request_id='reader')
        with self.assertRaises(HubError) as err:
            self.send(2, '修复退费', ['src/c.py'], cwd=str(tree))
        self.assertEqual(err.exception.details['reason'], 'same_goal')
        self.service.store.finish(first['id'], 'succeeded', {})
        self.send(2, '修复退费', ['src/a.py'], cwd=str(tree))

    def test_actual_activity_and_external_inputs(self):
        first = self.send(0)
        self.service.store.event(first['id'], 'activity', dict(
            kind='file_change', operation=dict(path='example.py', path_scope='workspace')))
        with self.assertRaises(HubError) as err:
            self.send(1, files=['example.py'])
        self.assertEqual(err.exception.code, 'TASK_OVERLAP')
        args = dict(cwd=str(self.root), goal='update API', files=['example.py'], self='this',
                    threads=[dict(id='this', status='active', files=['example.py']),
                             dict(id='done', status='idle', goal='update API'),
                             dict(id='reading', mode='read_only', status='active', goal='update API'),
                             dict(id='working', status='active', goal=' Update   api ')])
        with self.service.store.connection() as db:
            result = preflight.check(db, args)
        self.assertEqual([r['source'] for r in result['overlaps']], ['hub', 'thread'])
        self.assertEqual(result['overlaps'][1]['index'], 3)
        self.assertFalse(preflight.check(None, args)['hub_checked'])
        self.assertFalse(preflight.check(None, {'goal': 'a'})['threads_supplied'])

    def test_invalid_scope_rolls_back_and_default_prompt_is_not_leaked(self):
        for path in ('/absolute', '../outside', 'a/../b', 'c:\\bad'):
            with self.assertRaises(HubError):
                self.send(0, files=[path])
        self.send(0, prompt='check the whole project', context=None)
        with self.assertRaises(HubError) as err:
            self.send(1, prompt='Check the whole project', context=None)
        self.assertEqual(err.exception.details['reason'], 'same_goal')
        self.assertNotIn('_scope_repo', str(self.service.call('get_task', {
            'task_id': err.exception.details['task_id']})))
