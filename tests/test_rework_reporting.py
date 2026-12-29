"""One repair attempt can have several independent reviews, but only one task ID."""
from unittest.mock import patch

from agent_hub.batch_report import render_report
from agent_hub.dashboard import Dashboard
from agent_hub.dashboard_chains import DashboardChains
from agent_hub.efficiency import report
from hub_fixtures import PausedServiceTestCase, ensure_work_item


class ReworkReportingTests(PausedServiceTestCase):
    def setUp(self):
        super().setUp()
        self.wid = ensure_work_item(self.service)
        self.serial = 0

    def add(self, role, target=None, *, verdict=None, fix=None, wid=None, mode=None, state='succeeded'):
        self.serial += 1
        wid = wid or self.wid
        key = f'report-{self.serial}'
        spec = dict(work_item_id=wid, work_relation=role, work_related_task_id=target,
                    agent='fake', prompt='private', mode=mode or ('read_only' if role == 'review' else 'edit_worktree'))
        if role in ('continuation', 'switch'):
            spec['parent_id'] = target
        if fix:
            spec['reviewed_task_id'] = fix
        store = self.service.store
        task = store.create(key, spec)['id']
        self.service.work_items.attach(wid, task, role, target, 'link-' + key)
        store.finish(task, state, dict(review_decision=verdict, answer='FAIL'))
        return task

    def reports(self):
        store = self.service.store
        token = store.change_token()
        batch = self.service.call('get_batch_report', dict(work_item_id=self.wid))
        with store.connection() as db:
            db.execute('PRAGMA query_only=ON')
            efficiency = report(db, dict(work_items=[self.wid, self.wid]))
        chain = DashboardChains(Dashboard(self.service)).detail(self.wid)
        self.assertEqual(store.change_token(), token)
        return batch, efficiency, chain

    def test_two_lanes_three_repairs_each_across_reports(self):
        for _ in range(2):
            dev = self.add('development')
            rejected = self.add('review', dev, verdict='FAIL')
            for n in range(3):
                dev = self.add('continuation', dev)
                rejected = self.add('review', rejected, fix=dev, verdict='PASS' if n == 2 else 'FAIL')
        batch, efficiency, chain = self.reports()
        self.assertEqual(batch['timing']['rework_count'], 6)
        self.assertEqual(batch['timing']['review_count'], 8)
        self.assertEqual(efficiency['reworks'], 6)
        self.assertEqual(efficiency['explicit_reworks'], 0)
        self.assertEqual(chain['chain']['rework_count'], 6)
        self.assertEqual(chain['chain']['explicit_rework_count'], 0)
        self.assertEqual(sum(n['reviewed_fix'] for n in chain['nodes']), 6)
        self.assertEqual(sum(n['relation'] == 'continuation' for n in chain['nodes']), 6)
        self.assertIn('返工 6', render_report(batch))
        self.assertNotIn('private', str((batch, efficiency)))

    def test_multiple_reviews_count_one_switch_and_one_explicit_fix(self):
        dev = self.add('development')
        rejected = self.add('review', dev, verdict='FAIL')
        fix = self.add('switch', dev)
        for verdict in ('FAIL', 'PASS'):
            self.add('review', rejected, fix=fix, verdict=verdict)
        other = self.add('rework', dev)
        self.add('review', rejected, fix=other, verdict='PASS')
        batch, efficiency, chain = self.reports()
        self.assertEqual(batch['timing']['rework_count'], 2)
        self.assertEqual(batch['timing']['explicit_rework_count'], 1)
        self.assertEqual((efficiency['reworks'], efficiency['explicit_reworks']), (2, 1))
        self.assertEqual(chain['chain']['rework_count'], 2)
        self.assertEqual(sum(r['attempts'] for r in efficiency['groups']), 7)

    def test_no_guessing_from_a_continuation_or_unrelated_review(self):
        dev = self.add('development')
        rejected = self.add('review', dev, verdict='FAIL')
        self.add('continuation', dev)
        for old in (self.add('review', dev, verdict='PASS'), self.add('review', dev),
                    self.add('review', dev, verdict='FAIL', state='failed')):
            self.add('review', old, fix=self.add('continuation', dev), verdict='PASS')
        self.add('review', rejected, fix=self.add('continuation', dev, mode='read_only'))
        self.add('review', rejected, fix=self.add('continuation', self.add('development')))
        other = ensure_work_item(self.service, 'other')
        foreign = self.add('continuation', self.add('development', wid=other), wid=other)
        self.add('review', rejected, fix=foreign, verdict='PASS')
        batch, efficiency, chain = self.reports()
        self.assertEqual((batch['timing']['rework_count'], efficiency['reworks'], chain['chain']['rework_count']),
                         (0, 0, 0))

    def test_mcp_preserves_legacy_request_and_passes_both_review_links(self):
        from agent_hub import mcp_server
        dev = self.add('development')
        fail = self.add('review', dev, verdict='FAIL')
        fix = self.add('continuation', dev)
        args = dict(agent='fake', cwd=str(self.root), mode='read_only', work_item_id=self.wid,
                    relation='review', related_task_id=fail, prompt='review', controller='test')
        with patch.object(mcp_server, 'client', self.service), patch.object(mcp_server, 'auto_board'):
            old = mcp_server.submit_task('legacy', **args)
            self.assertNotIn('reviewed_task_id', self.service.store.get(old['id']))
            self.assertEqual(old['id'], mcp_server.submit_task('legacy', **args, reviewed_task_id=None)['id'])
            new = mcp_server.submit_task('new', **args, reviewed_task_id=fix)
            self.assertEqual(new['id'], mcp_server.submit_task('new', **args, reviewed_task_id=fix)['id'])
            saved = self.service.store.get(new['id'])
            self.assertEqual((saved['work_related_task_id'], saved['reviewed_task_id']), (fail, fix))
            bad = mcp_server.submit_task('bad', **args, reviewed_task_id=dev)
            self.assertEqual(bad['error']['code'], 'INVALID_ARGUMENT')
        self.assertEqual(self.service.call('get_batch_report', dict(work_item_id=self.wid))['timing']['rework_count'], 1)

    def test_only_the_revision_named_after_rejection_counts_across_retries(self):
        dev = self.add('development')
        with patch('agent_hub.store.time.time', return_value=1):
            earlier = self.add('continuation', dev)
        rejected = self.add('review', dev, verdict='FAIL')
        self.add('review', rejected, fix=earlier)
        retry = self.add('continuation', dev, state='failed')
        self.add('review', rejected, fix=retry)
        final = self.add('switch', retry)
        self.add('review', rejected, fix=final, verdict='FAIL')
        batch, efficiency, chain = self.reports()
        self.assertEqual((batch['timing']['rework_count'], efficiency['reworks']), (1, 1))
        self.assertEqual([n['id'] for n in chain['nodes'] if n['reviewed_fix']], [final])

    def test_render_keeps_old_explicit_counts_and_separates_review_times(self):
        self.add('development')
        batch, _, _ = self.reports()
        batch['timing'].update(review_queue_seconds=1.25, review_worker_seconds=8.75)
        rendered = render_report(batch)
        self.assertIn('审核 1.25 秒', rendered)
        self.assertIn('审核累计占槽 8.75 秒', rendered)
        del batch['timing']['explicit_rework_count']
        self.assertIn('显式返工 0', render_report(batch))
