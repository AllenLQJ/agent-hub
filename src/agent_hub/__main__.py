import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

TOOLS = ('list_nodes', 'transfer_artifact', 'list_agents', 'create_work_item', 'submit_task', 'get_task',
         'get_events', 'wait_for_task', 'get_result', 'continue_task', 'resume_task', 'cancel_task',
         'verify_task', 'get_work_item', 'get_work_item_summary', 'get_batch_report', 'record_verification',
         'claim_controller', 'switch_executor', 'record_external_verification',
         'record_activity', 'link_task', 'reconcile_task')


def open_dashboard(client, controller=None, history=False, print_url=False):
    import webbrowser
    from urllib.error import HTTPError
    from urllib.parse import urlsplit
    from .models import HubError
    try:
        client.ensure()
        result = client.request('/dashboard/ticket', {})
    except HTTPError as error:
        code = 'DASHBOARD_ASSETS_MISSING' if error.code == 503 else 'DASHBOARD_UNAVAILABLE'
        error.close()
        raise HubError(code, '看板不可用，请检查安装包静态资源及后台服务版本') from None
    except (OSError, ValueError):
        raise HubError('DASHBOARD_UNAVAILABLE', '无法连接本地看板服务') from None
    try:
        url = result['url']
        parsed = urlsplit(url)
        if (parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or not parsed.port
                or parsed.username or parsed.password or parsed.path != '/dashboard/'
                or parsed.query or not parsed.fragment.startswith('ticket=')):
            raise ValueError()
    except (ValueError, TypeError, KeyError):
        raise HubError('DASHBOARD_UNAVAILABLE', '看板启动响应无效') from None
    if not history:
        # Default view: the live page, optionally scoped to one controller label.
        from urllib.parse import urlencode
        query = urlencode({'controller': controller}) if controller else ''
        url = url.replace('/dashboard/#', '/dashboard/live.html' + ('?' + query if query else '') + '#', 1)
    if print_url:
        return {'url': url, 'expires_in_seconds': 60}
    try:
        opened = webbrowser.open(url, new=2)
    except (OSError, webbrowser.Error):
        opened = False
    if not opened:
        raise HubError('BROWSER_UNAVAILABLE', '无法打开默认浏览器，请配置浏览器后重新运行 agent-hub dashboard')
    return {'opened': True}


def status(client):
    """Executors plus, for a local daemon, which code it runs next to the checkout."""
    from .client import Client
    agents = client.call('list_agents', {'verbose': True})
    if not isinstance(client, Client):
        return agents
    from .build_info import compare
    health = client.request('/health')
    # A daemon older than build reporting has no `build`: it cannot match the checkout.
    return {'hub': compare(daemon=health.get('build') or {}), 'agents': agents}


def _score_bench_stdin():
    from .bench.replay import MAX_INPUT_BYTES, score_bench_bytes
    try:
        if sys.stdin is None:
            raise ValueError
        buf = getattr(sys.stdin, 'buffer', None)
        if buf is not None:
            raw = buf.read(MAX_INPUT_BYTES + 1)
        else:
            raw = sys.stdin.read(MAX_INPUT_BYTES + 1).encode('utf-8')
        return score_bench_bytes(raw)
    except (ValueError, RecursionError, OSError, OverflowError):
        print('bench 输入无法处理', file=sys.stderr)
        raise SystemExit(2) from None


class _StrictBenchParser(argparse.ArgumentParser):
    """Require exact --bench-stdin without disabling abbreviation for existing flags."""

    def _get_option_tuples(self, option_string):
        tuples = super()._get_option_tuples(option_string)
        if option_string.split('=', 1)[0] != '--bench-stdin':
            return [t for t in tuples if '--bench-stdin' not in t[0].option_strings]
        return tuples


