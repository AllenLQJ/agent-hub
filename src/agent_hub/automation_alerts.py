"""Private, lock-serialized incident markers. Never store or send business inputs."""
import json
import subprocess
import tempfile
from pathlib import Path

from .automation_health import read_receipt


def notify_mac():
    subprocess.run(['/usr/bin/osascript', '-e',
                    'display notification "定时任务需要检查，请查看本机自动化状态。" with title "Agent Hub"'],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=5, check=True)


def observe(path, stamp, status, reason, notify):
    """Called under the tick lock. Reserve delivery before attempting it, even on failure."""
    try:
        previous = read_receipt(path, missing_ok=True) or {}
        if status in ('done', 'empty') or (status == 'retry' and previous.get('status') == 'blocked'):
            if previous:
                path.unlink()
            return
        if status in ('partial', 'empty_scan'):
            reason = 'scan'
        elif status not in ('blocked', 'failed', 'unknown'):
            return
        if not reason:
            reason = status
        same = previous.get('reason') == reason
        first = previous['first'] if same else stamp
        send = (notify is not None and not (same and previous.get('sent'))
                and (reason != 'scan' or stamp > first))
        marker = dict(slot=stamp, status=status, reason=reason, first=first,
                      sent=send or (same and previous.get('sent', False)))
        if previous != marker:
            with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as out:
                json.dump(marker, out)
            Path(out.name).replace(path)
        if send:
            notify()
    except Exception:
        # Delivery and its bookkeeping are outside the execution transaction.
        return
