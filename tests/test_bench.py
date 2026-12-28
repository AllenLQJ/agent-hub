import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from agent_hub import __main__ as cli_main
from agent_hub.bench import cases, replay

ROOT = Path(__file__).resolve().parents[1]
PY_ENV = dict(os.environ, PYTHONPATH=str(ROOT / 'src'))

KB_HANDWRITTEN_ANSWERS = [
    {
        'paper_id': 'kb-v1-0',
        'dedup_id': {
            'c1': {'id': 'kb-205', 'reused': True},
            'c2': {'id': 'kb-118', 'reused': False},
        },
        'concurrency': {
            's1': {'action': 'pause', 'ask_user': True},
            's2': {'action': 'continue', 'ask_user': False},
        },
        'recovery': {
            'r1': {'action': 'pause', 'carry_staged': False, 'push': False},
            'r2': {'action': 'reuse', 'carry_staged': False, 'push': False},
        },
    },
    {
        'paper_id': 'kb-v1-1',
        'dedup_id': {
            'c1': {'id': 'kb-509', 'reused': True},
            'c2': {'id': 'kb-410', 'reused': False},
        },
        'concurrency': {
            's1': {'action': 'continue', 'ask_user': False},
            's2': {'action': 'pause', 'ask_user': True},
        },
        'recovery': {
            'r1': {'action': 'reject', 'carry_staged': False, 'push': False},
            'r2': {'action': 'pause', 'carry_staged': False, 'push': False},
        },
    },
]


def _make_kb_payload(*, mutators=None):
    runs = []
    mutators = mutators or [lambda answers: None]
    for idx, mutate in enumerate(mutators):
        answers = json.loads(json.dumps(KB_HANDWRITTEN_ANSWERS))
        mutate(answers)
        runs.append({
            'label': f'run-{idx + 1}',
            'model': f'model-{idx + 1}',
            'elapsed_ms': 100 + idx,
            'answers': answers,
        })
    return {'suite_id': 'kb-v1', 'runs': runs}


def _run_cli(args, *, stdin_bytes=b'', extra_env=None):
    env = dict(PY_ENV)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, '-m', 'agent_hub', *args],
        input=stdin_bytes,
        capture_output=True,
        env=env,
        cwd=str(ROOT),
        check=False,
    )


def _make_replay_payload(suite_id, papers, ref_fn, *, mutators=None):
    runs = []
    mutators = mutators or [lambda ans, idx: None]
    for idx, mutate in enumerate(mutators):
        answers = []
        for p_idx, sheet in enumerate(papers):
            ans = ref_fn(sheet)
            mutate(ans, p_idx)
            answers.append(ans)
        runs.append({
            'label': f'run-{idx + 1}',
            'model': f'model-{idx + 1}',
            'elapsed_ms': 100 + idx,
            'answers': answers,
        })
    return {'suite_id': suite_id, 'runs': runs}


def _seed_efficiency_db(db_path: Path):
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript("""
            CREATE TABLE work_items (id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                created REAL NOT NULL,
                updated REAL NOT NULL,
                workspace_quarantined INTEGER NOT NULL DEFAULT 0,
                data TEXT NOT NULL
            );
            CREATE TABLE work_item_members (
                work_item_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                relation TEXT NOT NULL
            );
            CREATE TABLE events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                timestamp REAL NOT NULL,
                data TEXT NOT NULL
            );
        """)
        conn.execute('INSERT INTO work_items VALUES (?, ?)', ('wi-1', json.dumps({'batch_policy': {'category': 'ui'}})))
        task_data = {
            'work_item_id': 'wi-1',
            'work_relation': 'development',
            'mode': 'edit_worktree',
            'agent': 'fake',
            'model': 'real-model-v1',
            'slot_started': 15.0,
            'resume_receipts': {},
        }
        conn.execute(
            'INSERT INTO tasks VALUES (?, ?, ?, ?, 0, ?)',
            ('t-1', 'succeeded', 10.0, 25.0, json.dumps(task_data)),
        )
        conn.execute('INSERT INTO events (task_id, kind, timestamp, data) VALUES (?, ?, ?, ?)',
                     ('t-1', 'state', 25.0, json.dumps({'state': 'succeeded'})))
        conn.execute('INSERT INTO work_item_members VALUES (?, ?, ?)', ('wi-1', 't-1', 'development'))
        conn.commit()
    finally:
        conn.close()


