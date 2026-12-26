import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
from unittest import mock

from agent_hub import deliver
from agent_hub.deliver import Delivery, init_batch, parse_manifest, render, verify_batch
from agent_hub.models import HubError
from agent_hub.seatbelt import seatbelt_available, sensitive_read_conflict
from agent_hub.store import Store
from agent_hub.verification import Verification
from agent_hub.work_items import WorkItems

ENV = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
AGENTS = {
    'antigravity': {'model': 'gemini-4-neon-medium', 'quota': {'pool': 'antigravity_gemini', 'state': 'normal'}},
    'antigravity_claude': {'model': 'claude-opus', 'quota': {'pool': 'antigravity_claude_gpt', 'state': 'normal'}},
    'codex': {'model': 'gpt-6', 'quota': {'pool': 'codex', 'state': 'normal'}},
    'mystery': {},
}


def git(repo, *args, **env):
    done = subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com', '-C', str(repo), *args],
                          env={**ENV, 'GIT_CONFIG_GLOBAL': os.devnull, **env}, capture_output=True, text=True)
    if done.returncode:
        raise AssertionError(done.stderr)
    return done.stdout.strip()


class FakeHub:
    """Hub RPC double: finished tasks, idempotent submit_task, scripted review answers."""

    def __init__(self):
        self.tasks = {}
        self.submitted = {}
        self.dispatches = 0
        self.refuse = 0
        self.answers = ['VERDICT: PASS {commit}']
        self.stale = False
        self.review_model = 'gpt-6'
        self.receipts = {}

    def add_task(self, task_id, repo, workspace, **extra):
        self.tasks[task_id] = {'task': {
            'id': task_id, 'state': 'succeeded', 'mode': 'edit_worktree', 'agent': 'antigravity',
            'model': AGENTS['antigravity']['model'], 'workspace': str(workspace), 'workspace_branch': 'hub/' + task_id,
            'workspace_commondir': str(Path(repo) / '.git'), **extra}, 'result': {'state': 'succeeded'}}

    def call(self, tool, arguments, timeout=None):
        if tool == 'list_agents':
            return AGENTS
        if tool == 'record_activity':
            existing = self.receipts.setdefault(arguments['request_id'], arguments)
            assert existing == arguments
            return {'ok': True}
        if tool == 'submit_task':
            if self.stale:
                raise HubError('CONTROLLER_STALE', 'stale')
            known = self.submitted.get(arguments['request_id'])
            request = {k: v for k, v in arguments.items() if not k.startswith('controller')}
            if known:
                assert known[0] == request, 'replayed with different arguments'
                return {'id': known[1]}
            if self.refuse:
                self.refuse -= 1
                raise HubError('QUOTA_EXHAUSTED', 'no quota')
            self.dispatches += 1
            task_id = f'review{self.dispatches}'
            commit = git(arguments['cwd'], 'rev-parse', 'HEAD')
            answer = self.answers[min(self.dispatches, len(self.answers)) - 1]
            result = answer if isinstance(answer, dict) else {'state': 'succeeded',
                                                              'answer': answer.format(commit=commit)}
            self.tasks[task_id] = {'task': {'id': task_id, 'state': result['state'], 'agent': arguments['agent'],
                                            'model': self.review_model}, 'result': result}
            self.submitted[arguments['request_id']] = (request, task_id)
            return {'id': task_id}
        entry = self.tasks[arguments['task_id']]
        if tool == 'wait_for_task':
            return {'state': entry['task']['state'], 'next_seq': 0}
        return entry['task' if tool == 'get_task' else 'result']


