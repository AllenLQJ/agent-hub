"""Compact Chinese CLI table renderer for automation status rows."""

from __future__ import annotations

from collections.abc import Mapping
import re
import unicodedata

COLUMNS: tuple[tuple[str, str], ...] = (
    ('id', '任务ID'),
    ('provider', '提供方'),
    ('enabled', '启用'),
    ('next_run', '下次运行'),
    ('status', '状态'),
    ('attempts', '尝试'),
    ('last_run', '上次运行'),
)

STATUS_LABELS: dict[str, str] = {
    'idle': '空闲',
    'running': '运行中',
    'done': '已完成',
    'empty': '无任务',
    'retry': '重试中',
    'failed': '失败',
    'blocked': '阻塞',
}

MISSING = '—'
EMPTY_MESSAGE = '暂无自动化任务'

_ANSI_ESCAPE_RE = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])')
_LINE_BREAK_CHARS = frozenset('\r\n\t\v\f\u0085\u2028\u2029')


def _sanitize_text(value: object) -> str:
    text = str(value)
    if '\x1b' in text:
        text = _ANSI_ESCAPE_RE.sub('', text)
    chars: list[str] = []
    for ch in text:
        if ch in _LINE_BREAK_CHARS:
            chars.append(' ')
        elif unicodedata.category(ch) in ('Cc', 'Zl', 'Zp'):
            continue
        else:
            chars.append(ch)
    return re.sub(r' {2,}', ' ', ''.join(chars)).strip()


def _format_cell(key: str, row: Mapping[str, object]) -> str:
    if key not in row:
        return MISSING
    value = row[key]
    if value is None:
        return MISSING
    if key == 'enabled':
        if isinstance(value, bool):
            return '是' if value else '否'
        cleaned = _sanitize_text(value)
        return cleaned or MISSING
    if key == 'attempts':
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
        cleaned = _sanitize_text(value)
        return cleaned or MISSING
    cleaned = _sanitize_text(value)
    if not cleaned:
        return MISSING
    if key == 'status':
        return STATUS_LABELS.get(cleaned.lower(), cleaned)
    return cleaned


def _display_width(text: str) -> int:
    width = 0
    for ch in text:
        if unicodedata.category(ch) in ('Mn', 'Mc', 'Me'):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1
    return width


def _pad_right(text: str, target_width: int) -> str:
    pad = max(0, target_width - _display_width(text))
    return text + ' ' * pad


def render_status(rows: list[dict]) -> str:
    """Render automation status rows as a compact Chinese CLI table."""
    if not rows:
        return EMPTY_MESSAGE

    headers = [label for _, label in COLUMNS]
    formatted_rows = [
        [_format_cell(key, row if isinstance(row, Mapping) else {}) for key, _ in COLUMNS]
        for row in rows
    ]

    widths = [
        max([_display_width(headers[idx]), *( _display_width(r[idx]) for r in formatted_rows )])
        for idx in range(len(COLUMNS))
    ]

    lines = [
        '  '.join(_pad_right(headers[idx], widths[idx]) for idx in range(len(COLUMNS))).rstrip(),
        '  '.join('-' * widths[idx] for idx in range(len(COLUMNS))),
    ]
    for formatted in formatted_rows:
        lines.append(
            '  '.join(_pad_right(formatted[idx], widths[idx]) for idx in range(len(COLUMNS))).rstrip()
        )
    return '\n'.join(lines)