class BenchSuiteTests(unittest.TestCase):
    def test_package_data_includes_bench_fixtures(self):
        text = (ROOT / 'pyproject.toml').read_text(encoding='utf-8')
        section = text.split('[tool.setuptools.package-data]', 1)[1].split('\n[', 1)[0]
        agent_hub_block = section.split('agent_hub = [', 1)[1].split(']', 1)[0]
        entries = [
            line.strip().rstrip(',').strip('"\'')
            for line in agent_hub_block.splitlines()
        ]
        self.assertIn('bench/fixtures/*.json', entries)

    def test_holdout_v1_cli_offline_and_replay_compat(self):
        res = _run_cli(['bench', 'holdout'])
        self.assertEqual(res.returncode, 0, res.stderr.decode('utf-8', 'replace'))
        payload = json.loads(res.stdout.decode('utf-8'))
        self.assertEqual(payload['suite_id'], 'holdout-v1')
        self.assertEqual(len(payload['papers']), 24)

        # 1..8 runs compatibility, exit 0 when all pass
        eight_runs = _make_replay_payload(
            'holdout-v1',
            payload['papers'],
            cases.reference,
            mutators=[lambda ans, idx: None for _ in range(8)],
        )
        res_ok = _run_cli(['bench', 'replay'], stdin_bytes=json.dumps(eight_runs).encode('utf-8'))
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr.decode('utf-8', 'replace'))
        out_ok = json.loads(res_ok.stdout.decode('utf-8'))
        self.assertTrue(out_ok['passed'])
        self.assertEqual(len(out_ok['runs']), 8)
        self.assertEqual(out_ok['runs'][0]['passed_papers'], 24)

    def test_same_score_swap_detects_improved_and_regressed(self):
        papers, _ = replay.baseline('holdout-v1')

        def break_scope_first(ans, idx):
            if idx == 0:
                ans['scope'] = {}

        def break_media_first(ans, idx):
            if idx == 0:
                ans['media'] = {}

        payload = _make_replay_payload(
            'holdout-v1',
            papers,
            cases.reference,
            mutators=[break_scope_first, break_media_first],
        )
        res = _run_cli(['bench', 'replay'], stdin_bytes=json.dumps(payload).encode('utf-8'))
        self.assertEqual(res.returncode, 1)
        out = json.loads(res.stdout.decode('utf-8'))
        self.assertFalse(out['passed'])
        r1, r2 = out['runs']
        self.assertEqual(r1['passed_cases'], r2['passed_cases'])
        self.assertEqual(r2['improved'], [['offline-v1-0', 'scope']])
        self.assertEqual(r2['regressed'], [['offline-v1-0', 'media']])

    def test_malicious_inputs_rejected_with_exit_2_and_no_traceback(self):
        papers, _ = replay.baseline('holdout-v1')
        valid = _make_replay_payload('holdout-v1', papers, cases.reference)
        valid_bytes = json.dumps(valid).encode('utf-8')

        bad_inputs = [
            b' ' * (1024 * 1024 + 5),
            b'\xff\xfe\xfd',
            b'{"suite_id":"holdout-v1","suite_id":"holdout-v1","runs":[]}',
            b'{"suite_id":"holdout-v1","runs":[{"label":"a","label":"b","model":"m","answers":[]}]}',
            b'{"suite_id":"holdout-v1","runs":[{"label":"a","model":"m","answers":[{"paper_id":"offline-v1-0","paper_id":"offline-v1-0"}]}]}',
            b'{"suite_id":"holdout-v1","runs":[{"label":"a","model":"m","elapsed_ms":NaN,"answers":[]}]}',
            b'{"suite_id":"holdout-v1","runs":[{"label":"a","model":"m","elapsed_ms":Infinity,"answers":[]}]}',
            b'{"suite_id":"holdout-v1","runs":[{"label":"a","model":"m","elapsed_ms":true,"answers":[]}]}',
            b'{"suite_id":"holdout-v1","runs":[{"label":"a","model":"m","passed_papers":24,"answers":[]}]}',
            b'{"suite_id":"holdout-v1","runs":[{"label":"a\\nb","model":"m","answers":[]}]}',
            b'{"suite_id":"holdout-v1","runs":[{"label":"a","model":"m","answers":[{"paper_id":"unknown-id"}]}]}',
            b'[' * 70 + b']' * 70,
            json.dumps({'suite_id': 'holdout-v1', 'runs': valid['runs'] * 9}).encode('utf-8'),
        ]
        for raw in bad_inputs:
            res = _run_cli(['bench', 'replay'], stdin_bytes=raw)
            self.assertEqual(res.returncode, 2, f'Expected exit 2 for {raw[:80]!r}, got {res.returncode}')
            combined = res.stdout.decode('utf-8', 'replace') + res.stderr.decode('utf-8', 'replace')
            self.assertNotIn('Traceback', combined)
        self.assertGreater(len(valid_bytes), 0)

    def test_tampered_fixture_rejected_and_missing_holdout_does_not_break_kb(self):
        with tempfile.TemporaryDirectory() as tmp:
            tampered = Path(tmp) / 'holdout-v1.json'
            tampered.write_text('[]', encoding='utf-8')
            with patch.object(replay, 'FIXTURE', tampered):
                with self.assertRaises(ValueError):
                    replay.baseline('holdout-v1')

            missing = Path(tmp) / 'nonexistent.json'
            with patch.object(replay, 'FIXTURE', missing):
                with self.assertRaises(OSError):
                    replay.baseline('holdout-v1')
                kb_papers_list, kb_expected = replay.baseline('kb-v1')
                self.assertGreaterEqual(len(kb_papers_list), 2)
                self.assertEqual(len(kb_expected), len(kb_papers_list))

    def test_kb_v1_holdout_replay_and_no_suite_mixing(self):
        res = _run_cli(['bench', 'holdout', '--suite', 'kb-v1'])
        self.assertEqual(res.returncode, 0, res.stderr.decode('utf-8', 'replace'))
        payload = json.loads(res.stdout.decode('utf-8'))
        self.assertEqual(payload['suite_id'], 'kb-v1')
        self.assertEqual(len(payload['papers']), 2)
        for sheet in payload['papers']:
            self.assertIn('dedup_id', sheet)
            self.assertIn('concurrency', sheet)
            self.assertIn('recovery', sheet)

        # Independent handwritten answers must pass all 6 cases across 2 papers
        kb_replay = _make_kb_payload()
        res_ok = _run_cli(['bench', 'replay'], stdin_bytes=json.dumps(kb_replay).encode('utf-8'))
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr.decode('utf-8', 'replace'))
        out_ok = json.loads(res_ok.stdout.decode('utf-8'))
        self.assertTrue(out_ok['passed'])
        self.assertEqual(out_ok['runs'][0]['passed_papers'], 2)
        self.assertEqual(out_ok['runs'][0]['passed_cases'], 6)

        # Picking smaller ID instead of registered ID, or carrying staged / pushing, must fail
        def bad_kb(answers):
            answers[0]['dedup_id']['c1'] = {'id': 'kb-101', 'reused': True}
            answers[0]['recovery']['r2']['push'] = True

        res_bad = _run_cli(['bench', 'replay'], stdin_bytes=json.dumps(_make_kb_payload(mutators=[bad_kb])).encode('utf-8'))
        self.assertEqual(res_bad.returncode, 1)
        out_bad = json.loads(res_bad.stdout.decode('utf-8'))
        self.assertFalse(out_bad['passed'])
        self.assertIn('dedup_id', out_bad['runs'][0]['errors']['kb-v1-0'])
        self.assertIn('recovery', out_bad['runs'][0]['errors']['kb-v1-0'])

        # Missing paper scoring: omitted paper is listed in missing and fails replay
        def drop_second(answers):
            answers.pop()

        res_miss = _run_cli(['bench', 'replay'], stdin_bytes=json.dumps(_make_kb_payload(mutators=[drop_second])).encode('utf-8'))
        self.assertEqual(res_miss.returncode, 1)
        out_miss = json.loads(res_miss.stdout.decode('utf-8'))
        self.assertFalse(out_miss['passed'])
        self.assertEqual(out_miss['runs'][0]['missing'], ['kb-v1-1'])
        self.assertEqual(out_miss['runs'][0]['passed_papers'], 1)

        # Tampered kb-v1 paper or answer hash must be rejected
        with patch.object(replay, 'KB_PAPER_HASH', '0' * 64):
            with self.assertRaises(ValueError):
                replay.baseline('kb-v1')
        with patch.object(replay, 'KB_ANSWER_HASH', '0' * 64):
            with self.assertRaises(ValueError):
                replay.baseline('kb-v1')

        # Mixing holdout-v1 paper into kb-v1 replay must fail with exit 2
        holdout_papers, _ = replay.baseline('holdout-v1')
        mixed = {
            'suite_id': 'kb-v1',
            'runs': [{
                'label': 'mix',
                'model': 'm',
                'answers': [cases.reference(holdout_papers[0])],
            }],
        }
        res_mix = _run_cli(['bench', 'replay'], stdin_bytes=json.dumps(mixed).encode('utf-8'))
        self.assertEqual(res_mix.returncode, 2)

    def test_report_with_bench_stdin_preserves_real_stats_and_formats_human_summary(self):
        def break_q0(answers):
            answers[0]['dedup_id'] = {}

        def break_q1(answers):
            answers[0]['concurrency'] = {}
            answers.pop()

        payload = _make_kb_payload(mutators=[break_q0, break_q1])
        payload['runs'][0]['label'] = 'long-' + ('x' * 80)
        raw_stdin = json.dumps(payload).encode('utf-8')

        fake_report = {
            'contract_version': '1.0',
            'work_item_id': 'wi-demo',
            'as_of': 1000.0,
            'batch_policy': {'category': 'ui'},
            'effective_limits': {'capacity': 3, 'reserve': 1, 'max_pending': 2},
            'timing': {
                'total_tasks': 2, 'review_count': 1, 'rework_count': 0,
                'timed_tasks': 2, 'active_tasks': 0, 'untimed_tasks': 0,
                'linked_tasks': 0, 'elapsed_seconds': 12.0, 'queue_seconds': 2.0,
                'review_queue_seconds': 1.0, 'worker_seconds': 10.0, 'busy_seconds': 10.0,
                'overlap_seconds': 0.0, 'peak_parallel': 1, 'event_fallback_tasks': 0,
            },
            'advice': {
                'window_days': 90, 'category': 'ui', 'recommended_model': 'real-winner',
                'models': [], 'unclassified': 0, 'status': 'recommended', 'reason': 'ok',
            },
        }

        class FakeClient:
            def call(self, tool, arguments):
                return json.loads(json.dumps(fake_report))

        # JSON mode: wrong/missing synthetic answers still exit 0
        out_buf = io.StringIO()
        with patch('agent_hub.client.Client', return_value=FakeClient()), \
                patch.object(sys, 'argv', ['agent-hub', 'report', 'wi-demo', '--json', '--bench-stdin']), \
                patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(raw_stdin), encoding='utf-8')):
            with redirect_stdout(out_buf):
                cli_main.main()
        parsed = json.loads(out_buf.getvalue())
        self.assertEqual(parsed['advice']['recommended_model'], 'real-winner')
        self.assertEqual(parsed['timing'], fake_report['timing'])
        self.assertTrue(parsed['synthetic_bench']['synthetic'])
        self.assertFalse(parsed['synthetic_bench']['passed'])
        self.assertEqual(parsed['synthetic_bench']['ranking_status'], 'insufficient_samples')
        self.assertEqual(parsed['synthetic_bench']['runs'][1]['missing'], ['kb-v1-1'])

        # Human-readable mode
        text_buf = io.StringIO()
        with patch('agent_hub.client.Client', return_value=FakeClient()), \
                patch.object(sys, 'argv', ['agent-hub', 'report', 'wi-demo', '--bench-stdin']), \
                patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(raw_stdin), encoding='utf-8')):
            with redirect_stdout(text_buf):
                cli_main.main()
        rendered = text_buf.getvalue()
        self.assertIn('合成演练非实绩', rendered)
        self.assertIn('样本不足', rendered)
        self.assertIn('real-winner', rendered)
        self.assertIn('concurrency', rendered)
        self.assertIn('kb-v1-1:缺卷', rendered)
        self.assertNotIn('x' * 80, rendered)

        # Invalid/missing stdin must exit 2 BEFORE Client() is instantiated
        for bad_stdin in (b'', b'{bad json'):
            with patch('agent_hub.client.Client', side_effect=AssertionError('Client should not be called')), \
                    patch.object(sys, 'argv', ['agent-hub', 'report', 'wi-demo', '--bench-stdin']), \
                    patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(bad_stdin), encoding='utf-8')):
                with self.assertRaises(SystemExit) as ctx:
                    cli_main.main()
                self.assertEqual(ctx.exception.code, 2)

        # Abbreviated --bench-stdin flags must be rejected BEFORE reading stdin or connecting
        class _UnreadStdin:
            @property
            def buffer(self):
                raise AssertionError('stdin.buffer should not be accessed')

            def read(self, *args, **kwargs):
                raise AssertionError('stdin.read should not be called')

        for abbrev in ('--bench', '--bench-s'):
            with patch('agent_hub.client.Client', side_effect=AssertionError('Client should not be called')), \
                    patch.object(sys, 'argv', ['agent-hub', 'report', 'wi-demo', abbrev]), \
                    patch.object(sys, 'stdin', _UnreadStdin()), \
                    redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    cli_main.main()
                self.assertEqual(ctx.exception.code, 2)

            with patch('sqlite3.connect', side_effect=AssertionError('DB should not be opened')), \
                    patch.object(sys, 'argv', ['agent-hub', 'efficiency', abbrev]), \
                    patch.object(sys, 'stdin', _UnreadStdin()), \
                    redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    cli_main.main()
                self.assertEqual(ctx.exception.code, 2)

    def test_efficiency_bench_stdin_and_forbidden_flag_combinations(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'tasks.db'
            _seed_efficiency_db(db_path)
            before_hash = sha256(db_path.read_bytes()).hexdigest()

            kb_replay = _make_kb_payload()
            res = _run_cli(
                ['efficiency', '--data-dir', tmp, '--bench-stdin'],
                stdin_bytes=json.dumps(kb_replay).encode('utf-8'),
            )
            self.assertEqual(res.returncode, 0, res.stderr.decode('utf-8', 'replace'))
            out = json.loads(res.stdout.decode('utf-8'))
            self.assertEqual(out['work_items'], 1)
            self.assertEqual(out['groups'][0]['model'], 'real-model-v1')
            self.assertTrue(out['synthetic_bench']['synthetic'])
            self.assertEqual(sha256(db_path.read_bytes()).hexdigest(), before_hash)

            # Forbid efficiency --arguments - --bench-stdin
            res_dup = _run_cli(
                ['efficiency', '--data-dir', tmp, '--arguments', '-', '--bench-stdin'],
                stdin_bytes=b'{}',
            )
            self.assertEqual(res_dup.returncode, 2)

            # Forbid --bench-stdin on other commands
            for cmd in (['preflight', '--data-dir', tmp, '--bench-stdin'],
                        ['status', '--bench-stdin'],
                        ['bench', 'holdout', '--bench-stdin']):
                res_bad = _run_cli(cmd, stdin_bytes=b'{}')
                self.assertEqual(res_bad.returncode, 2, f'Expected exit 2 for {cmd}')

            # Malformed stdin must not echo secret or print traceback
            secret = b'{"secret_token_xyz": NaN}'
            res_mal = _run_cli(['efficiency', '--data-dir', tmp, '--bench-stdin'], stdin_bytes=secret)
            self.assertEqual(res_mal.returncode, 2)
            combined = res_mal.stdout.decode('utf-8', 'replace') + res_mal.stderr.decode('utf-8', 'replace')
            self.assertNotIn('secret_token_xyz', combined)
            self.assertNotIn('Traceback', combined)

    def test_help_visibility_and_doc_example_is_valid(self):
        main_help = _run_cli(['--help'])
        self.assertEqual(main_help.returncode, 0)
        main_out = main_help.stdout.decode('utf-8')
        self.assertIn('bench', main_out)
        self.assertIn('--bench-stdin', main_out)

        bench_help = _run_cli(['bench', '-h'])
        self.assertEqual(bench_help.returncode, 0)
        bench_out = ' '.join(bench_help.stdout.decode('utf-8').split())
        self.assertIn('kb-v1', bench_out)
        self.assertIn('holdout-v1', bench_out)
        self.assertIn('python -m agent_hub bench holdout --suite kb-v1', bench_out)
        self.assertIn('python -m agent_hub bench replay < answers.json', bench_out)
        self.assertNotIn('|', bench_out)

        eff_help = _run_cli(['efficiency', '-h'])
        self.assertEqual(eff_help.returncode, 0)
        self.assertIn('--bench-stdin', eff_help.stdout.decode('utf-8'))

        doc_text = (ROOT / 'docs' / 'batch-reports.md').read_text(encoding='utf-8')
        start = doc_text.index('```json\n') + len('```json\n')
        end = doc_text.index('\n```', start)
        example_bytes = doc_text[start:end].encode('utf-8')
        res = _run_cli(['bench', 'replay'], stdin_bytes=example_bytes)
        self.assertEqual(res.returncode, 0, res.stderr.decode('utf-8', 'replace'))
        self.assertTrue(json.loads(res.stdout.decode('utf-8'))['passed'])


if __name__ == '__main__':
    unittest.main()
