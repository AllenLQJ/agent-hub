"""Local Developer ID policy and per-dispatch native CLI snapshots."""
import hashlib
import os
import plistlib
import re
import stat
import subprocess
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

PATH = '/usr/bin:/bin:/usr/sbin:/sbin'
POLICY = {'codex': ('codex', '2DC432GLL2', '0.180.0'), 'agy': ('cli', 'EQHXZ8M8AV', '1.6.6')}
OPTIONS = {
    'codex': '--ephemeral --ignore-user-config --ignore-rules --skip-git-repo-check '
             '--no-subagents --no-read-memories --sandbox --disable --config --json',
    'agy': '--sandbox --no-server --disable-slash-commands --settings --model '
           '--output-format --print --input-format',
}
ENTITLEMENTS = {'com.apple.security.cs.allow-jit', 'com.apple.security.cs.allow-unsigned-executable-memory'}
VERSION = r'(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}'
BUNDLE = 'node_modules/@openai/codex-darwin-arm64/vendor/aarch64-apple-darwin/bin/codex'


class ApprovalChanged(PermissionError):
    pass


class SignatureRejected(ApprovalChanged):
    pass


class IncompatibleCLI(ApprovalChanged):
    pass


class VersionRollback(ApprovalChanged):
    pass


class InvalidWatermark(ApprovalChanged):
    pass


def _identity(path, kind=stat.S_ISREG, *, executable=False, private=False):
    s = path.lstat()
    if (s.st_uid != os.getuid() or not kind(s.st_mode)
            or (not stat.S_ISLNK(s.st_mode) and s.st_mode & (0o077 if private else 0o022))
            or (stat.S_ISREG(s.st_mode) and (s.st_nlink != 1 or s.st_mode & 0o6000))
            or (executable and not s.st_mode & stat.S_IXUSR)):
        raise ApprovalChanged('unsafe local file')
    return s.st_dev, s.st_ino, s.st_size, s.st_mode, s.st_mtime_ns, s.st_ctime_ns


def _parents(home, path):
    _identity(home, stat.S_ISDIR)
    current = home
    for part in path.parent.relative_to(home).parts:
        current /= part
        _identity(current, stat.S_ISDIR)


def _link(entry):
    identity = _identity(entry, stat.S_ISLNK)
    raw = os.readlink(entry)
    target = Path(os.path.abspath(entry.parent / raw))
    if raw not in (str(target), os.path.relpath(target, entry.parent)):
        raise ApprovalChanged('unexpected npm link')
    return target, identity


def _source(home, name):
    if name not in POLICY:
        raise ApprovalChanged('unknown CLI')
    entry = home / '.local/bin' / name
    _parents(home, entry)
    chain = ()
    if name == 'codex' and entry.is_symlink():
        target, link = _link(entry)
        node = rf'\.local/opt/node-v{VERSION}-darwin-arm64/'
        script = 'lib/node_modules/@openai/codex/bin/codex.js'
        relative = target.relative_to(home).as_posix()
        chain = (link, target)
        if re.fullmatch(node + 'bin/codex', relative):
            # npm's own bin link must stay in this exact Node installation.
            _parents(home, target)
            expected = target.parents[1] / script
            target, link = _link(target)
            if target != expected:
                raise ApprovalChanged('unexpected npm package')
            chain += (link, target)
        elif not re.fullmatch(node + re.escape(script), relative):
            raise ApprovalChanged('unexpected npm link')
        _parents(home, target)
        chain += (_identity(target),)
        entry = target.parents[1] / BUNDLE
        _parents(home, entry)
    return entry, chain, _identity(entry, executable=True)


def _isolated(argv):
    with tempfile.TemporaryDirectory() as cwd:
        return subprocess.run(argv, cwd=cwd, env={'HOME': cwd, 'TMPDIR': cwd, 'PATH': PATH},
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=True)


def _signature(name, path):
    identifier, team, _ = POLICY[name]
    requirement = (f'identifier "{identifier}" and anchor apple generic and '
                   'certificate 1[field.1.2.840.113635.100.6.2.6] and '
                   'certificate leaf[field.1.2.840.113635.100.6.1.13] and '
                   f'certificate leaf[subject.OU] = "{team}"')
    try:
        with path.open('rb') as binary:
            if binary.read(4) not in (bytes.fromhex('cffaedfe'), bytes.fromhex('cafebabe'),
                                      bytes.fromhex('cafebabf')):
                raise SignatureRejected()
        _isolated(['/usr/bin/codesign', '--verify', '--strict', '--all-architectures',
                   '-R=' + requirement, str(path)])
        result = _isolated(['/usr/bin/codesign', '--display', '--entitlements', '-', '--xml',
                            '--verbose=3', str(path)])
        flags = re.findall(rb'^CodeDirectory [^\n]*?\bflags=(\S+)', result.stderr, re.M)
        rights = plistlib.loads(result.stdout) if result.stdout else {}
        if (flags != [b'0x10000(runtime)'] or not isinstance(rights, dict)
                or rights.keys() - (ENTITLEMENTS if name == 'codex' else set())
                or any(value is not True for value in rights.values())):
            raise SignatureRejected()
    except Exception:
        raise SignatureRejected() from None


def _number(value):
    return tuple(map(int, value.split('.')))


