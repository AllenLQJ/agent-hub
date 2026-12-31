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

STAGES = {
    'state': '状态读取', 'approval': '核准或程序检查', 'signature': '签名检查', 'version': '版本检查',
    'reader': '读取器检查', 'prepare': '费用准备', 'daily_model': '费用准备后的复核',
    'apply': '费用提交', 'review': '训练同步', 'publish': '训练发布',
    'model': '模型分析', 'limit': '尝试次数已用尽', 'interrupted': '运行中断',
}
FAULTS = {
    'timeout': '超时', 'connection': '连接中断', 'permission': '权限或登录异常',
    'validation': '校验未通过', 'approval': '核准已变化',
}


def safe_reason(value):
    """Limit both incident markers and human output to fixed codes."""
    if not isinstance(value, str):
        return None
    stage, dot, fault = value.partition('.')
    return value if stage in STAGES and (not dot or fault in FAULTS) else None


GUIDANCE = {
    'running': '正在处理，请等待回执',
    'overdue': '本期无启动记录，请检查定时入口',
    'retry': '模型连接暂时异常，请等待自动重试',
    'retry_overdue': '未见重试回执，请检查定时入口',
    'partial': '部分来源未读取，结果可能遗漏，请核对来源',
    'empty_scan': '无法确认是否有新增，请检查来源和读取权限',
    'unknown': '缺少完整回执，请核对实际结果，勿重复提交',
    'failed': '本期已停止，请检查订阅和运行环境',
    'blocked': '请核对授权、组件版本和权限',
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
        status = cleaned.lower()
        label = STATUS_LABELS.get(status, cleaned)
        if status in GUIDANCE:
            stage, _, fault = (safe_reason(row.get('error')) or '').partition('.')
            hint = ('请核对本机状态文件和读取权限，勿直接重跑'
                    if stage == 'state' else GUIDANCE[status])
            return ' · '.join(filter(None, (label, STAGES.get(stage), FAULTS.get(fault), hint)))
        return label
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
