"""One-shot macOS reader handoff. Hub alone owns timing, model selection and validation."""
import os
import plistlib
import secrets
import stat
import subprocess
import time
from pathlib import Path

LABEL = 'local.agent-hub.ledger-reader'


def reader_files(home: Path) -> list[Path]:
    app = home / 'Applications/HubLedgerReader.app/Contents'
    binary = app / 'MacOS/HubLedgerReader'
    plist = home / 'Library/LaunchAgents' / (LABEL + '.plist')
    expected = dict(Label=LABEL, ProgramArguments=[str(binary)], ProcessType='Background')
    if plistlib.loads(plist.read_bytes()) != expected:
        raise PermissionError('unexpected reader launch settings')
    return [Path(__file__), binary, app / 'Info.plist', plist]


def prepare(folder: Path, timeout=300) -> str:
    # Called under the daily scheduler lock. Never put evidence or paths in a service request.
    if (folder.resolve() != folder or folder.stat().st_uid != os.getuid()
            or folder.stat().st_mode & 0o077):
        raise PermissionError('unsafe handoff folder')
    request = folder / 'reader.request'
    if request.exists() and time.time() - request.lstat().st_mtime > timeout + 60:
        request.unlink()
    nonce = secrets.token_hex(16)
    reply = folder / ('reply-' + nonce)
    deadline = time.monotonic() + timeout
    with os.fdopen(os.open(request, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'w') as f:
        f.write(nonce)
    try:
        subprocess.run(['/bin/launchctl', 'kickstart', f'gui/{os.getuid()}/{LABEL}'],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=True)
        while not reply.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError('reader timeout')
            time.sleep(.2)
        with os.fdopen(os.open(reply, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
            reply.unlink()
            info = os.fstat(f.fileno())
            if (info.st_uid != os.getuid() or info.st_mode & 0o077 or not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 0 or not 0 < info.st_size <= 1024 * 1024):
                raise PermissionError('invalid reader response')
            data = f.read(1024 * 1024 + 1)
            if data == b'failed' or len(data) != info.st_size:
                raise RuntimeError('reader unavailable')
            return data.decode('utf-8')
    finally:
        request.unlink(missing_ok=True)
        reply.unlink(missing_ok=True)
