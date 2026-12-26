"""Shared verdict parsing for delivery, audit history and handoffs."""
import re

# deliver.REVIEW_PROMPT asks for a standalone line bound to the reviewed commit.
# Evaluate all formal lines before truncation. Legacy labels are for history only.
_FORMAL_VERDICT = re.compile(r'VERDICT:\s*(PASS|FAIL)\s+([0-9a-f]{40})')
_REVIEW_TARGET = re.compile(r'(?:当前目录检出的提交应为|VERDICT:\s*(?:PASS|FAIL))\s*([0-9a-f]{40})(?![0-9a-f])')
_LEGACY_LABEL = r'PASS|FAIL(?:ED)?|REJECT(?:ED)?|REVISION_REQUIRED'
_LEGACY_VERDICT = re.compile(rf'(?:结论[：:]\s*)?({_LEGACY_LABEL})(?=$|[：:。,.，])', re.I)
_OTHER_LABEL = re.compile(rf'\b(?:{_LEGACY_LABEL})\b', re.I)


def review_verdict(lines, prompt=None, *, commit=None, formal_only=False):
    """Return the explicit verdict and its line index, or no verdict if evidence conflicts."""
    formal, legacy = {}, {}
    for index, raw in enumerate(lines):
        line = raw.strip().strip(' \t*`')
        if re.match(r'VERDICT(?:\s*[:：]|\s+(?:PASS|FAIL)\b)', line.lstrip('#>-* `'), re.I):
            match = _FORMAL_VERDICT.fullmatch(line)
            if not match:
                return None, None
            formal[match.groups()] = index
        elif match := _LEGACY_VERDICT.match(line.lstrip('# ').replace('**', '')):
            legacy[match[1].upper()] = index
            for other in _OTHER_LABEL.findall(match.string, match.end()):
                legacy[other.upper()] = index
    targets = set(_REVIEW_TARGET.findall(prompt or ''))
    if commit is not None:
        if targets and targets != {commit}:
            return None, None
        targets = {commit}
    if formal or targets:
        if len(formal) != 1:
            return None, None
        (verdict, sha), index = next(iter(formal.items()))
        if not targets:
            targets = set(re.findall(r'(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])', prompt or ''))
        if targets == {sha}:
            return verdict, index
    elif not formal_only and len(legacy) == 1:
        return next(iter(legacy.items()))
    return None, None
