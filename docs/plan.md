# Automation center delivery

## 初始试点回顾

以下记录第一版的范围，当前规则见可靠性一期和 [自动化中心](automation-center.md)。

1. Review the design. Develop calendar logic and status rendering independently against one base. Integrate a controller with file locking, scheduled-slot identity, bounded retries, catch-up and privacy-safe receipts.
2. Test config drift, injection, quotas, concurrency, snapshot changes, restart and no-op behavior. Run a subscription synthesis probe with fake input, plus a real read-only bridge check. No synthetic publication to user repositories.
3. Review and run full checks on the same commit. Deploy a separate user job with activation after installation, verify it and only then pause the previous automation. Keep the original manual entry and daily local backups.

## 可靠性一期验收计划

同一设计提交分两路开发。A 路负责 automation.py、automation_runtime.py、automation_view.py 及新增健康判定、通知模块与自动化测试。B 路仅负责 scripts/check_automation_release.py、专用测试及发布说明。两路都不能改动本机安装。主控负责已有看板的只读异常提示、联调、文档和验收。

- A 路向看板提供共享的纯时段判定，或由主控按相同规则接入。看板只读私有目录的核准与状态元数据，不访问知识库。只显示固定的本机异常类别，不改变开发任务数、现有 API 字段或触发任何调度。
- B 路只允许替换已审核的自动化模块，保留原有读取器与其他专用文件。验证安装包、候选文件、已核对源码和读取器的启动约定。整包覆盖专用实现、缺少组件和文件被替换都应阻止发布。
- 采用临时 HOME、合成清单和模拟服务，测试同故障连续 17 次、恢复再故障、延迟启动、跨日跨周、无来源、部分扫描、授权变化、超时、崩溃、回执丢失、通知失败、并发锁、32 项共享验签和旧版状态。验收要求不误报成功、不重复入账或发布、不重复通知、不扩大数据读取和模型权限。
- 总控先审查所有差异并在本机对同一提交运行完整 scripts/check.py、隔离命令行、发布预检和看板验收。无阻断项后再交 Neon 独立审核。合入、升级和重新核准须另行授权，保留现有部署作为回退点。
