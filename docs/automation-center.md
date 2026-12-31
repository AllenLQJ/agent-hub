# 自动化中心

独立运行 `python -m agent_hub.automation`，需要 macOS、Python 3.10+、本人现有 Hub 后台、订阅登录和本机只读训练桥。默认不安装任务，不改后台、看板或 MCP。示例配置位于本人知识库的 `生活与健康/健身训练/自动化中心.md`，仅识别其中一个标准 JSON 代码块。其他文字只供人读，整份文件均计入授权指纹。

```json
[{"id":"weekly-training","provider":"codex","recipe":"training","enabled":true,"weekday":7,"at":"21:00","zone":"Asia/Shanghai","max_attempts":3,"billing":"subscription-only"}]
```

- 先 `inspect`，人工核对任务与程序后用 `approve --digest <指纹>` 授权。首次授权从当前时间起算。改动需重新核准，先确认旧任务没有运行。配置里不能指定命令、网络、输出路径和密钥。每个任务 ID 唯一。weekday 从周一 1 到周日 7。
- `status` 查看下次运行和最近状态。`check` 只核对真实数据预验。`probe` 只用合成样例测试订阅路由，会占额度，不发布。`tick` 正式执行已到期任务。由独立用户 LaunchAgent 每分钟检查，macOS 休眠或退出登录时会延后。只补最近一个周期，训练桥另做历史增量核对。锁冲突不并发执行。两次重试分别间隔 15 和 30 分钟。中断后至少等待 30 分钟。发布由原训练桥比对快照、重放未核实请求、确认上游。
- `~/.agent-hub/automation` 私有目录保存任务配置、授权指纹、共用版本水位、尝试状态与事件，不保存模型正文。日志不含训练内容。移除授权文件或卸载独立 LaunchAgent 即停用自动调度。不要删除训练桥状态。恢复旧调度前先停新任务。
- 正式任务保持 `provider=codex` 和 `billing=subscription-only`，无新增配置。直接指定 Gemini 仅限 `recipe=demo` 固定样例，不发布。

## 本机 CLI 更新

**首次切换需单独人工核准**。周任务用 `inspect`，每日任务用 `inspect --daily`，分别核对后按原命令授权。旧授权不会迁移。标准输出末项仍是 digest，标准错误另列签名策略和版本。`inspect` 和 `status` 不读业务数据，不写授权或水位。无需新增调度。任务文件、信任模块、业务代码、桥、复核策略等仍按 SHA-256 逐字节核准。

- 只接受本人安全目录下的原生程序。入口为 `~/.local/bin/agy` 和 `~/.local/bin/codex`。Codex 也可沿标准 npm 链接定位到 `~/.local/opt/node-v<版本>-darwin-arm64` 内同包的 arm64 程序。JS 只用于定位，不运行 Node 或包装器。
- 到期时先取私有临时副本。系统 codesign 校验 Apple Developer ID 证书链、Team、精确标识、增强运行时与权限。Codex 为 `2DC432GLL2 / codex`，仅允许 JIT 和未签名可执行内存两项。agy 为 `EQHXZ8M8AV / cli`，不允许额外权限。验签后在空目录和临时 HOME 核对版本及必需选项，不请求模型。正式调用使用同一副本和系统 PATH，结束即清理。
- 最低版本分别为 0.180.0 和 1.6.6。仅人工核准或获授权的到期任务通过检查后，才在共用锁下原子提高 `~/.agent-hub/automation/cli-versions` 水位。正常升级不改授权、生效时间或任务记录，不重放。水位损坏或已授权调度缺失水位时停止，先核查本机状态，勿删除水位绕过检查。
- 签名或权限异常（`SignatureRejected`）、协议不符（`IncompatibleCLI`）、版本回退（`VersionRollback`）均阻断。运行中发现源或副本改变时停止后续发布，不消耗尝试次数，下次重新核验。先核对安装来源和版本，不自动授权或切换模型。
- 签名不覆盖服务端模型变化，也无法防御已控制本人账户或能篡改本地信任状态的人。通过 launchctl bootout 停止现有任务前先确认不在处理中。