def local_inspection(command, argv):
    """Local read-only helpers never start or contact a daemon."""
    from .config import data_dir
    parser = _StrictBenchParser(prog='agent-hub ' + command)
    parser.add_argument('--data-dir', type=Path, default=data_dir())
    parser.add_argument('--arguments', default='{}', help='JSON 参数，- 从 stdin 读取')
    if command == 'efficiency':
        parser.add_argument('--bench-stdin', action='store_true',
                            help='从 stdin 读取离线基准原始答卷 JSON，在本机重评分后附为 synthetic_bench（错题/漏卷仍退出 0，非法输入退出 2）')
    args = parser.parse_args(argv)
    bench_stdin = getattr(args, 'bench_stdin', False)
    if bench_stdin and args.arguments == '-':
        parser.error('--bench-stdin 不能与 --arguments - 同时使用')
    try:
        arguments = json.loads(sys.stdin.read() if args.arguments == '-' else args.arguments)
        if not isinstance(arguments, dict):
            raise ValueError()
    except ValueError:
        parser.error('--arguments 需要 JSON 对象')
    bench_summary = _score_bench_stdin() if bench_stdin else None
    import sqlite3
    from contextlib import closing
    from . import efficiency, preflight
    from .models import HubError
    path = args.data_dir.resolve() / 'tasks.db'
    try:
        if not path.exists() and command == 'preflight':
            result = preflight.check(None, arguments)
        else:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
                db.row_factory = sqlite3.Row
                db.execute('BEGIN')
                result = (preflight.check if command == 'preflight' else efficiency.report)(db, arguments)
    except HubError as error:
        parser.error(str(error))
    except (sqlite3.Error, ValueError, TypeError, OSError):
        parser.error('任务库或输入不可读，未完成核对')
    if bench_summary is not None:
        result['synthetic_bench'] = bench_summary
    print(json.dumps(result, ensure_ascii=False))


