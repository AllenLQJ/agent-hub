# 自动化中心

独立运行 `python -m agent_hub.automation`，需要 macOS、Python 3.10+、本人现有 Hub 后台、订阅登录和本机只读训练桥。默认不安装任务，不改后台、看板或 MCP。示例配置位于本人知识库的 `生活与健康/健身训练/自动化中心.md`，仅识别其中一个标准 JSON 代码块。所有其他文字只供人读。

```json
[{"id":"weekly-training","provider":"codex","recipe":"training","enabled":true,"weekday":7,"at":"21:00","zone":"Asia/Shanghai","max_attempts":3,"billing":"subscription-only"}]
```

- 先 `inspect`，人工核对任务与程序后用 `approve --digest <指纹>` 授权。首次授权从当前时间起算。改动需重新核准，先确认旧任务没有运行。配置里不能指定命令、网络、输出路径和密钥。每个任务 ID 唯一。weekday 从周一 1 到周日 7。
- `status` 查看下次运行和最近状态。`check` 只核对真实数据预验。`probe` 只用合成样例测试 Codex 订阅，会占额度，不发布。`tick` 正式执行已到期任务。由独立用户 LaunchAgent 每分钟检查，macOS 休眠或退出登录时会延后。只补最近一个周期，训练桥另做历史增量核对。锁冲突不并发执行。两次重试分别间隔 15 和 30 分钟。中断后至少等待 30 分钟。发布由原训练桥比对快照、重放未核实请求、确认上游。
- `~/.agent-hub/automation` 私有目录只留任务配置、授权指纹、尝试状态与事件，不保存模型正文。日志不含训练内容。移除授权文件或卸载独立 LaunchAgent 即停用自动调度。不要删除训练桥状态。恢复旧调度前先停新任务。
- 真实训练仅支持 Codex。Gemini 仅用于开发与 `recipe=demo` 固定样例验证，demo 不发布。禁止 Claude。扩展敏感用途须单独开发并授权数据源、模型、核验和发布边界。仅使用订阅 CLI，Hub 额度非 normal 时跳过模型调用并按失败策略重试。无 API 密钥、自动充值或备用执行器。服务方额度测量有延迟，保留账户侧付费限制。
- 这是本机可信用户下的误操作防护。拥有该用户文件写权限的人仍可替换程序或授权状态。本地工具更新后请核对程序变化再重新授权。通过 launchctl bootout 停止现有任务前先确认不在处理中。

## 独立的每日复核

`--daily` 使用本机独立的 `~/.agent-hub/automation/daily/`，含私有 jobs.md 单 JSON 代码块和 policy.txt，仅在本机核准指纹后运行。与周任务的锁、配置、授权、日志和输出隔离。每日任务固定 id 为 daily-review，recipe 为 reconcile，weekday 为 null，仅可用 Codex 订阅。北京时间每日触发，最多两次尝试。首次授权前的时刻不补跑。

- `inspect --daily` 和 `approve --daily --digest <指纹>` 查看、核准本机任务。
- `check --daily` 验证本地授权，不扫描资料。`probe --daily` 只用合成数据验证模型，不读写账本。
- `tick --daily` 只在到期时执行真实复核。调度入口必须具有原本机服务所需的权限。切换前先核对权限和模拟验收，只保留一个入口。
- `status --daily` 看时间和状态。仅记录数量、扫描是否不完整或为空、是否发出通知和失败类型。扫描为空不代表已收到日报。

本机服务的 prepare 可能登记确定匹配，禁止用它做只读探针。模型只处理需要判断的候选项，不接收稳定标识。仅允许逐项确认或观察，空批次也提交给本机服务核验。不得使用另一个模型代替，不在此流程里提交或推送任何文件。
