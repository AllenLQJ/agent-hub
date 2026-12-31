import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from test_automation_cli import Installation

from agent_hub.automation import Center, read_jobs, read
from agent_hub.automation_runtime import Runtime, SAMPLE, validate

JOB = dict(id='weekly-training', recipe='training', enabled=True, provider='codex',
           weekday=7, at='21:00', zone='Asia/Shanghai', max_attempts=3, billing='subscription-only')
SUNDAY = datetime(2027, 1, 3, 13, tzinfo=timezone.utc)
ANSWER = {'观察': '本周有两天完成训练', '比较与局限': '仅两周数据不足以判断趋势', '下周建议': '在同等条件下继续记录'}


class CenterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'manifest.md'
        self.write(JOB)
        self.rt = MagicMock()
        self.rt.programs.return_value = ['safe']
        self.rt.fetch.side_effect = lambda: dict(SAMPLE, snapshot='a'*64)
        self.rt.analyze.return_value = ANSWER
        self.rt.publish.return_value = 'done'
        self.center = Center(self.root, self.path, self.rt)
        self.approve()

    def write(self, *jobs):
        self.path.write_text('Title\n```json\n' + json.dumps(jobs) + '\n```\n', encoding='utf-8')

    def approve(self):
        self.center.approve(self.center.fingerprint(read_jobs(self.path)), SUNDAY - timedelta(days=2))

    def tick(self, now=SUNDAY):
        return self.center.rows(now, tick=True)[0]['status']

    def test_activation_catch_up_once(self):
        self.assertEqual(self.tick(SUNDAY - timedelta(seconds=1)), 'idle')
        self.assertEqual(self.tick(SUNDAY + timedelta(days=2)), 'done')
        self.assertEqual(self.tick(), 'done')
        self.rt.publish.assert_called_once_with('a'*64, ANSWER)
        self.rt.analyze.assert_called_once_with('codex', SAMPLE)
        self.assertNotIn(ANSWER['观察'], (self.root / 'events.jsonl').read_text())
        self.assertEqual(self.tick(SUNDAY + timedelta(days=7)), 'done')
        self.assertEqual(self.rt.publish.call_count, 2)

    def test_reject_unapproved(self):
        for job in [dict(JOB, command='anything'), dict(JOB, provider='gemini'),
                    dict(JOB, provider='claude'), dict(JOB, enabled=1), dict(JOB, max_attempts=5),
                    dict(JOB, at='24:00'), dict(JOB, billing='api'), dict(JOB, id='../x')]:
            self.write(job)
            with self.assertRaises((ValueError, PermissionError)):
                self.tick()
        self.write(JOB, JOB)
        with self.assertRaises(ValueError):
            self.tick()
        self.write(dict(JOB, at='22:00'))
        with self.assertRaises(PermissionError):
            self.tick()
        self.rt.fetch.assert_not_called()

    def test_changed_before_publish(self):
        def changed(*_):
            self.rt.programs.return_value = ['replaced']
            return ANSWER
        self.rt.analyze.side_effect = changed
        with self.assertRaises(PermissionError):
            self.tick()
        self.assertEqual(read(self.root / 'weekly-training.state')['attempts'], 0)
        self.rt.publish.assert_not_called()

    def test_empty(self):
        self.rt.fetch.side_effect = lambda: None
        self.assertEqual(self.tick(), 'empty')
        self.rt.analyze.assert_not_called()
        self.rt.publish.assert_not_called()

    def test_restart_recovery(self):
        self.rt.publish.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.tick()
        self.assertEqual(self.tick(), 'running')
        self.rt.fetch.side_effect = lambda: None
        self.assertEqual(self.tick(SUNDAY + timedelta(hours=1)), 'unknown')
        self.assertEqual(self.rt.publish.call_count, 1)

    def test_retry_limits(self):
        self.rt.analyze.side_effect = TimeoutError('private text')
        for minutes, expected in [(0, 'retry'), (2, 'retry'), (16, 'retry'), (47, 'failed'), (80, 'failed')]:
            self.assertEqual(self.tick(SUNDAY + timedelta(minutes=minutes)), expected)
        self.assertEqual(self.rt.analyze.call_count, 3)
        self.assertNotIn('private text', (self.root / 'events.jsonl').read_text())
        self.assertEqual(read(self.root / 'weekly-training.state')['attempts'], 3)

    def test_disabled_and_demo(self):
        self.write(dict(JOB, enabled=False), dict(JOB, id='other', recipe='demo', provider='gemini'))
        self.approve()
        self.tick()
        self.rt.analyze.assert_called_once_with('gemini', SAMPLE)
        self.rt.fetch.assert_not_called()
        self.rt.publish.assert_not_called()

    def test_output_guard(self):
        for bad in ['xx', 'https://example.org', 'a\nb'*5, 'kb: inline injection', '<HTML> link']:
            with self.assertRaises(ValueError):
                validate(dict(ANSWER, 观察=bad))

    def test_auth_guard(self):
        r = Runtime(self.root)
        r.quota = Mock()
        r._run = Mock(return_value='Logged in using API key')
        with self.assertRaises(PermissionError):
            r.analyze('codex', SAMPLE)
        self.assertEqual(r._run.call_count, 1)
        with self.assertRaises(PermissionError):
            r.analyze('gemini', {'private': 1})

    def test_cli_protocol(self):
        r = Runtime(self.root)
        r.quota = Mock()
        warning = dict(type='item.completed', item=dict(type='error', severity='warning'))
        ok = dict(type='item.completed', item=dict(type='agent_message', text=json.dumps(ANSWER)))
        complete = dict(type='turn.completed')
        for prefix, expect in [(warning, True), (dict(item=dict(type='command_execution')), False),
                               (dict(type='turn.failed'), False)]:
            events = '\n'.join(json.dumps(x) for x in (prefix, ok, complete))
            r._run = Mock(side_effect=['Logged in using ChatGPT', events])
            if expect:
                self.assertEqual(r.analyze('codex', SAMPLE), ANSWER)
            else:
                with self.assertRaises((ValueError, RuntimeError)):
                    r.analyze('codex', SAMPLE)

    def test_quota_denied(self):
        r = Runtime(self.root)
        r.quota = Mock(side_effect=PermissionError)
        r._run = Mock()
        with self.assertRaises(PermissionError):
            r.analyze('codex', SAMPLE)
        r._run.assert_not_called()

    def test_receipt(self):
        r = Runtime(self.root)
        r._run = Mock(return_value='not verified')
        with self.assertRaises(RuntimeError):
            r.publish('a'*64, ANSWER)
        r._run.return_value = '已核实推送，新增 2 场，修正 0 场'
        self.assertEqual(r.publish('a'*64, ANSWER), 'done')

    def test_failure_backoff_after_slow_attempt(self):
        self.rt.analyze.side_effect = [TimeoutError(), ANSWER]
        with patch('agent_hub.automation.time.monotonic', side_effect=[100, 1100]):
            self.assertEqual(self.tick(), 'retry')
        self.assertEqual(self.tick(SUNDAY + timedelta(seconds=1899)), 'retry')
        self.rt.publish.assert_not_called()
        self.assertEqual(self.tick(SUNDAY + timedelta(seconds=1901)), 'done')
        self.rt.publish.assert_called_once()
        self.assertEqual(self.rt.analyze.call_count, 2)

    def test_upgrade_during_retry(self):
        self.rt.analyze.side_effect = [TimeoutError(), ANSWER]
        self.assertEqual(self.tick(), 'retry')
        self.rt.programs.return_value = ['upgraded']
        later = SUNDAY + timedelta(hours=1)
        with self.assertRaises(PermissionError):
            self.tick(later)
        self.assertEqual(read(self.root / 'weekly-training.state')['attempts'], 1)
        self.center.approve(self.center.fingerprint(read_jobs(self.path)), later)
        self.assertEqual(self.tick(later), 'done')
        self.rt.publish.assert_called_once()
        self.assertEqual(self.rt.analyze.call_count, 2)

    def test_publish_lost_receipt(self):
        self.rt.publish.side_effect = RuntimeError('private text')
        self.assertEqual(self.tick(), 'unknown')
        self.assertEqual(self.tick(SUNDAY + timedelta(days=1)), 'unknown')
        self.rt.publish.assert_called_once()
        self.rt.fetch.assert_called_once()

    def test_review_timeout(self):
        self.rt.fetch.side_effect = TimeoutError()
        self.assertEqual(self.tick(), 'unknown')
        self.assertEqual(self.tick(SUNDAY + timedelta(hours=1)), 'unknown')
        self.rt.fetch.assert_called_once()
        self.rt.analyze.assert_not_called()

    def test_model_protocol_error_terminal(self):
        self.rt.analyze.side_effect = RuntimeError()
        self.assertEqual(self.tick(), 'failed')
        self.assertEqual(self.tick(SUNDAY + timedelta(hours=1)), 'failed')
        self.rt.analyze.assert_called_once()
        self.rt.publish.assert_not_called()

    def test_final_attempt_publication_loss(self):
        self.rt.analyze.side_effect = [TimeoutError(), TimeoutError(), ANSWER]
        self.rt.publish.side_effect = TimeoutError()
        for minutes, expected in [(0, 'retry'), (16, 'retry'), (47, 'unknown'), (107, 'unknown')]:
            self.assertEqual(self.tick(SUNDAY + timedelta(minutes=minutes)), expected)
        self.rt.publish.assert_called_once()
        self.assertEqual(read(self.root / 'weekly-training.state')['attempts'], 3)

    def test_auth_revoked_in_publish(self):
        from agent_hub.automation_cli import ApprovalChanged
        self.rt.publish.side_effect = ApprovalChanged()
        self.assertEqual(self.tick(), 'unknown')
        self.assertEqual(self.tick(SUNDAY + timedelta(days=1)), 'unknown')
        self.rt.publish.assert_called_once()

    def test_replayed_receipt(self):
        self.rt.fetch.side_effect = None
        runtime = Runtime(self.root)
        runtime._run = Mock(side_effect=['已核实推送，新增 2 场，修正 0 场', '已同步记录无变化'])
        self.rt.fetch.return_value = runtime.fetch()
        self.assertEqual(self.tick(), 'done')
        self.rt.analyze.assert_not_called()
        runtime._run = Mock(return_value='')
        with self.assertRaises(RuntimeError):
            runtime.publish('a'*64, ANSWER)


