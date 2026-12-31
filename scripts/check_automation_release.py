"""Read-only comparison of a private automation release against two trusted inputs."""
import argparse
import ast
import hashlib
import os
from pathlib import Path
import plistlib
import re
import stat
import sys
import warnings

REQUIRED = {'automation.py', 'automation_runtime.py', 'automation_view.py'}
OPTIONAL = {'automation_alerts.py', 'automation_health.py'}
FIXED = {'__init__.py', 'local_reader.py', 'automation_cli.py', 'calendar_rules.py',
         'review_batch.py', 'client.py', 'processes.py'}
LABEL = 'local.agent-hub.ledger-reader'
UNSAFE = '路径、类型、链接或权限不安全'
READER = '读取器实现或启动约定不匹配'


class Rejected(Exception):
    pass


def require(condition, reason=UNSAFE):
    if not condition:
        raise Rejected(reason)


def directory(path):
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and not info.st_mode & 0o022)
    return stat.S_IMODE(info.st_mode)


def root(raw):
    path = Path(raw)
    require(path.is_absolute() and path != Path('/') and str(path) == raw
            and '..' not in path.parts and not raw.startswith('//'))
    for parent in reversed(path.parents):
        info = parent.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid in (0, os.getuid())
                and (not info.st_mode & 0o022 or
                     (info.st_uid == 0 and info.st_mode & stat.S_ISVTX)))
    directory(path)
    return path


def regular(path, *, executable=False):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_size <= 64 * 1024 * 1024 and info.st_uid == os.getuid()
            and info.st_nlink == 1 and not info.st_mode & 0o6022
            and (not executable or info.st_mode & stat.S_IXUSR))
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        require(os.path.samestat(os.fstat(stream.fileno()), info))
        data = stream.read(info.st_size + 1)
        after = os.fstat(stream.fileno())
        require(len(data) == info.st_size and after.st_ctime_ns == info.st_ctime_ns)
    return stat.S_IMODE(info.st_mode), data


def inventory(base):
    require(directory(base) == 0o700)
    require({p.name for p in base.iterdir()} == {'agent_hub'}, '发布根目录清单异常')
    package = base / 'agent_hub'
    entries = {}
    pending = [package]
    while pending:
        folder = pending.pop()
        entries[str(folder.relative_to(package))] = (directory(folder), None)
        for path in folder.iterdir():
            key = str(path.relative_to(package))
            require(not path.name.lower().startswith('dashboard'), '发布包包含看板')
            if stat.S_ISDIR(path.lstat().st_mode):
                require(re.fullmatch(r'[a-zA-Z_]\w*', path.name, re.ASCII)
                        and path.name.lower() not in {'docs', '__pycache__', 'config', 'state'})
                pending.append(path)
            else:
                require(re.fullmatch(r'[a-zA-Z_]\w*\.py', path.name, re.ASCII),
                        '发布包包含非 Python 源文件')
                entries[key] = regular(path)
    return entries


# Match the complete known validation function, including the comparison and
# fingerprint inputs. Never import a module or evaluate an expression from disk.
CONTRACT = """
def reader_files(home: Path) -> list[Path]:
    app = home / 'Applications/HubLedgerReader.app/Contents'
    binary = app / 'MacOS/HubLedgerReader'
    plist = home / 'Library/LaunchAgents' / (LABEL + '.plist')
    expected = dict(Label=LABEL, ProgramArguments=[str(binary)], ProcessType='Background')
    if plistlib.loads(plist.read_bytes()) != expected:
        raise PermissionError('unexpected reader launch settings')
    return [Path(__file__), binary, app / 'Info.plist', plist]
"""


class UniqueDict(dict):
    def __setitem__(self, key, value):
        require(key not in self, READER)
        super().__setitem__(key, value)


def check_reader(home, reader):
    app = home / 'Applications/HubLedgerReader.app/Contents'
    binary = app / 'MacOS/HubLedgerReader'
    plist = home / 'Library/LaunchAgents' / (LABEL + '.plist')
    for path in (binary, plist):
        for parent in reversed(path.relative_to(home).parents):
            directory(home / parent)
    program = regular(binary, executable=True)[1]
    info = regular(app / 'Info.plist')[1]
    settings = regular(plist)[1]
    bundle = plistlib.loads(info, dict_type=UniqueDict)
    require(program and bundle.get('CFBundleExecutable') == binary.name
            and bundle.get('CFBundleIdentifier') == LABEL, READER)
    launch = plistlib.loads(settings, dict_type=UniqueDict)
    contract = CONTRACT
    if launch == dict(Label=LABEL, ProgramArguments=[str(binary), '--read'], ProcessType='Background'):
        contract = contract.replace('[str(binary)]', "[str(binary), '--read']")
    else:
        require(launch == dict(Label=LABEL, ProgramArguments=[str(binary)], ProcessType='Background'),
                READER)
    with warnings.catch_warnings():
        warnings.simplefilter('error')
        tree = ast.parse(reader.decode('utf-8'))
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name == 'reader_files']
    labels = [node for node in tree.body if isinstance(node, ast.Assign)
              and any(isinstance(t, ast.Name) and t.id == 'LABEL' for t in node.targets)]
    require(len(functions) == len(labels) == 1
            and ast.dump(labels[0]) == ast.dump(ast.parse(f'LABEL = {LABEL!r}').body[0])
            and ast.dump(functions[0]) == ast.dump(ast.parse(contract).body[0]), READER)
    return ' '.join(hashlib.sha256(data).hexdigest() for data in (reader, program, info, settings))


def check(args):
    old, new, src, home = map(root, (args.installed, args.candidate, args.source, args.home))
    for a, b in ((old, new), (old, src), (new, src)):
        require(not a.is_relative_to(b) and not b.is_relative_to(a))
    expected = inventory(old)
    require(FIXED | REQUIRED <= expected.keys(), '已安装包缺少核心模块')
    source = src / 'agent_hub'
    directory(source)
    names = os.listdir(source)
    candidate = inventory(new)
    for name in sorted(REQUIRED | OPTIONAL):
        if name not in names:
            require(name in OPTIONAL and name not in expected, '审核源缺少必需或已安装模块')
            continue
        _, data = regular(source / name)
        require(data, '审核模块为空')
        if name not in expected:
            require(name in candidate and candidate[name][0] in (0o600, 0o644),
                    '新增模块缺失或权限异常')
            expected[name] = candidate[name]
        expected[name] = (expected[name][0], data)
    require(candidate.keys() == expected.keys(), '候选清单有遗漏或额外文件')
    for key, entry in expected.items():
        require(candidate[key] == entry, '审核模块内容或权限不符' if key in REQUIRED | OPTIONAL
                else '原有组件内容或权限发生变化')
    return check_reader(home, expected['local_reader.py'][1])


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, '参数错误，请查看 --help\n')


def main():
    parser = Parser(allow_abbrev=False, description=__doc__)
    for name in ('installed', 'candidate', 'source', 'home'):
        parser.add_argument('--' + name, required=True, metavar='ABSOLUTE_DIR')
    args = parser.parse_args()
    try:
        receipt = check(args)
    except Rejected as error:
        print('拒绝发布：', error, file=sys.stderr)
        return 1
    except Exception:
        # Parser errors and OS exceptions can contain private data or paths.
        print('拒绝发布：文件缺失、不可读或格式异常', file=sys.stderr)
        return 1
    print('一致性通过，仍须核对原授权。读取器 SHA-256（模块、程序、Info、启动项）', receipt)
    return 0


if __name__ == '__main__':
    sys.exit(main())
