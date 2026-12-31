"""Unit and regression tests for agent_hub.automation_view."""

from __future__ import annotations

import unittest

from agent_hub.automation_view import EMPTY_MESSAGE, MISSING, STATUS_LABELS, render_status


class AutomationViewTests(unittest.TestCase):
    def test_empty_rows_returns_friendly_message(self):
        out = render_status([])
        self.assertEqual(out, EMPTY_MESSAGE)
        self.assertTrue(out.strip())

    def test_renders_chinese_headers_and_full_row(self):
        rows = [
            {
                'id': 'auto-1',
                'provider': 'codex',
                'enabled': True,
                'next_run': '2026-12-28T16:00:00+08:00',
                'status': 'running',
                'attempts': 2,
                'last_run': '2026-12-28T15:00:00+08:00',
            }
        ]
        out = render_status(rows)
        lines = out.splitlines()
        self.assertEqual(len(lines), 3)
        for header in ('任务ID', '提供方', '启用', '下次运行', '状态', '尝试', '上次运行'):
            self.assertIn(header, lines[0])
        self.assertIn('auto-1', lines[2])
        self.assertIn('codex', lines[2])
        self.assertIn('是', lines[2])
        self.assertIn('2026-12-28T16:00:00+08:00', lines[2])
        self.assertIn('运行中', lines[2])
        self.assertIn('2', lines[2])
        self.assertIn('2026-12-28T15:00:00+08:00', lines[2])

    def test_all_status_mappings_and_case_insensitivity(self):
        expected = {
            'idle': '空闲',
            'running': '运行中',
            'done': '已完成',
            'empty': '无新增',
            'waiting': '待执行',
            'overdue': '逾期未启动',
            'partial': '部分完成',
            'empty_scan': '未读到来源',
            'unknown': '结果待核',
            'retry': '等待重试',
            'retry_overdue': '重试逾期',
            'failed': '失败',
            'blocked': '阻塞',
        }
        self.assertEqual(STATUS_LABELS, expected)
        rows = [
            {'id': f'job-{idx}', 'status': key.upper() if idx % 2 else key}
            for idx, key in enumerate(expected)
        ]
        out = render_status(rows)
        lines = out.splitlines()
        self.assertEqual(len(lines), 2 + len(expected))
        for idx, zh in enumerate(expected.values()):
            self.assertIn(zh, lines[2 + idx])

    def test_unknown_status_passes_through_sanitized(self):
        out = render_status([{'id': 'j1', 'status': 'paused'}])
        self.assertIn('paused', out.splitlines()[2])

    def test_missing_and_falsy_values(self):
        rows = [
            {
                'id': 0,
                'provider': None,
                'enabled': False,
                'next_run': '',
                'attempts': 0,
                # last_run omitted, status omitted
            }
        ]
        out = render_status(rows)
        row_line = out.splitlines()[2]
        self.assertIn('0', row_line)
        self.assertIn('否', row_line)
        # provider, next_run, status, last_run => 4 missing cells
        self.assertEqual(row_line.count(MISSING), 4)

    def test_hides_unlisted_fields(self):
        rows = [
            {
                'id': 'job-sec',
                'provider': 'claude',
                'enabled': True,
                'next_run': '2026-12-28T17:00:00Z',
                'status': 'idle',
                'attempts': 1,
                'last_run': '2026-12-28T16:00:00Z',
                'token': 'super-secret-token-123',
                'internal_error': 'traceback-hidden',
                'extra': {'nested': 'hidden-value'},
            }
        ]
        out = render_status(rows)
        self.assertNotIn('super-secret-token-123', out)
        self.assertNotIn('traceback-hidden', out)
        self.assertNotIn('hidden-value', out)
        self.assertNotIn('token', out)

    def test_sanitizes_control_characters_and_ansi_escapes(self):
        rows = [
            {
                'id': 'job\n1\r\n\t\x00\x7f',
                'provider': '\x1b[31mcodex\x1b[0m',
                'enabled': True,
                'next_run': '2026-12-28T18:00:00Z\u2028',
                'status': '\x1b[32mrunning\x1b[0m',
                'attempts': 3,
                'last_run': '\x00\x07\x1f\x9b',
            }
        ]
        out = render_status(rows)
        lines = out.splitlines()
        self.assertEqual(len(lines), 3)
        row_line = lines[2]
        self.assertIn('job 1', row_line)
        self.assertIn('codex', row_line)
        self.assertIn('运行中', row_line)
        self.assertIn('2026-12-28T18:00:00Z', row_line)
        self.assertIn(MISSING, row_line)
        for forbidden in ('\x1b', '\x00', '\x07', '\x1f', '\x7f', '\x9b', '\r', '\t', '\u2028'):
            self.assertNotIn(forbidden, out)


if __name__ == '__main__':
    unittest.main()
