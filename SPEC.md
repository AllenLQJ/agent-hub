# Automation center

## 初始试点回顾

以下记录第一版的范围，当前规则见可靠性一期和 [自动化中心](docs/automation-center.md)。

An optional local Hub module owns a weekly calendar, explicit local consent, subscription-only review and verified publication. The existing daemon, RPC, dashboard and user commands remain unchanged. No daemon access to personal content is needed. This first recipe uses a fixed training bridge. Never execute commands from documents. New providers or sensitive recipes require separate owner authorization. The live pilot permits Codex only. Use synthetic input for preflight and isolate developer agents from private data.

## 本机自动化可靠性一期

保留原来的两个定时入口、任务清单和授权范围。模型沿用已批准的订阅、脱敏、验签、额度耗尽回退规则。新增本机运行诊断，不新增调度、依赖、模型调用或业务权限。任何检查或界面刷新都不能触发业务操作。

1. **异常提醒**　仅真实到期 tick 可向 Mac 通知中心请求一次固定文案提醒。普通成功、无新增、可安全等待的重试均静默。同一未解除原因重复出现不刷屏。通知失败不得改变业务结果、泄露隐私或造成重复提交。
2. **漏跑识别**　以北京时间、核准起点、启用状态和当期时段判断。到点后给调度器 10 分钟宽限，宽限期内显示等待，当期没有执行证据且超时显示逾期，不能把昨日成功算作今天的。调度器没启动时，现有实时看板下次成功读取本机元数据时显示异常，不创建监控进程。
3. **结果判定**　区分已完成、无新增、缺少来源、部分读取、等待重试、失败、阻塞、结果待核。旧版 partial/empty_scan 计数仍有效。已发布的部分结果不能因此重放。
4. **恢复**　已确认可安全重试的临时故障沿用每期次数和退避上限。费用准备也可能产生写入，训练桥可能同步或补交。没有明确证据时，不重复执行可能已生效的写入。授权和签名异常不得切换模型或绕过检查。
5. **诊断**　显示失败环节和下一步，输出只使用固定安全文案。状态查询不发通知、不触发读取器、不推进版本或重试。只读看板只对已认证访问显示概括提示，不返回原始记录或路径。
6. **发布前检查**　以已安装的专用组件和启动参数为准，对比候选包与审核版本，拒绝遗漏、覆盖、未审核变更或不安全文件。不导入候选代码，不启停服务，不修改安装。保留设备专用读取器和回退路径。

本次不做独立核准重构、额外模型回退、统一管理面板或唤醒优化。业务配置、原字段、旧核准与历史记录保持原义，必要的诊断和去重信息限于本机私有运行目录。
