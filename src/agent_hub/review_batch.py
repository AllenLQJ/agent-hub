"""Pure validation for batched review answers."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

_ANSWER_KEYS = frozenset({'key', 'decision', 'summary', 'question'})
_DECISIONS = frozenset({'confirm', 'observe'})
_FORBIDDEN_CHARS = frozenset('@<>`')
_LINK_RE = re.compile(
    r'(?i)(?:[a-z][a-z0-9+.-]*://|(?<![a-z0-9])mailto:|(?<![a-z0-9])www\.[a-z0-9]'
    r'|(?<![a-z0-9._-])[a-z0-9](?:[a-z0-9-]*[a-z0-9])?'
    r'\.(?:com|cn|net|org|io|dev|app|ai|gov|edu|co|me|cc|tv|xyz|top|info|biz)(?![a-z0-9]))'
)
_DIGITS_RE = re.compile(r'\d{7,}')


def _validate_text(value: Any, field: str, min_len: int, max_len: int) -> None:
    if not isinstance(value, str):
        raise ValueError(f'{field} must be a string')
    if not (min_len <= len(value) <= max_len):
        raise ValueError(f'{field} length must be between {min_len} and {max_len}')
    if value != value.strip():
        raise ValueError(f'{field} must not have leading or trailing whitespace')
    if any(unicodedata.category(ch) == 'Cc' or ch in '\u2028\u2029' for ch in value):
        raise ValueError(f'{field} must not contain control characters')
    if any(ch in _FORBIDDEN_CHARS for ch in value):
        raise ValueError(f'{field} contains forbidden characters')
    if _LINK_RE.search(value):
        raise ValueError(f'{field} must not contain links')
    if _DIGITS_RE.search(value):
        raise ValueError(f'{field} must not contain 7 or more consecutive digits')


def validate_batch(
    pending: list[dict[str, Any]],
    answers: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not isinstance(pending, list):
        raise ValueError('pending must be a list')
    if not isinstance(answers, list):
        raise ValueError('answers must be a list')

    required: dict[str, bool] = {}
    for item in pending:
        if not isinstance(item, dict):
            raise ValueError('each pending item must be a dict')
        key = item.get('key')
        if not isinstance(key, str) or not key.strip():
            raise ValueError('pending key must be a non-empty string')
        if key in required:
            raise ValueError(f'duplicate pending key: {key!r}')
        must_confirm = item.get('mustConfirm')
        if type(must_confirm) is not bool:
            raise ValueError(f'pending mustConfirm must be a bool for key {key!r}')
        required[key] = must_confirm

    seen: set[str] = set()
    for item in answers:
        if not isinstance(item, dict):
            raise ValueError('each answer item must be a dict')
        if set(item.keys()) != _ANSWER_KEYS:
            raise ValueError('answer must contain exactly key, decision, summary, question')
        key = item['key']
        if not isinstance(key, str) or key not in required:
            raise ValueError(f'unknown answer key: {key!r}')
        if key in seen:
            raise ValueError(f'duplicate answer key: {key!r}')
        seen.add(key)

        decision = item['decision']
        if not isinstance(decision, str) or decision not in _DECISIONS:
            raise ValueError(f'invalid decision for key {key!r}')
        if required[key] and decision != 'confirm':
            raise ValueError(f'mustConfirm requires confirm decision for key {key!r}')

        _validate_text(item['summary'], 'summary', 1, 100)

        question = item['question']
        if decision == 'observe':
            if not isinstance(question, str) or question != '':
                raise ValueError(f'observe decision requires empty question for key {key!r}')
        else:
            _validate_text(question, 'question', 1, 65)
            if not question.endswith(('?', '？')):
                raise ValueError(f'confirm question must end with a question mark for key {key!r}')

    if len(seen) != len(required):
        raise ValueError('answers must match all pending keys one-to-one')

    return answers