@unittest.skipUnless(seatbelt_available(), 'needs macOS sandbox-exec')
class DeliverTest(unittest.TestCase):
    """A shell-only project: nothing here is Python or knows about this repository."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.hub_dir, self.repo = self.root / 'hub', self.root / 'repo'
        self.hub_dir.mkdir(mode=0o700)
        store = Store(self.hub_dir / 'tasks.db')
        self.verification = Verification(store, None)
        self.items = WorkItems(store)
        self.wid = self.items.create('create')['work_item_id']
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'main')
        self.write(self.repo, 'greet.sh', 'echo hello\n')
        self.write(self.repo, 'check.sh', 'test "$(sh greet.sh)" = "$1"\n')
        self.base = self.commit(self.repo, 'base')
        git(self.repo, 'branch', 'stage/b')
        self.hub = FakeHub()
        for target in ('pause',):
            patcher = mock.patch.object(Delivery, target, lambda *_: None)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def write(root, name, text):
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    @staticmethod
    def commit(repo, message):
        git(repo, 'add', '-A')
        git(repo, 'commit', '-qm', message)
        return git(repo, 'rev-parse', 'HEAD')

    def task(self, name, files, base=None):
        task_id = self.items.store.create('dev-' + name, {'work_item_id': self.wid})['id']
        workspace = self.root / ('ws-' + name)
        git(self.repo, 'worktree', 'add', '-q', '-b', 'hub/' + task_id, str(workspace), base or self.base)
        for path, text in files.items():
            self.write(workspace, path, text)
        commit = self.commit(workspace, name)
        self.hub.add_task(task_id, self.repo, workspace, work_item_id=self.wid, work_relation='development')
        return task_id, commit

    def manifest(self, **item):
        entry = {'id': 'i', 'base': self.base, 'allow': ['greet.sh'], 'checks': ['sh check.sh hi'], **item}
        return {'batch': 'b', 'repo': str(self.repo), 'stage': 'stage/b', 'work_item_id': self.wid, 'items': [entry]}

    def init(self, *others, replace=False, **item):
        manifest = self.manifest(**item)
        manifest['items'] += others
        init_batch(manifest, self.hub_dir, replace)

    def run_item(self, item='i', land=True, timeout=120, lease=None, **source):
        return Delivery(self.hub, self.hub_dir, 'b', item, timeout, lease).run(land=land, **source)

    def claim(self, name):
        result = self.verification.claim('claim-' + name, self.wid, name)
        return {key: result[key] for key in ('controller_id', 'controller_epoch')}

    def stage(self):
        return git(self.repo, 'rev-parse', 'stage/b')

    def test_item_goes_from_task_to_stage_and_replay_only_reports(self):
        self.init(core=True, reviewers=['codex'])
        task_id, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        report = self.run_item(task_id=task_id)
        self.assertEqual((report['outcome'], report['landed'], self.stage()), ('done', True, commit), report['reason'])
        page = render(report)
        for text in (commit, 'greet.sh', '退出码 0', 'sh check.sh hi', 'VERDICT: PASS'):
            self.assertIn(text, page)
        self.assertLess(len(page.splitlines()), 40)
        with mock.patch.object(deliver, 'run_acceptance', side_effect=AssertionError('re-run')):
            again = self.run_item(task_id=task_id)
        self.assertEqual((again['landed'], self.hub.dispatches, self.stage()), (True, 1, commit))

    def test_failed_acceptance_is_not_reviewed_or_landed_and_can_be_retried(self):
        self.init(core=True, reviewers=['codex'])
        task_id, _ = self.task('a', {'greet.sh': 'echo wrong; echo details >&2\n'})
        report = self.run_item(task_id=task_id)
        self.assertEqual((report['outcome'], report['checks'][0]['exit_code']), ('failed', 1))
        self.assertEqual((self.hub.dispatches, self.stage()), (0, self.base))
        self.assertIn('details', '\n'.join(self.run_item(task_id=task_id)['checks'][0]['tail']) + 'details')

    def test_sandbox_unavailable_is_a_failure_never_an_unsandboxed_run(self):
        self.init(checks=[f'touch {self.root}/escaped'])
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        broken = self.root / 'broken'
        broken.write_text('#!/bin/sh\nexit 71\n')
        broken.chmod(0o755)
        for patch in (mock.patch.object(deliver, 'seatbelt_unavailable_reason', return_value='not macOS'),
                      mock.patch.object(deliver, 'wrap_command', lambda argv, profile: [str(broken), *argv]),
                      mock.patch.object(deliver, 'wrap_command', lambda argv, profile: argv)):
            with patch:
                report = self.run_item(commit=commit)
            self.assertEqual((report['outcome'], report['checks'], self.stage()), ('failed', [], self.base))
            self.assertIn('沙箱不可用', report['reason'])
        self.assertFalse((self.root / 'escaped').exists())

    def test_land_needs_a_record_for_exactly_this_commit_and_manifest(self):
        self.init()
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        delivery = Delivery(self.hub, self.hub_dir, 'b', 'i', 60)
        head, target, _ = delivery.prepare({'commit': commit, 'authors': []})
        with self.assertRaises(deliver.Stop):
            delivery.land(head, target)  # no acceptance yet
        delivery.accept(target)
        amended = git(self.root / 'ws-a', 'commit-tree', '-p', self.base, '-m', 'other', f'{commit}^{{tree}}')
        delivery.state['records'][amended] = dict(delivery.state['records'][target], acceptance=None)
        delivery.save()
        with self.assertRaises(deliver.Stop):
            delivery.land(head, amended)  # same content, different commit
        self.init(replace=True, checks=['sh check.sh hi', 'true'])
        with self.assertRaises(deliver.Stop):
            delivery.land(head, target)  # accepted under the previous commands
        self.assertEqual(self.stage(), self.base)
        self.assertEqual(self.run_item(commit=commit)['checks'][1]['command'], 'true')
        self.assertEqual(self.stage(), commit)

    def test_manifest_cannot_be_replaced_between_the_last_check_and_the_ref_update(self):
        self.init()
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        real, blocked = deliver.run_safe_git, []

        def racing(repo, *args, **kwargs):
            if args[:3] == ('update-ref', '--no-deref', 'refs/heads/stage/b'):
                thread = threading.Thread(target=lambda: self.init(replace=True, checks=['false']))
                thread.start()
                thread.join(0.3)
                blocked.append(thread)
                self.assertTrue(thread.is_alive())
            return real(repo, *args, **kwargs)

        with mock.patch.object(deliver, 'run_safe_git', racing):
            self.assertTrue(self.run_item(commit=commit)['landed'])
        blocked[0].join(10)

    def test_moved_stage_gives_a_new_commit_that_is_accepted_and_reviewed_again(self):
        other = {'id': 'j', 'base': self.base, 'allow': ['other.sh'], 'checks': ['test -f other.sh']}
        self.init(other, core=True, reviewers=['codex'], checks=['sh check.sh hi && pwd'])
        task_id, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        first = self.run_item(task_id=task_id, land=False)
        self.assertEqual((first['commit'], first['landed'], self.stage()), (commit, False, self.base))
        _, second = self.task('c', {'other.sh': 'true\n'})
        self.assertTrue(self.run_item('j', commit=second)['landed'])
        report = self.run_item(task_id=task_id)
        landed = self.stage()
        self.assertEqual((report['landed'], report['commit'], self.hub.dispatches), (True, landed, 2), report['reason'])
        self.assertNotEqual(landed, commit)
        self.assertEqual(git(self.repo, 'rev-list', '--count', f'{second}..{landed}'), '1')
        self.assertEqual(git(self.repo, 'show', f'{landed}:greet.sh'), 'echo hi')
        self.assertIn('Delivered-From: ' + commit, git(self.repo, 'log', '-1', '--format=%B', landed))
        self.assertTrue(self.run_item(task_id=task_id)['landed'])
        self.assertEqual((self.stage(), self.hub.dispatches), (landed, 2))

    def test_task_dispatched_from_a_stage_that_moved_after_the_manifest_was_frozen(self):
        self.init({'id': 'j', 'base': self.base, 'allow': ['other.sh'], 'checks': ['true']})
        _, second = self.task('c', {'other.sh': 'true\n'})
        self.run_item('j', commit=second)
        task_id, commit = self.task('a', {'greet.sh': 'echo hi\n'}, base=second)
        report = self.run_item(task_id=task_id)
        self.assertEqual((report['landed'], self.stage(), report['paths']), (True, commit, ['greet.sh']), report)
        outside, _ = self.task('d', {'greet.sh': 'echo hi\n# 2\n', 'other.sh': 'false\n'}, base=commit)
        self.assertIn('other.sh', self.run_item(task_id=outside)['reason'])
        self.init(replace=True, base=commit)
        stale, _ = self.task('e', {'greet.sh': 'echo hi\n# 3\n'}, base=second)
        self.assertIn('base', self.run_item(task_id=stale)['reason'])

    def test_crash_after_landing_does_not_land_twice(self):
        other = {'id': 'j', 'base': self.base, 'allow': ['other.sh'], 'checks': ['true']}
        self.init(other)
        _, second = self.task('c', {'other.sh': 'true\n'})
        self.run_item('j', commit=second)
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        original = Delivery.land

        def crash(delivery, head, target):
            original(delivery, head, target)
            raise KeyboardInterrupt

        with mock.patch.object(Delivery, 'land', crash), self.assertRaises(KeyboardInterrupt):
            self.run_item(commit=commit)
        landed = self.stage()
        report = self.run_item(commit=commit)
        self.assertEqual((report['landed'], report['commit'], self.stage()), (True, landed, landed))

    def test_crash_around_review_dispatch_replays_the_same_request(self):
        self.init(core=True, reviewers=['codex'])
        task_id, _ = self.task('a', {'greet.sh': 'echo hi\n'})
        real = self.hub.call

        def accepted_then_lost(tool, arguments, timeout=None):
            answer = real(tool, arguments)
            if tool == 'submit_task':
                raise KeyboardInterrupt
            return answer

        with mock.patch.object(self.hub, 'call', accepted_then_lost), self.assertRaises(KeyboardInterrupt):
            self.run_item(task_id=task_id)
        self.assertTrue(self.run_item(task_id=task_id)['landed'])
        self.assertEqual(self.hub.dispatches, 1)

    def test_quota_waits_release_the_stage_and_never_skip_the_review(self):
        self.init({'id': 'j', 'base': self.base, 'allow': ['other.sh'], 'checks': ['true']},
                  core=True, reviewers=['codex'])
        task_id, _ = self.task('a', {'greet.sh': 'echo hi\n'})
        _, second = self.task('c', {'other.sh': 'true\n'})
        self.hub.refuse = 1
        self.hub.answers = [{'state': 'failed', 'errors': ['usage limit reached']}, 'VERDICT: PASS {commit}']
        waits = []

        def wait(_client, targets, _timeout):
            waits.append(targets)
            if len(waits) == 1:
                self.assertTrue(self.run_item('j', commit=second, timeout=30)['landed'])
            return 'ready', {}

        with mock.patch.object(deliver, 'wait_for_quota', wait):
            report = self.run_item(task_id=task_id)
        self.assertTrue(report['landed'], report['reason'])
        self.assertEqual((waits, self.hub.dispatches), ([['codex'], ['codex']], 2))
        self.hub.refuse = 9
        third, _ = self.task('d', {'greet.sh': 'echo hi\n', 'extra.sh': 'true\n'}, base=self.stage())
        self.init(replace=True, core=True, reviewers=['codex'], base=self.stage(), allow=['extra.sh'])
        with mock.patch.object(deliver, 'wait_for_quota', side_effect=[('unreadable', {})] * 3 + [('timeout', {})]):
            self.assertEqual(self.run_item(task_id=third)['outcome'], 'timeout')
        self.assertEqual(self.hub.refuse, 5)

    def test_review_verdicts(self):
        self.init(core=True, reviewers=['codex'])
        cases = (('P1 a.py:1 bad\nVERDICT: FAIL {commit}', 'failed'), ('PASS', 'needs_controller'),
                 ('VERDICT: PASS ' + 'a' * 40, 'needs_controller'),
                 ('VERDICT: PASS {commit}\nVERDICT: FAIL {commit}', 'needs_controller'),
                 ({'state': 'failed', 'errors': ['crashed']}, 'needs_controller'))
        for index, (answer, expected) in enumerate(cases):
            with self.subTest(answer=answer):
                self.hub.answers = [answer] * (index + 1)
                task_id, _ = self.task('v' + str(index), {'greet.sh': f'echo hi # {index}\n'})
                report = self.run_item(task_id=task_id)
                self.assertEqual((report['outcome'], self.stage()), (expected, self.base))
                if isinstance(answer, str):
                    self.assertEqual(self.run_item(task_id=task_id)['outcome'], expected)
                    self.assertEqual(self.hub.dispatches, index + 1)

    def test_reviewer_must_be_a_known_different_family(self):
        task_id, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        for reviewers, authors, source in ((['antigravity'], [], {'task_id': task_id}),
                                           (['mystery'], [], {'task_id': task_id}),
                                           (['codex'], ['gpt'], {'task_id': task_id}),
                                           (['codex'], [], {'commit': commit})):
            with self.subTest(reviewers=reviewers, authors=authors):
                self.init(replace=True, core=True, reviewers=reviewers, authors=authors)
                report = self.run_item(**source)
                self.assertEqual((report['outcome'], self.hub.dispatches), ('needs_controller', 0))
        # What counts is the model that ran, not what the executor is configured to today.
        self.hub.review_model = 'claude-opus'
        self.init(replace=True, core=True, reviewers=['antigravity'])
        for name, model in (('m1', 'claude-opus'), ('m2', None)):
            fresh, _ = self.task(name, {'greet.sh': 'echo hi\n'})
            self.hub.tasks[fresh]['task'].update(model=model)
            report = self.run_item(task_id=fresh, land=False)
            self.assertEqual((report['outcome'], self.hub.dispatches), ('needs_controller', 1))  # the second never leaves
        dispatched = self.hub.dispatches
        # A rework task inherits the families of the tasks it builds on.
        self.hub.tasks[task_id]['task'].update(agent='codex', model=None)
        child, _ = self.task('b', {'greet.sh': 'echo hi\n'})
        self.hub.tasks[child]['task'].update(work_related_task_id=task_id, work_relation='rework')
        self.init(replace=True, core=True, reviewers=['codex'])
        self.assertEqual(self.run_item(task_id=child)['outcome'], 'needs_controller')
        self.assertEqual(self.hub.dispatches, dispatched)

    def test_candidate_and_range_checks(self):
        self.init(allow=['greet.sh', 'src/'], protect=['src/locked.sh'])
        for name, files in (('x', {'check.sh': 'true\n'}), ('y', {'greet.sh': 'echo hi\n', 'src/locked.sh': 'x\n'})):
            task_id, _ = self.task(name, files)
            self.assertEqual(self.run_item(task_id=task_id)['outcome'], 'needs_controller')
        task_id, _ = self.task('a', {'greet.sh': 'echo hi\n'})
        entry = self.hub.tasks[task_id]
        for where, change in (('task', {'state': 'failed'}), ('task', {'workspace_quarantined': True}),
                              ('result', {'merge_blocked': True}), ('task', {'workspace_commondir': '/tmp'})):
            before = dict(entry[where])
            entry[where].update(change)
            self.assertEqual(self.run_item(task_id=task_id)['outcome'], 'needs_controller', change)
            entry[where] = before
        self.write(self.root / 'ws-a', 'left.txt', 'uncommitted')
        self.assertIn('未提交', self.run_item(task_id=task_id)['reason'])
        os.remove(self.root / 'ws-a' / 'left.txt')
        self.assertTrue(self.run_item(task_id=task_id)['landed'])

    def test_stage_conflicts_and_unsafe_stage_refs(self):
        self.init({'id': 'j', 'base': self.base, 'allow': ['greet.sh'], 'checks': ['true']})
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        _, clash = self.task('c', {'greet.sh': 'echo clash\n'})
        git(self.repo, 'config', 'merge.evil.driver', f'touch {self.root}/ran')
        self.assertTrue(self.run_item('j', commit=clash)['landed'])
        self.assertIn('merge 驱动', self.run_item(commit=commit)['reason'])
        git(self.repo, 'config', '--unset', 'merge.evil.driver')
        self.assertIn('冲突', self.run_item(commit=commit)['reason'])
        git(self.repo, 'worktree', 'add', '-q', str(self.root / 'held'), 'stage/b')
        self.assertIn('检出', self.run_item(commit=commit)['reason'])
        git(self.repo, 'worktree', 'remove', str(self.root / 'held'))
        git(self.repo, 'symbolic-ref', 'refs/heads/stage/b', 'refs/heads/main')
        self.assertIn('符号引用', self.run_item(commit=commit)['reason'])

    def joint_manifest(self, command):
        manifest = self.manifest()
        manifest['items'].append(dict(id='j', base=self.base, allow=['other.sh'], checks=['test -f other.sh']))
        manifest['features'] = [dict(id='F1', action='问候后读出第二条消息', items=['i', 'j'], checks=[command])]
        init_batch(manifest, self.hub_dir, replace=True)
        return manifest

    def test_joint_acceptance_tracks_actual_integration_commit_and_rechecks_new_head(self):
        self.joint_manifest('test "$(sh greet.sh) $(sh other.sh)" = "hi there"')
        _, first = self.task('a', {'greet.sh': 'echo hi\n'})
        _, second = self.task('b', {'other.sh': 'echo there\n'})
        initial = self.run_item(commit=first)
        self.assertEqual((initial['landed'], initial['features'][0]['missing']), (True, ['j']))
        partial = verify_batch(self.hub_dir, 'b')
        self.assertEqual((partial['outcome'], partial['features'][0]['state']), ('needs_controller', 'incomplete'))
        final = self.run_item('j', commit=second)
        head = self.stage()
        self.assertNotIn(head, {first, second})
        self.assertEqual(final['features'][0]['inputs'], {'i': first, 'j': head})
        self.assertEqual(final['features'][0]['checked_sha'], head)
        self.assertIn('已通过', render(final))
        report = verify_batch(self.hub_dir, 'b')
        self.assertEqual((report['outcome'], report['commit'], self.stage()), ('done', head, head))
        _, moved = self.task('c', {'extra': 'new'}, base=head)
        git(self.repo, 'update-ref', 'refs/heads/stage/b', moved, head)
        replay = self.run_item('j', commit=second)['features'][0]
        self.assertEqual((replay['state'], replay['target_sha'], replay['checked_sha']), ('stale', moved, head))
        fresh = verify_batch(self.hub_dir, 'b')
        self.assertEqual((fresh['features'][0]['checked_sha'], self.stage()), (moved, moved))
        self.assertIn('已通过', render(fresh))

    def test_joint_failure_blocks_both_orders_and_a_replaced_plan_cannot_reuse_a_pass(self):
        for order in ('ij', 'ji'):
            with self.subTest(order=order):
                git(self.repo, 'update-ref', 'refs/heads/stage/b', self.base)
                manifest = self.joint_manifest('false')
                commits = {'i': self.task('a' + order, {'greet.sh': 'echo hi\n'})[1],
                           'j': self.task('b' + order, {'other.sh': 'true\n'})[1]}
                start, end = order
                self.assertTrue(self.run_item(start, commit=commits[start])['landed'])
                result = self.run_item(end, commit=commits[end])
                self.assertEqual((result['outcome'], result['features'][0]['state'], self.stage()),
                                 ('failed', 'failed', commits[start]))
                observed = self.run_item(start, commit=commits[start])
                history = observed['features'][0]
                self.assertEqual((history['state'], history['checked_sha'], history['checked_passed']),
                                 ('incomplete', result['commit'], False))
                self.assertIn('该次未通过', render(observed))
                manifest['features'][0]['checks'] = ['true']
                init_batch(manifest, self.hub_dir, replace=True)
                candidate = Delivery(self.hub, self.hub_dir, 'b', end, 60)
                dry = candidate.run(commit=commits[end])
                self.assertEqual(dry['features'][0]['state'], 'passed')
                manifest['features'].append(dict(id='F2', action='第二个动作', items=['i', 'j'], checks=['false']))
                init_batch(manifest, self.hub_dir, replace=True)
                with self.assertRaises(deliver.Stop):
                    candidate.land(commits[start], dry['commit'])
                denied = self.run_item(end, commit=commits[end])
                self.assertEqual([row['state'] for row in denied['features']], ['passed', 'failed'])
                self.assertEqual(self.stage(), commits[start])

    def test_joint_checks_require_complete_evidence_at_landing_and_current_lease(self):
        self.joint_manifest('true')
        old = self.claim('a')
        _, first = self.task('a', {'greet.sh': 'echo hi\n'})
        _, second = self.task('b', {'other.sh': 'true\n'})
        self.run_item(commit=first, lease=old)
        dry = Delivery(self.hub, self.hub_dir, 'b', 'j', 60, old)
        result = dry.run(commit=second)
        path = dry.directory / 'feature-F1.json'
        record = json.loads(path.read_text())
        record['records'][result['commit']]['checks'] = []
        path.write_text(json.dumps(record))
        with self.assertRaises(deliver.Stop):
            dry.land(first, result['commit'])
        self.assertEqual(self.stage(), first)
        valid = self.claim('b')
        self.assertEqual(self.run_item('j', commit=second, lease=old)['outcome'], 'needs_controller')
        self.assertTrue(self.run_item('j', commit=second, lease=valid)['landed'])
        self.assertIn('CONTROLLER_STALE', verify_batch(self.hub_dir, 'b', lease=old)['reason'])
        self.assertEqual(verify_batch(self.hub_dir, 'b', lease=valid)['outcome'], 'done')

    def test_task_lease_also_fences_joint_check_when_noncore_manifest_omits_owner(self):
        manifest = self.manifest()
        manifest.pop('work_item_id')
        manifest['features'] = [dict(id='F', action='问候', items=['i'], checks=['true'])]
        init_batch(manifest, self.hub_dir)
        task, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        old, lease = self.claim('a'), self.claim('b')
        self.assertIn('CONTROLLER_STALE', self.run_item(task_id=task, lease=old)['reason'])
        self.assertFalse((self.hub_dir / 'deliveries/b/feature-F.json').exists())
        self.assertTrue(self.run_item(task_id=task, lease=lease)['landed'])
        self.assertEqual(self.stage(), commit)

    def test_batch_verification_waits_for_the_manifest_and_handles_incomplete_files(self):
        self.joint_manifest('true')
        directory = self.hub_dir / 'deliveries/b'
        with deliver._locked(directory / '.manifest.lock'), mock.patch.object(
                Delivery, 'pause', side_effect=deliver.Stop('timeout', 'lock wait')):
            result = verify_batch(self.hub_dir, 'b')
            self.assertEqual((result['outcome'], result['commit']), ('timeout', None))
        with mock.patch.object(deliver, 'run_acceptance', side_effect=AssertionError('invalid plan')):
            for content in ('{', '{}', '{"items":[]}', 'null', '{"items":[{}]}'):
                (directory / 'manifest.json').write_text(content)
                self.assertEqual(verify_batch(self.hub_dir, 'b')['outcome'], 'needs_controller')
            (directory / 'manifest.json').unlink()
            self.assertEqual(verify_batch(self.hub_dir, 'b')['outcome'], 'needs_controller')
        self.assertEqual(self.stage(), self.base)

    def test_verify_rejects_changed_stage_during_check_and_missing_scenarios(self):
        self.init()
        self.assertEqual(verify_batch(self.hub_dir, 'b')['outcome'], 'needs_controller')
        self.joint_manifest('true')
        _, first = self.task('a', {'greet.sh': 'echo hi\n'})
        _, second = self.task('b', {'other.sh': 'true\n'})
        self.run_item(commit=first)
        self.run_item('j', commit=second)
        head = self.stage()
        _, moved = self.task('c', {'extra': 'new'}, base=head)
        original = deliver.run_acceptance

        def race(*args):
            result = original(*args)
            git(self.repo, 'update-ref', 'refs/heads/stage/b', moved, head)
            return result

        with mock.patch.object(deliver, 'run_acceptance', race):
            changed = verify_batch(self.hub_dir, 'b')
        self.assertEqual((changed['outcome'], self.stage()), ('needs_controller', moved))
        self.assertEqual(git(self.repo, 'rev-parse', 'main'), self.base)

    def test_landing_runs_no_repository_hooks(self):
        self.init()
        hook = self.repo / '.git' / 'hooks' / 'reference-transaction'
        hook.write_text(f'#!/bin/sh\ntouch {self.root}/hooked\n')
        hook.chmod(0o755)
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        (self.root / 'hooked').unlink(missing_ok=True)
        self.assertTrue(self.run_item(commit=commit)['landed'])
        self.assertFalse((self.root / 'hooked').exists())

    def test_commands_cannot_reach_out_of_the_sandbox(self):
        secret = self.root / 'secret'
        secret.write_text('TOPSECRET')
        listener = subprocess.Popen(['/bin/sleep', '60'])
        self.addCleanup(listener.wait)
        self.addCleanup(listener.kill)
        probes = {
            'outside read': f'cat {secret}',
            'home': 'ls "$REAL_HOME"',
            'ssh': 'ls "$REAL_HOME/.ssh"',
            'state': f'ls {self.hub_dir}',
            'outside write': f'echo x > {self.root}/escaped',
            'repo refs': f'echo x > {self.repo}/.git/refs/heads/evil',
            'git config': 'git config core.fsmonitor /bin/ls',
            'network': '/usr/bin/nc -z -G 2 1.1.1.1 443',
            'loopback': '/usr/bin/nc -z -G 2 127.0.0.1 22 || python3 -c "import socket; socket.socket().bind((\'127.0.0.1\', 0))"',
            'kill': f'kill {listener.pid}',
            'shared home': 'ls /Users/Shared',
            'moved credentials': f'cat {self.root}/codex-home/auth.json',
            'environment': 'env | grep LEAKED_TOKEN',
            'launch': '/usr/bin/open -a Calculator',
        }
        self.write(self.root, 'codex-home/auth.json', 'TOPSECRET')
        with mock.patch.dict(os.environ, {'LEAKED_TOKEN': 'x', 'CODEX_HOME': f'{self.root}/codex-home'}):
            for name, command in probes.items():
                with self.subTest(probe=name):
                    self.init(replace=True, checks=[command], env={'REAL_HOME': str(Path.home())})
                    _, commit = self.task('p' + name.replace(' ', ''), {'greet.sh': f'echo {name}\n'})
                    report = self.run_item(commit=commit)
                    self.assertEqual(report['outcome'], 'failed')
                    self.assertNotIn(report['checks'][0]['exit_code'], (0, 127), report['checks'])
                    self.assertNotIn('TOPSECRET', json.dumps(report))
        self.assertFalse((self.root / 'escaped').exists())
        self.assertIsNone(listener.poll())
        self.assertEqual(self.stage(), self.base)

    def test_loopback_opens_local_ports_only(self):
        agent = socket.socket(socket.AF_UNIX)
        self.addCleanup(agent.close)
        with tempfile.TemporaryDirectory(dir='/tmp') as short:  # AF_UNIX paths are limited to 104 bytes
            agent.bind(short + '/s')
            agent.listen()
            server = socket.create_server(('127.0.0.1', 0))
            self.addCleanup(server.close)
            self.init(network='loopback', checks=[f'/usr/bin/nc -z -G 2 127.0.0.1 {server.getsockname()[1]}',
                                                  f'! /usr/bin/nc -zU {short}/s', '! /usr/bin/nc -z -G 2 1.1.1.1 443',
                                                  '! /usr/bin/nc -zu -w 2 8.8.8.8 53'])
            _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
            report = self.run_item(commit=commit)
        self.assertEqual((report['outcome'], len(report['checks'])), ('done', 4), report)

    def test_checkout_must_stay_clean_and_links_provide_dependencies(self):
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        # Tools such as node abort when they may not stat their own output.
        self.init(checks=['/usr/bin/stat <&1', 'echo junk > junk.txt'])
        self.assertEqual(self.run_item(commit=commit)['checks'][0]['exit_code'], 0)
        self.assertIn('改动了检出', self.run_item(commit=commit)['reason'])
        deps = self.root / 'deps'
        self.write(deps, 'lib.sh', 'echo lib\n')
        self.init(replace=True, links={'vendor': str(deps)},
                  checks=['test "$(sh vendor/lib.sh)" = lib', 'echo x > vendor/lib.sh && exit 0; exit 0'])
        self.assertTrue(self.run_item(commit=commit, land=False)['outcome'] == 'done')
        self.assertEqual((deps / 'lib.sh').read_text(), 'echo lib\n')
        (self.repo / 'out').symlink_to(self.root)
        linked = self.commit(self.repo, 'symlinked parent')
        git(self.repo, 'branch', '-f', 'stage/b', linked)
        _, commit = self.task('l', {'greet.sh': 'echo hi\n'}, base=linked)
        self.init(replace=True, base=linked, links={'out/vendor': str(deps)})
        self.assertIn('links', self.run_item(commit=commit)['reason'])
        self.assertFalse((self.root / 'vendor').exists())

    def test_timeouts_kill_the_command_and_background_children(self):
        self.init(checks=['(sleep 30; true) & echo $! > "$TMPDIR/x"; sleep 30'], check_timeout=1)
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        started = time.monotonic()
        self.assertIn('超时', self.run_item(commit=commit)['reason'])
        self.assertLess(time.monotonic() - started, 15)
        self.init(replace=True, checks=['sleep 30'])
        self.assertEqual(self.run_item(commit=commit, timeout=2)['outcome'], 'timeout')

    def test_concurrent_runs_of_one_item_land_once(self):
        self.init(core=True, reviewers=['codex'])
        task_id, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        reports = []
        with mock.patch.object(Delivery, 'pause', lambda *_: time.sleep(0.02)):
            threads = [threading.Thread(target=lambda: reports.append(self.run_item(task_id=task_id))) for _ in range(3)]
            [t.start() for t in threads]
            [t.join(60) for t in threads]
        self.assertEqual([r['landed'] for r in reports], [True] * 3)
        self.assertEqual((self.hub.dispatches, self.stage()), (1, commit))

    def test_stale_controller_cannot_dispatch(self):
        self.init(core=True, reviewers=['codex'])
        task_id, _ = self.task('a', {'greet.sh': 'echo hi\n'})
        self.hub.stale = True
        with self.assertRaises(HubError):
            self.run_item(task_id=task_id)
        self.assertEqual(self.stage(), self.base)

    def test_takeover_during_review_fences_land_but_new_owner_can_reuse_proof(self):
        self.init(core=True, reviewers=['codex'])
        task, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        old, new = self.claim('a'), {}
        rpc = self.hub.call

        def handoff(tool, args, **kwargs):
            if tool == 'get_result' and args['task_id'] == 'review1':
                new.update(self.claim('b'))
            return rpc(tool, args, **kwargs)

        with mock.patch.object(self.hub, 'call', handoff):
            first = self.run_item(task_id=task, lease=old)
        self.assertEqual((first['outcome'], first['landed'], self.stage()), ('needs_controller', False, self.base))
        self.assertIn('CONTROLLER_STALE', first['reason'])
        self.assertEqual(first['review']['verdict'], 'PASS')
        again = self.run_item(task_id=task, lease=new)
        self.assertEqual((again['landed'], self.hub.dispatches, self.stage()), (True, 1, commit))

    def test_cached_noncore_candidate_still_requires_current_strict_lease(self):
        self.init()
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        old = self.claim('a')
        self.assertEqual(self.run_item(commit=commit, land=False, lease=old)['outcome'], 'done')
        new = self.claim('b')
        for bad in (old, None, dict(new, controller_epoch=True), dict(new, controller_epoch=2.0)):
            with self.subTest(lease=bad):
                result = self.run_item(commit=commit, lease=bad)
                self.assertEqual((result['outcome'], self.stage()), ('needs_controller', self.base))
        self.assertTrue(self.run_item(commit=commit, lease=new)['landed'])

    def test_landing_precedes_a_claim_started_inside_ref_update(self):
        self.init()
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        old = self.claim('a')
        real, started, claims = deliver.run_safe_git, threading.Event(), []

        def claim():
            started.set()
            return self.claim('b'), self.stage()

        def update(repo, *args, **kwargs):
            if args[:3] == ('update-ref', '--no-deref', 'refs/heads/stage/b'):
                claims.append(pool.submit(claim))
                self.assertTrue(started.wait(5))
                with self.assertRaises(FutureTimeout):
                    claims[0].result(timeout=.25)
            return real(repo, *args, **kwargs)

        with ThreadPoolExecutor(1) as pool, mock.patch.object(deliver, 'run_safe_git', update):
            self.assertTrue(self.run_item(commit=commit, lease=old)['landed'])
        lease, seen = claims[0].result()
        self.assertEqual((lease['controller_epoch'], seen), (2, commit))
        self.assertEqual(self.run_item(commit=commit, lease=lease)['reason'], '已合入')

    def test_missing_store_is_closed_but_pure_local_commit_still_works(self):
        self.init()
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        (self.hub_dir / 'tasks.db').rename(self.hub_dir / 'old.db')
        self.assertEqual(self.run_item(commit=commit)['outcome'], 'needs_controller')
        self.assertFalse((self.hub_dir / 'tasks.db').exists())
        self.assertEqual(self.stage(), self.base)
        init_batch(dict(self.manifest(), work_item_id=None), self.hub_dir, True)
        self.assertTrue(self.run_item(commit=commit)['landed'])

    def test_manifest_cannot_rebind_cached_evidence_to_another_work_item(self):
        self.init()
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        delivery = Delivery(self.hub, self.hub_dir, 'b', 'i', 60)
        delivery.run(commit=commit)
        other = self.items.create('other')['work_item_id']
        init_batch(dict(self.manifest(), work_item_id=other), self.hub_dir, True)
        with self.assertRaises(deliver.Stop):
            delivery.land(self.base, commit)
        self.assertEqual(self.stage(), self.base)

    def test_incomplete_or_conflicting_formal_lines_never_authorize_landing(self):
        self.init(core=True, reviewers=['codex'])
        for i, marker in enumerate(('VERDICT: FAIL', 'verdict: FAIL', 'VERDICT：FAIL', 'VERDICT: PASS bad',
                                    'VERDICT FAIL', '## VERDICT: FAIL', '\u3000VERDICT: FAIL',
                                    'VERDICT: FAIL\n' + 'x' * 7000)):
            with self.subTest(marker=marker[:40]):
                self.hub.answers = [marker + '\nVERDICT: PASS {commit}']
                task, _ = self.task('a' + str(i), {'greet.sh': f'echo hi # {i}\n'})
                report = self.run_item(task_id=task)
                self.assertEqual((report['outcome'], report['review']['verdict'], self.stage()),
                                 ('needs_controller', 'INCONCLUSIVE', self.base))
                self.assertFalse(self.run_item(task_id=task)['landed'])
        self.hub.answers = ['上轮 FAIL 已修复。\n**VERDICT: PASS {commit}**']
        task, commit = self.task('ok', {'greet.sh': 'echo hi\n'})
        self.assertEqual((self.run_item(task_id=task)['landed'], self.stage()), (True, commit))

    def test_uncertified_cached_pass_cannot_land(self):
        self.init(core=True, reviewers=['codex'])
        task, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        delivery = Delivery(self.hub, self.hub_dir, 'b', 'i', 60)
        delivery.run(task_id=task)
        delivery.state['records'][commit]['review'] = dict(verdict='PASS', task_id='old', verified_sha=commit,
                                                          answer=f'VERDICT: FAIL\nVERDICT: PASS {commit}')
        delivery.save()
        self.assertEqual(self.run_item(task_id=task)['outcome'], 'needs_controller')
        self.assertEqual(self.stage(), self.base)

    def test_upgrade_never_reuses_old_authority_or_duplicates_uncertain_reviews(self):
        self.init(core=True, reviewers=['codex'])
        task, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        delivery = Delivery(self.hub, self.hub_dir, 'b', 'i', 60)
        self.assertEqual(delivery.run(task_id=task)['outcome'], 'done')
        record = delivery.state['records'][commit]
        record['digest'] = deliver.digest([1, delivery.repo, delivery.stage, delivery.item])
        request = record['review']['request']
        old_key = f'deliver:b:i:{commit[:12]}:{record["digest"][:8]}:codex:1'
        self.hub.submitted.pop(request['request_id'])
        request['request_id'] = old_key
        self.hub.submitted[old_key] = (request, record['review']['task_id'])
        for key in ('task_id', 'commit'):
            record.pop(key)
        for key in ('verdict', 'verified_sha'):
            record['review'].pop(key)
        delivery.save()
        self.assertIn('未重复派审', self.run_item(task_id=task)['reason'])
        record['review'].update(verdict='PASS', answer=f'VERDICT: FAIL\nVERDICT: PASS {commit}')
        delivery.save()
        git(self.repo, 'update-ref', 'refs/heads/stage/b', commit, self.base)
        self.assertIn('未重复合入', self.run_item(task_id=task)['reason'])
        self.assertEqual(self.hub.dispatches, 1)
        git(self.repo, 'update-ref', 'refs/heads/stage/b', self.base, commit)
        self.hub.answers = ['VERDICT: FAIL {commit}']
        self.assertEqual(self.run_item(task_id=task)['outcome'], 'failed')
        self.assertEqual((self.hub.dispatches, self.stage()), (2, self.base))

    def test_long_valid_answer_and_changed_stage_checkout_are_rechecked_at_land(self):
        self.init(core=True, reviewers=['codex'])
        self.hub.answers = ['VERDICT: PASS {commit}\n' + 'x' * 7000]
        task, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        delivery = Delivery(self.hub, self.hub_dir, 'b', 'i', 60)
        self.assertEqual(delivery.run(task_id=task)['outcome'], 'done')
        git(self.repo, 'worktree', 'add', '-q', str(self.root / 'later'), 'stage/b')
        with self.assertRaises(deliver.Stop):
            delivery.land(self.base, commit)
        self.assertEqual(self.stage(), self.base)
        git(self.repo, 'worktree', 'remove', str(self.root / 'later'))
        self.assertTrue(self.run_item(task_id=task)['landed'])
        self.assertEqual(self.hub.dispatches, 1)

    def test_rechecks_only_explicit_ancestors_and_replays_resolution_receipts(self):
        self.init(core=True, reviewers=['codex'])
        self.hub.answers = ['P1 first\nVERDICT: FAIL {commit}', 'P1 sibling\nVERDICT: FAIL {commit}',
                            'P1 second\nVERDICT: FAIL {commit}', 'VERDICT: PASS {commit}']
        first, sibling, second, fixed = [
            self.task(name, {'greet.sh': f'echo hi # {name}\n'})[0] for name in ('a', 'b', 'c', 'd')]
        for task, parent in ((second, first), (fixed, second)):
            self.hub.tasks[task]['task'].update(work_relation='rework', work_related_task_id=parent)
        for task in (first, sibling, second):
            self.assertEqual(self.run_item(task_id=task)['outcome'], 'failed')
        self.assertFalse(self.hub.receipts)
        rpc = self.hub.call

        def lose_response(tool, args, **kwargs):
            result = rpc(tool, args, **kwargs)
            if tool == 'record_activity':
                raise OSError('lost response')
            return result

        with mock.patch.object(self.hub, 'call', lose_response):
            self.assertEqual(self.run_item(task_id=fixed)['outcome'], 'needs_controller')
        self.assertEqual((self.stage(), len(self.hub.receipts)), (self.base, 1))
        final = self.run_item(task_id=fixed)
        self.assertEqual((final['landed'], self.hub.dispatches, len(self.hub.receipts)), (True, 4, 2))
        request = list(self.hub.submitted.values())[-1][0]
        self.assertEqual((request['related_task_id'], request['reviewed_task_id']), ('review3', fixed))
        self.assertIn('P1 first', request['prompt'])
        self.assertIn('P1 second', request['prompt'])
        self.assertNotIn('P1 sibling', request['prompt'])
        self.assertEqual({a['task_id'] for a in self.hub.receipts.values()}, {'review1', 'review3'})
        for a in self.hub.receipts.values():
            self.assertEqual(a['activity']['operation_id'], 'attention.resolved')
            self.assertIn(final['commit'], a['activity']['text'])

    def test_invalid_recheck_does_not_resolve_failures(self):
        self.init(core=True, reviewers=['codex'])
        self.hub.answers = ['VERDICT: FAIL {commit}', 'VERDICT: PASS {commit}']
        old, _ = self.task('a', {'greet.sh': 'echo hi\n'})
        self.assertEqual(self.run_item(task_id=old)['outcome'], 'failed')
        fix, _ = self.task('b', {'greet.sh': 'echo hi # change\n'})
        self.hub.tasks[fix]['task'].update(work_relation='continuation', parent_id=old)
        self.hub.review_model = 'gemini'
        self.assertEqual(self.run_item(task_id=fix)['outcome'], 'needs_controller')
        self.assertFalse(self.hub.receipts)
        self.assertEqual(self.stage(), self.base)


class ManifestTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        git(self.dir, 'init', '-q')

    def manifest(self, top=None, **item):
        entry = {'id': 'i', 'base': 'a' * 40, 'allow': ['src/'], 'checks': ['true'], **item}
        return {'batch': 'b', 'repo': str(self.dir), 'stage': 'stage/b', 'items': [entry], **(top or {})}

    def test_features_require_stable_ids_actions_known_members_and_sandboxed_commands(self):
        valid = dict(id='F', action='打开指定页', items=['i'], checks=['true'])
        self.assertNotIn('features', parse_manifest(self.manifest()))
        self.assertEqual(parse_manifest(self.manifest({'features': [valid]}))['features'][0]['network'], 'none')
        for bad in ([], [valid, dict(valid, id='f')], [dict(valid, id='../bad')], [dict(valid, items=[])],
                    [dict(valid, items=['i', 'i'])], [dict(valid, items=['missing'])], [dict(valid, action=' ')],
                    [dict(valid, checks=[])], [dict(valid, network='all')], [dict(valid, core=True)]):
            with self.subTest(bad=bad), self.assertRaises(HubError):
                parse_manifest(self.manifest({'features': bad}))

    def test_invalid_manifests_are_rejected(self):
        parse_manifest(self.manifest())
        home = Path.home()
        for bad in ({'top': {'stage': 'main'}}, {'top': {'stage': 'stage/../main'}}, {'top': {'batch': '../x'}},
                    {'top': {'repo': 'relative'}}, {'top': {'extra': 1}}, {'checks': []}, {'base': 'main'},
                    {'allow': []}, {'allow': ['/etc/']}, {'allow': ['a/../b']}, {'typo': 1}, {'core': True},
                    {'core': True, 'reviewers': ['codex']}, {'network': 'all'}, {'check_timeout': 0},
                    {'top': {'work_item_id': '  '}}, {'top': {'work_item_id': False}},
                    {'read': [str(home)]}, {'read': ['/']}, {'read': ['relative']}, {'authors': ['me']},
                    {'links': {'../x': str(self.dir)}},
                    {'top': {'items': [dict(self.manifest()['items'][0], id=i) for i in ('x', 'X')]}}):
            with self.subTest(bad=bad), self.assertRaises(HubError):
                parse_manifest(self.manifest(bad.pop('top', None), **bad))

    def test_sensitive_paths_cover_children_parents_and_symlinks(self):
        home = Path.home()
        link = self.dir / 'innocent'
        link.symlink_to(home / '.ssh')
        for path in (home / '.ssh', home / '.codex' / 'sessions', home / 'Library', home, Path('/'), link):
            self.assertTrue(sensitive_read_conflict(path), path)
        self.assertIsNone(sensitive_read_conflict(home / '.cargo'))
        self.assertIsNone(sensitive_read_conflict(self.dir))

    def test_moved_credentials_and_unknown_models_are_not_trusted(self):
        with mock.patch.dict(os.environ, {'KUBECONFIG': '/opt/creds/a:/opt/creds/b'}):
            self.assertTrue(sensitive_read_conflict('/opt/creds/b'))
        self.assertEqual(deliver.model_family('renamed-model', AGENTS['codex']), None)
        self.assertEqual(deliver.model_family(None, AGENTS['codex']), 'gpt')
        with mock.patch.dict(os.environ, {'CODEX_HOME': str(self.dir / 'codex')}):
            self.assertTrue(sensitive_read_conflict(self.dir / 'codex' / 'auth.json'))
            self.assertTrue(sensitive_read_conflict(self.dir))

    def test_frozen_manifest_only_changes_on_request(self):
        root = self.dir / 'hub'
        init_batch(self.manifest(), root)
        init_batch(self.manifest(), root)
        with self.assertRaises(HubError) as ctx:
            init_batch(self.manifest(checks=['false']), root)
        self.assertEqual(ctx.exception.code, 'REQUEST_CONFLICT')
        init_batch(self.manifest(checks=['false']), root, replace=True)
        self.assertEqual(Delivery(None, root, 'b', 'i', 1).item['checks'], ['false'])


if __name__ == '__main__':
    unittest.main()