def main():
    if sys.argv[1:2] in (['preflight'], ['efficiency']):
        return local_inspection(sys.argv[1], sys.argv[2:])
    if sys.argv[1:2] == ['deliver']:
        from .deliver import main as deliver
        raise SystemExit(deliver(sys.argv[2:]))
    if sys.argv[1:2] == ['bench']:
        from .bench import main as bench_main
        raise SystemExit(bench_main(sys.argv[2:]))
    parser = _StrictBenchParser(description='Local Agent Hub')
    parser.add_argument('command', choices=['mcp', 'daemon', 'status', 'stop', 'restart', 'rpc', 'show', 'handoff', 'report', 'plugins', 'check-config', 'dashboard', 'prune', 'clear-quarantine', 'wait', 'wait-quota', 'deliver'],
                        help='deliver：批次条目的沙箱验收、送审与合入，用法见 agent-hub deliver -h')
    parser.add_argument('tool', nargs='*', metavar='TARGET',
                        help='rpc 工具名；handoff/report 的工作项 ID；show/clear-quarantine 的目标；wait 的一个或多个 task_id，wait-quota 的一个或多个执行器或额度池（空格或逗号分隔）')
    parser.add_argument('--json', action='store_true', help='handoff / report：输出本机工作项的结构化 JSON')
    parser.add_argument('--bench-stdin', action='store_true',
                        help='report：从 stdin 读取离线基准原始答卷 JSON，在本机重评分后附为 synthetic_bench（--json）或 [合成演练非实绩]（人读）；错题/漏卷仍退出 0，非法输入退出 2')
    parser.add_argument('--arguments', default='{}', help='rpc 参数 JSON 对象；用 - 从 stdin 读取')
    parser.add_argument('--data-dir')
    parser.add_argument('--older-than', type=int, metavar='DAYS', help='prune：只处理最后活动早于 DAYS 天的已结束任务组')
    parser.add_argument('--apply', action='store_true', help='prune / clear-quarantine：真正执行；默认只列出将处理的内容')
    parser.add_argument('--reason', default='operator verified', help='clear-quarantine：写入审计事件的原因')
    parser.add_argument('--controller', help='dashboard：只看此主控标签派发的任务（默认取当前目录名）')
    parser.add_argument('--history', action='store_true', help='dashboard：打开历史任务链视图而不是实时视图')
    parser.add_argument('--print-url', action='store_true', help='dashboard：只输出一次性登录地址（60 秒内有效），不打开浏览器')
    parser.add_argument('--orca', action='store_true', help='dashboard：在当前 Orca 工作区的浏览器面板打开或复用实时看板')
    parser.add_argument('--drain', action='store_true',
                        help='stop：先排空（不再派发新任务，等在途任务与验收结束）再退出；超时则保持运行')
    parser.add_argument('--timeout', type=int, default=3600, metavar='SECONDS',
                        help='wait：最长等待秒数（1–86400）；等待一个或多个 task_id；退出码 0=done（全部终态），3=needs_user（任一需人工介入），2=timeout（超时），多任务取最需要关注的状态（needs_user > timeout > done）。wait-quota：最长等待秒数；任一目标可派发即返回；退出码 0=ready（可派发），2=timeout（超时），4=unreadable（持续约 15 分钟读不到额度，或未启用额度检查）。stop --drain / restart：排空最长等待秒数')
    parser.add_argument('--vacuum', action='store_true', help='prune --apply：删除后压缩数据库文件')
    parser.add_argument('--ssh-host', help='已有 SSH 主机别名；调用目标机 Hub')
    parser.add_argument('--remote-python', help='目标机虚拟环境 Python 绝对路径')
    parser.add_argument('--remote-data-dir', help='目标机 Hub 私有数据目录绝对路径')
    parser.add_argument('--remote-platform', choices=['posix', 'darwin', 'linux', 'windows'])
    parser.add_argument('--remote-shell', choices=['posix', 'cmd', 'powershell'])
    parser.epilog = '本机只读检查：preflight 查重，efficiency 比较耗时，bench 离线合成题库。分别用 -h 查看。'
    args = parser.parse_args()
    if args.command in {'rpc', 'show', 'handoff', 'report', 'clear-quarantine'} and len(args.tool) > 1:
        parser.error(f'{args.command} 只接受一个目标参数')
    target = args.tool[0] if args.tool else None
    wait_ids = list(dict.fromkeys(part for arg in args.tool for part in arg.split(',') if part)) if args.command in {'wait', 'wait-quota'} else []
    if args.command == 'rpc' and not target:
        parser.error('rpc 需要工具名称')
    if args.command == 'rpc' and target not in TOOLS:
        parser.error('未知 RPC 工具')
    if args.command == 'show' and not target:
        parser.error('show 需要 task_id')
    if args.command in {'handoff', 'report'} and not target:
        parser.error(f'{args.command} 需要 work_item_id')
    if args.json and args.command not in {'handoff', 'report'}:
        parser.error('--json 只用于 handoff / report')
    if args.bench_stdin and args.command != 'report':
        parser.error('--bench-stdin 只用于 report / efficiency')
    if args.bench_stdin and args.arguments == '-':
        parser.error('--bench-stdin 不能与 --arguments - 同时使用')
    if args.command == 'prune' and args.older_than is None:
        parser.error('prune 需要 --older-than 天数')
    if args.command != 'dashboard' and (args.controller is not None or args.history or args.print_url or args.orca):
        parser.error('--controller/--history/--print-url/--orca 只用于 dashboard')
    if args.orca and (args.history or args.print_url or args.ssh_host):
        parser.error('--orca 不能与 --history/--print-url/--ssh-host 同用')
    if args.command == 'wait' and not wait_ids:
        parser.error('wait 需要至少一个 task_id（空格或逗号分隔）')
    if args.command == 'wait-quota' and not wait_ids:
        parser.error('wait-quota 需要至少一个执行器名或额度池 ID（空格或逗号分隔）')
    if not 1 <= args.timeout <= 86400:
        parser.error('--timeout 须为 1–86400 秒')
    if args.command == 'clear-quarantine' and not target:
        parser.error('clear-quarantine 需要 task_id 或工作区路径')
    if args.command != 'prune' and (args.older_than is not None or args.vacuum):
        parser.error('--older-than/--vacuum 只用于 prune')
    if args.apply and args.command not in {'prune', 'clear-quarantine'}:
        parser.error('--apply 只用于 prune / clear-quarantine')
    if args.vacuum and not args.apply:
        parser.error('--vacuum 需要 --apply')
    if args.command not in {'rpc', 'show', 'handoff', 'report', 'clear-quarantine', 'wait', 'wait-quota'} and args.tool:
        parser.error('只有 rpc 接受工具名称')
    if args.ssh_host and (args.command not in {'mcp', 'status', 'rpc', 'show', 'wait'} or not args.remote_python or not args.remote_data_dir):
        parser.error('SSH 仅支持 mcp/status/rpc/show/wait，需 remote-python 和 remote-data-dir')
    if not args.ssh_host and (args.remote_python or args.remote_data_dir or args.remote_platform or args.remote_shell):
        parser.error('远端路径需要 ssh-host')
    try:
        arguments = json.loads(sys.stdin.read() if args.arguments == '-' else args.arguments)
        if not isinstance(arguments, dict):
            raise ValueError()
    except ValueError:
        parser.error('--arguments 需要 JSON 对象')
    if args.data_dir: os.environ['AGENT_HUB_DATA_DIR'] = args.data_dir
    if args.command == 'handoff' and args.json and arguments:
        parser.error('handoff --json 只输出原始交接记录，核对本次观测请去掉 --json')
    from .config import data_dir
    if args.command == 'prune':
        from .models import HubError
        from .prune import run as prune
        try:
            result = prune(data_dir(), args.older_than, apply_changes=args.apply, compact=args.vacuum)
        except HubError as error:
            print(json.dumps({'error': error.payload()}, ensure_ascii=False))
            raise SystemExit(1) from None
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.command == 'clear-quarantine':
        from .models import HubError
        from .quarantine import clear
        from .store import Store
        root = data_dir()
        store = Store(root / 'tasks.db')
        try:
            result = clear(store, root, target, args.reason, apply_changes=args.apply)
        except HubError as error:
            print(json.dumps({'error': error.payload()}, ensure_ascii=False))
            raise SystemExit(1) from None
        finally:
            store.close()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.command in {'plugins', 'check-config'}:
        from .models import HubError
        from .plugins import installed_plugins
        from .config import adapters, scheduler_options, verification_options, artifact_transfer_options, ref_integrity_options, daemon_options, orca_options
        try:
            if args.command == 'plugins':
                result = {'plugins': installed_plugins()}
            else:
                root = data_dir()
                scheduler_options(root); verification_options(root); artifact_transfer_options(root); ref_integrity_options(root); daemon_options(root); orca_options(root)
                result = {'agents': {name: adapter.diagnose() for name, adapter in adapters(root).items()}}
        except HubError as error:
            print(json.dumps({'error': error.payload()}, ensure_ascii=False))
            raise SystemExit(1) from None
        except (ValueError, TypeError, KeyError, OSError) as error:
            print(json.dumps({'error': {'code': 'INVALID_CONFIG', 'message': type(error).__name__}}, ensure_ascii=False))
            raise SystemExit(1) from None
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == 'daemon':
        root = data_dir()
        from .config import private_dir
        private_dir(root)
        log = (root / 'daemon.log').open('a', encoding='utf-8', buffering=1)
        sys.stdout = sys.stderr = log
        from .daemon import configure_logging, run
        configure_logging(log)
        import faulthandler
        faulthandler.enable(log)  # native crashes (e.g. in sqlite3) still leave a traceback
        run(root)
    elif args.command == 'mcp':
        from .mcp_server import run
        if args.ssh_host:
            from .ssh_client import SshClient
            from .models import HubError, redact
            try:
                connection = SshClient(args.ssh_host, args.remote_python, args.remote_data_dir,
                                       platform=args.remote_platform or 'posix', shell=args.remote_shell)
            except HubError as error:
                # stdout belongs to the MCP framing protocol, not CLI JSON.
                print(json.dumps({'error': {'code': error.code, 'message': redact(str(error))}},
                                 ensure_ascii=False), file=sys.stderr)
                raise SystemExit(1) from None
            run(connection)
        else:
            run()
    else:
        bench_summary = _score_bench_stdin() if (args.command == 'report' and args.bench_stdin) else None
        from .client import Client
        from .models import HubError, redact
        try:
            if args.ssh_host:
                from .ssh_client import SshClient
                client = SshClient(args.ssh_host, args.remote_python, args.remote_data_dir,
                                   platform=args.remote_platform or 'posix', shell=args.remote_shell)
            else:
                client = Client()
            if args.command == 'handoff' and arguments:
                from .work_item_summary import check_observations
                print(check_observations(client, target, arguments))
                return
            if args.command == 'wait':
                from .client import wait_for_tasks
                outcome, tasks = wait_for_tasks(client, wait_ids, args.timeout)
                print(json.dumps({'outcome': outcome, 'tasks': tasks}, ensure_ascii=False, indent=2))
                raise SystemExit({'done': 0, 'needs_user': 3, 'timeout': 2}[outcome])
            if args.command == 'wait-quota':
                from .client import wait_for_quota
                outcome, quotas = wait_for_quota(client, wait_ids, args.timeout)
                print(json.dumps({'outcome': outcome, 'quota': quotas}, ensure_ascii=False, indent=2))
                raise SystemExit({'ready': 0, 'timeout': 2, 'unreadable': 4}[outcome])
            if args.command == 'dashboard':
                from .orca_board import default_controller
                label = args.controller if args.controller is not None else default_controller(Path.cwd())
                if label and not re.fullmatch(r'[A-Za-z0-9._-]{1,64}', label):
                    parser.error('--controller 须为 1–64 位字母、数字、点、下划线或连字符')
                if args.orca:
                    from .orca_board import OrcaBoardError, ensure_board
                    try:
                        print(json.dumps(ensure_board(client, Path.cwd(), label or None), ensure_ascii=False))
                    except (OrcaBoardError, OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
                        print(json.dumps({'error': {'code': 'ORCA_BOARD_FAILED', 'message': str(error)[:300]}},
                                         ensure_ascii=False))
                        raise SystemExit(1) from None
                    return
            if args.command == 'handoff':
                from .work_item_summary import read_handoff, render_handoff
                print(json.dumps(read_handoff(client, target), ensure_ascii=False, indent=2)
                      if args.json else render_handoff(client, target))
                return
            if args.command == 'report':
                from .batch_report import render_report
                report = client.call('get_batch_report', {'work_item_id': target})
                if bench_summary is not None:
                    if args.json:
                        print(json.dumps(dict(report, synthetic_bench=bench_summary), ensure_ascii=False, indent=2))
                    else:
                        from .bench.replay import render_bench_summary
                        print(render_report(report) + '\n\n' + render_bench_summary(bench_summary))
                else:
                    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else render_report(report))
                return
            result = (open_dashboard(client, label or None, args.history, args.print_url) if args.command == 'dashboard' else
                      client.stop(drain=args.drain, timeout_seconds=args.timeout) if args.command == 'stop' else
                      client.restart(args.timeout) if args.command == 'restart' else
                      client.call(target, arguments) if args.command == 'rpc' else
                      client.call('get_work_item', {'task_id': target}) if args.command == 'show' else status(client))
        except HubError as error:
            print(json.dumps({'error': error.payload()}, ensure_ascii=False))
            raise SystemExit(1) from None
        if args.command == 'show':
            from .verification import render
            print(render(result))
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))

if __name__ == '__main__': main()