## 订阅额度回退

每周训练、每日复核和新增 Codex 任务统一从 `Runtime._model(prompt, data)` 调用。仅在 Hub 报告可用的 `codex` 池为 `exhausted`，或已确认 ChatGPT 登录的 Codex 调用明确报告订阅用量耗尽时，才将同一份提示和脱敏输入交给 Gemini 一次。外部适配器直接调用 `_codex(prompt, data)` 仍只使用 Codex。新增敏感用途需另行授权数据源、模型和发布范围。

- 只读取 Hub 的 `list_agents`。要求 Antigravity 可用且 `antigravity_gemini` 池为 `normal`。固定使用 `gemini-4-neon-medium`，禁止 Claude、付费 API 密钥和自动换账号。额度读数可能滞后，请保留账户侧付费限制。
- 通过标准输入发送单行 JSON，资料不进命令行。通过单次会话的 [CLI 权限规则](https://antigravity.google/docs/permissions?tab=cli) 预先拒绝文件读写、命令、网址和 MCP 工具，不改用户全局设置。核对返回模型，只接受用户输入和模型回答步骤、单轮成功结果。工具事件、未知事件、错误模型或不合法回答均失败。两条路径共用训练校验或每日逐项校验，保留原发布与回执核验。
- 额度未知或紧张、普通 429、超时、权限或登录异常、工具调用和校验失败均不触发切换。回退只替换当次模型调用，不重复准备或发布。调度器原有重试策略不变，包括每日复核遇到无效回答或过期证据时重新准备一次。

## 独立的每日复核

`--daily` 使用本机独立的 `~/.agent-hub/automation/daily/`，含私有 jobs.md 单 JSON 代码块和 policy.txt，仅在本机核准指纹后运行。与周任务的锁、配置、授权、日志和输出隔离。每日任务固定 id 为 daily-review，recipe 为 reconcile，weekday 为 null，固定 provider=codex，沿用上述订阅回退规则。北京时间每日触发，最多两次尝试。首次授权前的时刻不补跑。

- `inspect --daily` 和 `approve --daily --digest <指纹>` 查看、核准本机任务。
- `check --daily` 验证本地授权，不扫描资料。`probe --daily` 只用合成数据验证模型，不读写账本。
- `tick --daily` 只在到期时执行真实复核。调度入口必须具有原本机服务所需的权限。切换前先核对权限和模拟验收，只保留一个入口。
- `status --daily` 看时间和状态。仅记录数量、扫描是否不完整或为空、是否发出通知和失败类型。扫描为空不代表已收到日报。

本机服务的 prepare 可能登记确定匹配，禁止用它做只读探针。模型只处理需要判断的候选项，不接收稳定标识。仅允许逐项确认或观察，空批次也提交给本机服务核验。不在此流程里提交或推送任何文件。

### macOS 目录权限

每日入口必须独立于周任务。以同一用户的独立 launchd 作业调用 `tick --daily`，不挂到模型对话。分离模型与 Outlook 访问。用 `PYTHONPATH=src python scripts/build_local_reader.py` 仅在本机准备签名应用，内含已核对的本地服务模块，不含用户账单。不要发布这个本地应用。工具变更后重新核对、构建和授权。

注册按需用户作业 `local.agent-hub.ledger-reader`，plist 只含 Label、ProcessType（Background）和 ProgramArguments（唯一值为本人主目录下 Applications/HubLedgerReader.app/Contents/MacOS/HubLedgerReader 的绝对路径），不要配置启动即运行。单独以临时用户作业带 `--probe` 测目录句柄，不枚举文件。失败时保留原任务，不自动修改权限。成功后先核验证书、指纹和模拟任务，再切换时钟。

只有到期的每日复核才发起准备请求。Hub 在本机私有目录生成一次性随机编号，专用程序校验请求、运行固定准备步骤并写入临时响应。Hub 打开后即移除响应文件，脱敏候选项才会进入模型。模型没有账本写入权限。进程被强制终止时可能残留临时文件，应在确认任务已结束后处理。原本机程序保留最终核验权。准备阶段可按规则登记确定匹配。
