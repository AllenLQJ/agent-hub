# 自动化运行包发布前核对

主控先在独立、干净的检出中人工核实审核提交完整 SHA、差异与测试结果。使用该提交的脚本和 `src`。另核实 OLD 是当前 launcher 实际使用且已核准的原件，设备文件有原授权指纹可供比对。缺少可信原件或指纹就停止。禁止拿仓库整包充当 OLD。

在可信目录用隔离解释器运行，四个参数均为无链接的规范绝对路径。示例仅用合成位置。

```sh
python3 -IB scripts/check_automation_release.py \
  --installed /synthetic/releases/OLD \
  --candidate /synthetic/releases/NEW \
  --source /synthetic/repo/src \
  --home /synthetic/home
```

- OLD 和 NEW 必须是独立的本人私有目录（0700），根下只有 `agent_hub/`。从 OLD 复制保留原模式和全部 Python 模块，包括本机读取器、CLI 信任策略、日历、复核及适配代码。随原包提供的 dashboard*.py 只能原样保留。不要引入额外看板模块、静态资源、文档、配置、状态、缓存、Git 元数据或链接。单文件上限 64 MiB。检查期间保持目录静止。
- 仅顶层 `automation.py`、`automation_runtime.py`、`automation_view.py` 和 `automation_alerts.py`、`automation_health.py` 取审核源原始字节。前三项须原已安装。新增项模式用 0600 或 0644。五个模块任一缺失都停止。
- 检查固定应用的程序、Info 标识和入口，以及 `Library/LaunchAgents/local.agent-hub.ledger-reader.plist`。仅接受原 Label、Background 和精确参数数组。首项是该 home 下 `Applications/HubLedgerReader.app/Contents/MacOS/HubLedgerReader` 的绝对路径。本机第二项为 `--read`，旧版只有首项。两者必须匹配原件中已知的 `reader_files()` 结构。未知实现须另审，不能为通过检查改设备参数。
- 退出 1 表示拒绝，2 表示参数错误。修正候选或输入后可安全重跑。脚本不执行被检程序、不读授权状态、不写回执、不操作 launchd。退出 0 后在本机逐一比对四个 SHA-256 与之前核准时的组件清单，或用原入口检查完整授权指纹，核对原路径，保留审核 SHA、版本对、结果与核对结论作为私有回执。任何变化都要重新检查。脚本无法证明原件来源、签名、系统授权或运行中服务的实际参数，也无法抵御同账户并发篡改。
- 切换需另获授权。核对每日和每周 launcher 的解释器、导入路径、工作目录、禁写字节码设置、任务参数和目标版本，确认无旧路径遮蔽或重复入口。程序指纹含绝对路径与内容，换发布目录或受核准文件变化时，按[原核准流程](automation-center.md)分别核对并重新核准受影响任务。禁止绕过旧授权或重置进度。
- 保留 OLD、原 launcher 与匹配的核准备份。异常时停止切换，先核实在途任务和业务回执，再经授权恢复原入口及对应核准，复核实际指向。保留最新业务状态、历史及版本记录，结果不明时不要重放。
