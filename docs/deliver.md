# 批次条目的验收、送审与合入（`agent-hub deliver`）

## 开工和交付时的核对

以下命令在本地 Hub 的 Python 环境运行。用 `python -m agent_hub` 可避免与个人同名启动器混淆。

- `agent-hub preflight --arguments -` 从标准输入读 JSON。例如 `{"cwd":".","goal":"修正计数","files":["src/a.py"],"threads":[{"status":"active","goal":"调整筛选","files":["src/b.py"]}]}`。主控只传同仓、获准可见的会话范围，排除自己或提供 `self` 和各对话的 `id`。输出只含覆盖情况、冲突类型、任务 ID 或输入列表下标。历史对话和整段聊天不入库。无任务库或未提供对话列表时，不能推断其他对话空闲。
- `submit_task` 的 `context.payload.work_scope` 可填同样的目标和相对路径。编辑任务在写事务中核对同仓在途任务的明确目标、声明文件和活动中已观察到的修改。未声明时只比对足够长的相同提示词。只读任务不占用写范围。收到 `TASK_OVERLAP` 时新任务未入队，先查原任务。此检查不能发现未上报的写入或保证语义等价。
- `agent-hub handoff <工作项>` 在现有批次行下显示联合验收、同提交跨家族审核、远端缓存和本 Hub 的启动版本。有独立审核需求时清单须注明本地作者家族。测试覆盖以当前 stage 上所有条目和功能的验收记录为准。审核记录要求只读任务、同一 SHA 的正式结论和已知模型家族。分开核对全量 CI 和发布授权。
- 仅在主控已获授权并完成推送核对后，可加 `--arguments -` 传 `{"批次名":{"stage_sha":"完整提交号","ls_remote":"远端完整提交号\\trefs/heads/main","runtime_sha":"服务实际运行的完整提交号"}}`。填写本次 `git ls-remote --refs origin refs/heads/main` 的单行结果。外部服务的版本只取自实际进程或健康接口，缺项省略。Hub 不联网、不保存这些输入，也不会仅凭本地跟踪分支报告已推送。
- `agent-hub efficiency` 只读最近 10 个含开发且无在途任务的工作项。用 `--arguments '{"work_items":["工作项ID"]}'` 限定已核实的真实样本。按任务关系、执行器和运行时模型汇总，排除事后挂接的任务。排队截止于 `slot_started`，运行耗时从此时到终态，含准备与等待。缺准确起点、中断或交付不明时不推算耗时。执行成功不代表审核通过，默认样本可能包含演练。
- `reworks` 按[批次统计口径](batch-reports.md#rework-counts)汇总去重后的返工，`explicit_reworks` 单列原有的显式返工。分组保留真实任务关系，续接修订只归入一次执行。`interventions` 按唯一已确认恢复的请求计。本人投入时间未知时，即使该值为零也不能推算本人用时。

主控可在后台运行交付命令，依次等待任务结束、核对候选、接到 stage 头、沙箱验收、核心条目送审、快进 stage 和输出结论。交付逻辑在本机命令中执行，任务读取和送审调用同机 Hub。重跑同一条命令从断点继续。仅支持 macOS（依赖 `sandbox-exec`），其他系统一律判验收失败。

```bash
python -m agent_hub deliver init <清单.json> [--replace]     # 派发前冻结清单
python -m agent_hub deliver run <批次> <条目> (--task <ID> | --commit <40 位 SHA>) [--land] \
    [--timeout 秒] [--controller-id <ID> --controller-epoch <N>] [--json]
python -m agent_hub deliver verify <批次> [--controller-id <ID> --controller-epoch <N>] [--json]
```

退出码：0 完成；1 未通过（验收失败或审核 FAIL）；2 超时，重跑会继续；3 要主控处理（越界、冲突、结论无效等）。不加 `--land` 只出结论，不动 stage。

## 清单

多批复用同一组用户动作可在 `init` 时重复传 `--checklist <文件>`。可选 `--require-coverage` 在冻结前检查条目覆盖。批内留位、清单格式、`handoff --json` 与 `report` 的完整示例见[按批次控制并发和复盘](batch-reports.md)。

```json
{"batch": "b1", "repo": "/abs/repo", "stage": "stage/b1", "work_item_id": "<工作项 ID>",
 "items": [{"id": "i1", "base": "<40 位 SHA>", "allow": ["src/"], "checks": ["npm test"],
            "protect": ["package.json"], "links": {"node_modules": "/abs/repo/node_modules"},
            "core": true, "reviewers": ["codex"], "goal": "…", "review_focus": "…"}]}
```

| 字段 | 说明 |
| :-- | :-- |
| `base` | 冻结清单时的 stage 头，候选和 stage 都须包含它。之后 stage 前进再派发也可以，候选的改动从它与 stage 的分叉点算起 |
| `allow` / `protect` | 允许改动的路径 / 命中就停下的路径（验收脚本、依赖锁文件）。以 `/` 结尾表示目录，否则须完全一致 |
| `checks` | 至少一条，任意 shell 命令，在同一份检出里依次执行，任一非零即失败 |
| `check_timeout` | 单条命令的秒数，默认 1800 |
| `network` | `none`（默认）或 `loopback`（只能连本机端口） |
| `read` | 额外可读的绝对路径，如用户目录下的工具链 |
| `links` | 仓库内路径 → 绝对路径，验收前建软链，只读。用来在断网时提供依赖 |
| `env` | 额外环境变量。默认只有 `PATH`、`LANG` 和指向临时目录的 `HOME`、`TMPDIR` |
| `core` | 是否送审，默认 `false`。为 `true` 时 `reviewers` 和 `work_item_id` 必填 |
| `authors` | 不经 Hub 写代码的模型家族（`gemini`、`claude`、`gpt`）；用 `--commit` 的核心条目必填 |

`init` 把清单复制到 Hub 数据目录，之后只认这份副本，执行器改不到。`--replace` 换新版后，内容有变的条目旧记录失效。

## 按用户动作联合验收

可在顶层声明 `features`。例如两个条目分别实现“打开指定页”和“恢复上次位置”，各自单测都能通过，仍需确认同时存在时指定页优先。

```json
{
  "features": [
    {
      "id": "F-17",
      "action": "有历史位置时打开指定页，先显示指定页",
      "items": ["link", "restore"],
      "checks": ["test \"$(sh app.sh 2:B1 5)\" = 2:B1"]
    }
  ]
}
```

- 每个功能要求唯一编号、操作说明、至少一个现有条目和一条命令。一个条目可以参与多个功能。功能检查独立配置 `check_timeout`、`network`、`read`、`links` 和 `env`，使用与条目相同的沙箱，默认断网。请在各条目的 `protect` 中保护联合测试脚本。
- `stage` 只用于集成。首个组件可先进入，未凑齐的功能标为 `incomplete`。每次交付在实际待合入的完整 SHA 上检查**所有已齐备的场景**，包括与最后改动文件无关的场景。任一失败就不推进这次交付。单条 `run` 的 `done` 只针对该条目。
- 批末执行 `deliver verify`，对当前分支头重新运行所有已齐备的场景。不会派发任务或移动分支。只有全部已声明场景均齐备、通过且清单和分支头未变时返回 0。没声明、缺少条目或版本变动返回 3。既有清单可继续运行 `run`，不自动补造联合验收。
- 证据保存在同一批次的 `feature-<编号>.json`，记录实际检查 SHA、各组件的集成提交、清单摘要和命令结果。分支前移后旧记录只作历史参考，当前头显示 `stale`。运行 `verify` 后仍应在同一提交上执行项目全量验证和必要的跨家族终审。

## 规则

- **接管后阻止旧主控落地。** 对绑定工作项或 Hub 任务的条目，最终更新引用与 `claim_controller` 在同一个现有 `tasks.db` 上互斥。不要复制交付记录到另一套 Hub。接管先完成时，旧进程收到 `CONTROLLER_STALE`，新主控用新的租约重跑即可。数据库不可用、归属冲突或租约缺失时不落地。没有绑定工作项、任务和租约的本地 `--commit` 无需数据库。
- **审核判定。** 在裁剪回复前逐行检查正式结论。出现残缺、错版或矛盾的正式行时停下交给主控，即使另有一行正确的 PASS。历史看板的简写标签不能给交付授权。旧版已合入的历史提交或尚无结论的审核由主控核实，避免重复合入或派发。旧版已完成但还没合入的候选须按新规则重新验收和送审。
- **返工复审。** 用同一工作项的 `rework`、续接或切换任务交付修订。只回溯本条目相同清单下明确关联的祖先。复审的 `related_task_id` 指向最近的旧失败，`reviewed_task_id` 同时标记修订任务。提示逐条列出原失败，核实新提交、审核独立性和检出完整性后，交付命令逐条追加幂等的 `attention.resolved` 回执。跨项、兄弟任务、未列入本次复审的失败不自动关闭。直接交付 `--commit` 没有返工任务谱系，需要主控显式复审。

- **只认提交号**：验收和审核记录按 40 位 SHA 存，并绑定条目内容的摘要。合入时只看记录，不运行仓库代码和 hook；没有通过的记录、SHA 不符、清单变过，都拒绝。
- **stage 已前进**：用 `git merge-tree` 把改动接到 stage 头，得到一个新提交，重新验收、重新送审。提交内容由输入唯一决定，重跑得到同一个 SHA，并由 `review/<批次>/` 分支引用。有冲突、含合并提交、配置了 merge 驱动、stage 是符号引用或正被检出时，停下交主控。
- **审核方须与作者不同家族**：作者取整条任务链加 `authors`；按任务实际运行时记录的模型判断，审核任务也一样，判断不出就停（没有模型记录的旧任务只认 Codex 和 Claude CLI）。审核在固定 SHA 的独立检出里只读进行，回复须有 `VERDICT: PASS|FAIL <SHA>` 一行，缺失、互相矛盾或 SHA 不符都不算通过。
- **审核方没额度**：放开 stage 等恢复，期间其他条目可以合入，一直等到 `--timeout`；不算失败，也不跳过审核。
- **重放**：通过的验收和已有的审核结论直接复用；派发审核前先存请求，重放用同一请求键；已合入的只报告。同一条目同时只有一个 `run` 在推进，同一 stage 的条目依次验收、送审和合入。

状态在 `~/.agent-hub/deliveries/<批次>/`：`manifest.json`、`item-<条目>.json`、每个提交的验收日志。

## 沙箱

默认拒绝。可写：检出和专用临时目录。可读：系统目录、`/opt`、`/usr/local` 等处的工具链、仓库对象库、`read` 和 `links`；其余（整个 `/Users`、其他临时文件、外接卷）都看不到。`.ssh`、各家 CLI 凭据与会话目录、Hub 数据等即使写进清单也会被拒，用 `CODEX_HOME` 等环境变量移到别处的也算。装在用户目录下的工具链（nvm、uv）要写进 `read`。不能联网，不能向沙箱外的进程发信号，不能访问钥匙串和启动其他应用。每次验收前先用同一策略跑探测命令，没有按策略拦住就判失败；没有无沙箱的退路。

## 已知限制

- `loopback` 能连到本机的一切端口，包括代理；本机开着代理时等于可以联网。
- 被测代码和验收命令在同一沙箱里，恶意代码能让测试假通过，靠 `protect` 和审核兜底。
- 没有沙箱的执行器（Antigravity）与 Hub 同一系统用户，理论上能改状态目录，和 Hub 数据库一样靠护栏与主控核对。
- 沙箱里不能再套 `sandbox-exec`，也不能跑 `ps`。本仓库中测试沙箱和进程管理的模块因此只能在宿主上跑：条目的 `checks` 写相关模块，全量用 `scripts/check.py` 在批末跑。

## 审核调度

三个参数均可独立使用，默认都是 0 或空映射，表示不启用。以下是试用配置。合并到已有的 `config.json`，不要覆盖已有执行器设置。配置由下次启动的 daemon 加载。

```json
{
  "concurrency": {
    "global": 10,
    "per_agent": {"antigravity": 5},
    "review": {"reserve": 1, "per_agent": {"antigravity": 1}, "max_pending": 2}
  }
}
```

- 只有 `relation=review` 且 `mode=read_only` 才能占用预留位。普通任务最多占 9 个全局位置、4 个示例执行器位置。运行中的审核会占用预留容量，不重复扣减。预留数量必须小于对应总上限，空闲预留不外借。工作区互斥、隔离和额度要求仍然有效。选择执行器时还需确认模型家族与作者不同。
- `max_pending` 只限制同一工作项中显式声明 `review_required=true` 的新 `development`。执行中、等人工、取消中及成功待审的任务都占用名额，排队中不计。最多两个时，第三个等前两者之一退出或拿到清晰结论。审核、返工、续接、其他工作项及未声明的开发不受此上限影响。标记本身不会派发审核。
- 成功后提交同项只读审核，`related_task_id` 指向开发任务，提示词和正式结论要绑定同一完整 SHA。有效 PASS 和 FAIL 都结束此次等待，FAIL 仍需返工。审核任务本身异常、中止、无明确结论或修改工作区不释放名额。开发失败、取消、超时会释放。主控确认无需继续审核时，可在已结束的开发任务上用 `record_activity` 登记 `kind=system`、`operation_id=attention.resolved`、`status=completed` 及处置理由。
- 调度记号只用来计算并发。进入 stage 仍须逐项验收、检查实际审核家族并核实提交。需要继续开发但同一工作项已到上限时，先审已有产出，或把具体返工按 `rework` 关联到原任务。实时看板的队列会显示等待原因。

## 接管前只读查看工作项

```bash
python -m agent_hub handoff <工作项 ID>
python -m agent_hub rpc get_work_item_summary --arguments '{"work_item_id":"<工作项 ID>","limit":50}'
```

本机 MCP 也提供 `get_work_item_summary(work_item_id, cursor=None, limit=50)`。原有 `get_work_item(task_id=...)` 仍只看一条任务链。摘要不会接管、派发、运行验收或修改分支。命令行的 `handoff` 自动读完分页，聚焦待办和验收清单。RPC 和 MCP 返回全体成员、汇总数量和建议动作。

- 先看 `totals`。执行成功、审核结论、条目进入 stage、用户动作联合验收分开统计。不能用任务成功数推断交付完成。`controller_epoch` 仅供核对，不是接管凭据。
- `rows` 先列待处理、待审任务，再列本机交付证据和其他任务。`kind` 为 `task`、`batch`、`item` 或 `feature`。功能的 `target_sha` 是当前集成头，`checked_sha` 和 `checked_passed` 说明实际检查版本及其结果。候选失败时，当前分支可能仍缺组件。判断当前版本以 `state` 为准。
- 功能行的 `items` 最多列 20 个组件，`missing` 最多列 10 个缺失组件，`item_count` 和 `missing_count` 分别给总数。`uncovered_items` 统计没有任何功能覆盖的条目。没有可归属的交付清单时只报告可核实的任务事实。
- 每页最多 100 行。把 `next_cursor` 作为下一页的 `cursor`，直到为空。收到 `SUMMARY_CHANGED` 要从第一页重读。摘要不附任务正文、回复、命令输出或文件路径。详细结论用 `get_result` 查，重放前按 `get_events` 翻页核实完整请求。
- 若显示 `unavailable` 或缺少证据，先核对本机仓库与交付目录。未能归属工作项的损坏清单不会出现在摘要中。摘要不会替代全量验证和终审。此接口未加入 SSH 转发白名单。