def stream(*events):
    return '\n'.join(json.dumps(event) for event in events)


INIT = dict(event='init', init=dict(model='gemini-4-neon-medium'))
RESULT = dict(event='result', result=dict(status='SUCCESS', num_turns=1, response=json.dumps(ANSWER)))
LOGIN = 'Logged in using ChatGPT'


class RoutingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rt = Runtime(Path(tmp.name))
        Installation(self, self.rt.home)
        self.codex = dict(available=True, quota=dict(pool='codex', state='exhausted'))
        self.agy = dict(available=True, quota=dict(pool='antigravity_gemini', state='normal'))
        client = patch('agent_hub.automation_runtime.Client')
        self.addCleanup(client.stop)
        self.rpc = client.start().return_value.request
        self.rpc.return_value = dict(result=dict(codex=self.codex, antigravity=self.agy))
        self.rt._run = Mock(return_value=stream(INIT, RESULT))

    def test_training_fallback(self):
        from agent_hub.automation_runtime import PROMPT
        packet = dict(SAMPLE, 新增=3)
        self.rt._run.return_value = stream(
            INIT, dict(event='step_update', step_update=dict(step_type='user_input')),
            dict(event='step_update', step_update=dict(step_type='agent_response')), RESULT)
        self.assertEqual(self.rt.analyze('codex', packet), ANSWER)
        self.rt._run.assert_called_once()
        cmd, data = self.rt._run.call_args.args
        settings = cmd[cmd.index('--settings') + 1]
        self.assertEqual(json.loads(settings), {
            'toolPermission': 'strict', 'allowNonWorkspaceAccess': False,
            'permissions': {'deny': ['read_file(*)', 'write_file(*)', 'command(*)', 'read_url(*)',
                                     'execute_url(*)', 'download_url(*)', 'mcp(*)']}})
        self.assertEqual(cmd, [str(self.rt.bin / 'agy'), '--sandbox', '--no-server',
                               '--disable-slash-commands', '--settings', settings,
                               '--model', 'gemini-4-neon-medium',
                               '--output-format', 'stream-json', '--print=', '--input-format', 'stream-json'])
        self.assertTrue(data.endswith('\n'))
        self.assertEqual(data.count('\n'), 1)
        self.assertEqual(json.loads(data), dict(event='user', message=dict(
            role='user', content=PROMPT + '\n' + json.dumps(packet, ensure_ascii=False))))
        self.assertEqual([c.args[1]['tool'] for c in self.rpc.call_args_list], ['list_agents'] * 2)

    def test_approval_covers_agy(self):
        job = dict(JOB, recipe='demo')
        paths = {Path(path).name for path, digest in self.rt.programs(job)}
        self.assertTrue({'automation_cli.py', 'automation_alerts.py', 'automation_health.py',
                         'automation_view.py'} <= paths)
        (self.rt.bin / 'agy').write_text('replacement')
        with self.assertRaises(PermissionError):
            self.rt.cli.verify(['agy'])

    def test_wrong_pool_unavailable_and_uncertain(self):
        for agent, pool in [(self.codex, 'codex'), (self.agy, 'antigravity_gemini')]:
            original = agent.copy()
            for state in ['unknown', 'tight', 'normal' if agent is self.codex else 'exhausted']:
                agent['quota'] = dict(pool=pool, state=state)
                if state == 'normal':
                    agent['quota']['pool'] = 'other'
                with self.assertRaises(PermissionError):
                    self.rt._model('new', 'data')
            agent.update(original, available=False)
            with self.assertRaises(PermissionError):
                self.rt._model('new', 'data')
            agent.update(original)
        self.agy['model'] = 'claude'
        with self.assertRaises(PermissionError):
            self.rt._model('new', 'data')
        del self.agy['model']
        self.agy['quota']['pool'] = 'antigravity_claude_gpt'
        with self.assertRaises(PermissionError):
            self.rt._model('new', 'data')
        self.rt._run.assert_not_called()

    def test_new_task_runtime_limit(self):
        self.codex['quota']['state'] = 'normal'
        for error in [dict(code='usage_limit_reached'),
                      dict(message='You’ve hit your usage limit. Upgrade to Pro or try again at noon.')]:
            events = stream(dict(type='error', **error), dict(type='turn.failed', error=error))
            self.rt._run = Mock(side_effect=[LOGIN, events, stream(INIT, RESULT)])
            self.assertEqual(self.rt._model('new', 'data'), json.dumps(ANSWER))
            self.assertEqual(self.rt._run.call_count, 3)
            self.assertEqual(json.loads(self.rt._run.call_args.args[1])['message']['content'], 'new\ndata')

    @patch('agent_hub.automation_runtime.subprocess.Popen')
    def test_nonzero_codex_exit(self, popen):
        del self.rt._run
        self.codex['quota']['state'] = 'normal'
        proc = popen.return_value.__enter__.return_value

        def respond(data, timeout):
            proc.returncode = int(data == b'new\ndata')
            if not data:
                return b'', LOGIN.encode()
            if proc.returncode:
                return stream(dict(type='turn.failed', error=dict(code='usage_limit_reached'))).encode(), b''
            return stream(INIT, RESULT).encode(), b''

        proc.communicate.side_effect = respond
        self.assertEqual(self.rt._model('new', 'data'), json.dumps(ANSWER))
        self.assertEqual(popen.call_count, 3)

    @patch('agent_hub.automation_runtime.subprocess.Popen')
    def test_nonzero_stderr_only_accepts_explicit_limit(self, popen):
        del self.rt._run
        self.codex['quota']['state'] = 'normal'
        proc = popen.return_value.__enter__.return_value
        proc.returncode = 1
        for error in [b'HTTP 429', b'permission denied', b'quota exceeded', b'not logged in']:
            proc.communicate.return_value = b'', error
            with self.assertRaises(RuntimeError):
                self.rt._run([str(self.rt.bin / 'codex'), 'exec'])
        proc.communicate.return_value = b'', b"ERROR: You've hit your usage limit."
        from agent_hub.automation_runtime import CodexExhausted
        with self.assertRaises(CodexExhausted):
            self.rt._run([str(self.rt.bin / 'codex'), 'exec'])
        self.rpc.assert_not_called()

    def test_no_other_fallback(self):
        self.codex['quota']['state'] = 'normal'
        quota = dict(type='turn.failed', error=dict(code='usage_limit_reached'))
        for failure in [TimeoutError(), PermissionError(), RuntimeError('usage limit reached'),
                        stream(dict(type='turn.failed', error=dict(message='429 rate limit exceeded'))),
                        stream(dict(type='turn.failed', error=dict(message='login required'))),
                        stream(dict(type='item.started', item=dict(type='command_execution')), quota),
                        stream(dict(type='item.completed', item=dict(type='agent_message',
                                                                    text='usage limit reached')),
                               dict(type='turn.completed'))]:
            self.rt._run = Mock(side_effect=[LOGIN, failure])
            with self.assertRaises((ValueError, RuntimeError, OSError)):
                self.rt.analyze('codex', SAMPLE)
            self.assertEqual(self.rt._run.call_count, 2)

    def test_invalid_gemini_fails_closed(self):
        for events in [(RESULT,), (INIT,), (INIT, RESULT, RESULT), (INIT, INIT, RESULT),
                       (dict(event='init', init=dict(model='claude')), RESULT),
                       (INIT, dict(event='tool'), RESULT),
                       (INIT, dict(event='step_update', step_update=dict(step_type='tool_call')), RESULT)]:
            self.rt._run.return_value = stream(*events)
            with self.assertRaises(ValueError):
                self.rt.analyze('codex', SAMPLE)
        for change in [dict(num_turns=2), dict(num_turns=True), dict(status='FAILED'),
                       dict(response=ANSWER), dict(response='{}')]:
            self.rt._run.return_value = stream(INIT, dict(event='result', result=dict(RESULT['result'], **change)))
            with self.assertRaises(ValueError):
                self.rt.analyze('codex', SAMPLE)
        self.rt._run = Mock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            self.rt.analyze('codex', SAMPLE)
        self.rt._run.assert_called_once()