def _compatible(name, path, guard):
    try:
        guard()
        version = _isolated([str(path), '--version']).stdout.decode().strip()
        prefix = 'codex-cli ' if name == 'codex' else ''
        if not re.fullmatch(prefix + VERSION, version):
            raise IncompatibleCLI()
        version = version.removeprefix(prefix)
        if _number(version) < _number(POLICY[name][2]):
            raise VersionRollback()
        guard()
        if name == 'codex':
            help_text = _isolated([str(path), 'exec', '--help']).stdout.decode()
        else:
            help_text = _isolated([str(path), '--help']).stderr.decode()
            if help_text.splitlines()[:1] != ['Usage of agy:']:
                raise IncompatibleCLI()
        # Match declared long options, not mentions in warnings or prose.
        parts = re.split(r'(?m)^[ \t]*(?:-\w,[ \t]+)?(--[\w-]+)(?=[ \t=]|$)', help_text)
        declared = dict(zip(parts[1::2], parts[2::2]))
        values = ({'--sandbox': 'read-only'} if name == 'codex' else
                  {'--input-format': 'stream-json', '--output-format': 'stream-json'})
        if (not set(OPTIONS[name].split()).issubset(declared)
                or any(not re.search(r'(?<![\w.-])' + value + r'(?![\w.-])', declared[key])
                       for key, value in values.items())):
            raise IncompatibleCLI()
        return version
    except ApprovalChanged:
        raise
    except (OSError, subprocess.SubprocessError, ValueError):
        raise IncompatibleCLI() from None


class TrustedCLI:
    def __init__(self, home):
        self.home = home
        self.root = home / '.agent-hub/automation'
        self.stack = None
        self.directory = None
        self.snapshots = {}
        self.require_watermark = False

    @contextmanager
    def session(self):
        if self.stack is not None:
            yield
            return
        with ExitStack() as stack:
            self.stack = stack
            try:
                yield
            finally:
                self.stack = None
                self.snapshots.clear()
                self.directory = None
                self.require_watermark = False

    def _check(self, name, source, identity):
        _identity(self.directory, stat.S_ISDIR, private=True)
        if (_source(self.home, name) != source
                or _identity(self.directory / name, executable=True, private=True) != identity):
            raise ApprovalChanged('CLI replaced')

    def _guard(self):
        for name, (source, identity, _) in self.snapshots.items():
            self._check(name, source, identity)

    def _snapshot(self, name):
        source = _source(self.home, name)
        if self.directory is None:
            self.directory = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        path = self.directory / name
        if path.is_symlink() or path.exists():
            raise ApprovalChanged('snapshot destination occupied')
        # On APFS this creates an independent copy-on-write inode. Never run
        # the installation in place or resolve a link inside the snapshot.
        try:
            _isolated(['/bin/cp', '-cP', str(source[0]), str(path)])
        except subprocess.SubprocessError:
            raise ApprovalChanged('cannot snapshot CLI') from None
        cloned = _identity(path, executable=True)
        if cloned[:2] == source[2][:2] or cloned[2] != source[2][2]:
            raise ApprovalChanged('invalid CLI snapshot')
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
            info = os.fstat(file.fileno())
            if (info.st_dev, info.st_ino) != cloned[:2]:
                raise ApprovalChanged('CLI snapshot replaced')
            os.fchmod(file.fileno(), 0o500)
        identity = _identity(path, executable=True, private=True)

        def guard():
            self._check(name, source, identity)

        guard()
        _signature(name, path)
        version = _compatible(name, path, guard)
        return source, identity, version

    def verify(self, names=(), *, advance=False, required=False):
        try:
            with self.session():
                for name in names:
                    if name not in self.snapshots:
                        self.snapshots[name] = self._snapshot(name)
                self._guard()
                versions = {key: item[2] for key, item in self.snapshots.items()}
                if not versions:
                    raise ApprovalChanged('no verified CLI')
                # Nested model and bridge calls inherit the scheduler's guard.
                self.require_watermark |= required
                self._watermark(versions, advance, self.require_watermark)
                return versions
        except ApprovalChanged:
            raise
        except (OSError, ValueError):
            raise ApprovalChanged('CLI unavailable') from None

    def _watermark(self, versions, advance, required):
        # Both schedulers lock the same directory inode across read/compare/replace.
        import fcntl

        path = self.root / 'cli-versions'
        if advance:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            _parents(self.home, path)
            _identity(self.root, stat.S_ISDIR, private=True)
        except FileNotFoundError:
            if required or advance:
                raise InvalidWatermark() from None
            return
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if advance else fcntl.LOCK_SH)
            floors = {key: policy[2] for key, policy in POLICY.items()}
            try:
                info = _identity(path, private=True)
            except FileNotFoundError:
                if required:
                    raise InvalidWatermark() from None
                previous = None
            else:
                if info[2] > 160:
                    raise InvalidWatermark()
                previous = path.read_bytes()
                match = re.fullmatch(rf'({VERSION}) ({VERSION}) ([a-f0-9]{{64}})\n'.encode(), previous)
                if not match or hashlib.sha256(previous.rsplit(b' ', 1)[0]).hexdigest().encode() != match[3]:
                    raise InvalidWatermark()
                floors.update(codex=match[1].decode(), agy=match[2].decode())
            if any(_number(versions.get(k, v)) < _number(v) or _number(v) < _number(POLICY[k][2])
                   for k, v in floors.items()):
                raise VersionRollback()
            if advance:
                self._guard()
                floors.update(versions)
                data = f"{floors['codex']} {floors['agy']}".encode()
                data += b' ' + hashlib.sha256(data).hexdigest().encode() + b'\n'
                if data != previous:
                    with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as out:
                        out.write(data)
                        out.flush()
                        os.fsync(out.fileno())
                    os.replace(out.name, path)
        finally:
            os.close(fd)
