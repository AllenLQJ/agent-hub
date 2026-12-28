"""Build private local resources without checking service code or user data into Hub."""
import hashlib
import json
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile

from agent_hub.local_reader import LABEL


def build(home):
    app = home / 'Applications/HubLedgerReader.app'
    if os.path.lexists(app):
        raise FileExistsError('review the existing bundle before upgrading')
    with tempfile.TemporaryDirectory(dir=app.parent) as tmp:
        root = Path(tmp)
        src = root / app.name / 'Contents'
        tools = src / 'Resources/tools'
        tools.mkdir(parents=True)
        binary = src / 'MacOS/HubLedgerReader'
        binary.parent.mkdir()
        pins = {}
        for name in ['fee_service', 'fee_match', 'fee_signals', 'fee_mail', 'fee_review', 'personal_fees']:
            file = home / 'kb/tools' / (name+'.py')
            if file.resolve() != file or not file.is_file() or file.stat().st_mode & 0o022:
                raise PermissionError('check local module permissions')
            data = file.read_bytes()
            pins[file.name] = hashlib.sha256(data).hexdigest()
            (tools / file.name).write_bytes(data)
        info = dict(CFBundleName='HubLedgerReader', CFBundleExecutable=binary.name,
                    CFBundleIdentifier=LABEL, CFBundleVersion='1', CFBundleShortVersionString='1.0',
                    CFBundlePackageType='APPL', LSUIElement=True,
                    NSAppDataUsageDescription='仅核对已在本机同步的信用卡日报。')
        (src/'Info.plist').write_bytes(plistlib.dumps(info))
        swift = root/'main.swift'
        source = Path(__file__).with_name('HubLedgerReader.swift').read_text(encoding='utf-8')
        swift.write_text('let trustedHashes: [String:String] = ['+json.dumps(pins)[1:-1]+']\n'+source,
                         encoding='utf-8')
        subprocess.run(['/usr/bin/swiftc', str(swift), '-o', str(binary)], check=True)
        subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', str(src.parent)], check=True)
        subprocess.run(['/usr/bin/codesign', '--verify', '--strict', str(src.parent)], check=True)
        src.parent.rename(app)
    return app


if __name__ == '__main__':
    os.umask(0o077)
    print(build(Path.home()))
