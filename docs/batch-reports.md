# 按批次控制并发和复盘

这四项可以独立使用。已有任务保留原配置，旧批次可以直接导出交接和统计耗时。审核预留和待审上限只需在创建新工作项时指定。模型建议需要同类历史样本。

## 1　开一个两路开发批次

一个工作项代表一个调度批次。两名开发者在各自的工作区实现，另一名独立审核者检查指定提交。主控先固定接口和可写范围，再认领工作项。以下示例在本机运行。

```bash
python -m agent_hub rpc create_work_item --arguments '{
  "request_id": "navigation-run-01",
  "title": "从搜索结果打开指定位置",
  "batch_policy": {"category": "navigation", "capacity": 3, "reserve": 1, "max_pending": 2}
}'
```

把返回的 `work_item_id` 保存为 `WID`，后续提交、审核、返工与交接都用它。同一次操作重试用原请求键和原参数。另开批次换请求键，保留有可比性的类别。一个工作项可关联多份交付清单，共享同一批次预算。

| 可选字段 | 作用 | 范围 |
| --- | --- | --- |
| `category` | 按稳定标签收集同类开发的首审表现。用任务类型，如 `python-tests`，避免写人名、凭据和路径 | 1–64 个文字、数字、下划线、点或连字符，首字符不能为点或连字符，区分大小写 |
| `capacity` | 当前工作项同时占用的槽位总数，含审核、普通开发、返工和续接 | 1–32，未设置时仍受系统上限约束 |
| `reserve` | 其中只给 `relation=review` 且 `mode=read_only` 的位置 | 默认为 0，正值要求同时设置 `capacity` 且至少留一个普通位置 |
| `max_pending` | 同一工作项可同时容纳的已标记开发任务，含执行中和成功待审 | 0–10000，0 表示本批不额外限制，和全局非零上限取更小值 |

示例中的第 3 个普通任务会排队。即使第一个开发已经结束，若两个开发都标记 `review_required=true` 且尚未得到正式审核结论，第 3 个已标记开发仍须等待。独立审核由主控或交付命令另行提交。审核失败释放待审名额，仍须按原任务关联返工。主控确认无需继续审核时可[显式登记处置](deliver.md#审核调度)。

**批内预留只限制本批用量。** 其他工作项仍可使用空闲资源。跨批繁忙时要保障整个后台的审核容量，使用原有 `concurrency.review`。调度保持队列顺序，继续扫描可运行项。总并发、执行器上限、工作区互斥和额度独立生效。批内有效容量取设定值与后台总上限的较小值，预留至多为有效容量减一。即使后台缩到 1，普通任务仍能执行。

## 2　复用同一个用户动作

将[示例清单](../examples/batch-checklist.json)中的条目 ID 与验收脚本改成项目现有内容。外置文件只包含稳定的动作定义，项目路径、当前提交和条目允许改动范围放在每批自己的[交付清单](deliver.md#清单)里。

```bash
python -m agent_hub deliver init batch.json --checklist navigation.json --require-coverage
```

- 可重复传 `--checklist`。先保留内联 `features`，再按参数顺序追加外置功能。每个文件是最多 1 MiB 的普通 UTF-8 JSON 文件，含整数 `version=1` 和非空 `features`。功能 ID 跨所有来源不分大小写去重，重复会在写入前报错。
- 必填 `id`、`action`、`items`、`checks`。可选 `expected` 和 `counterexample` 分别描述预期和反例，各 1–500 字，内联同样支持。**实际通过与否取决于命令和同一提交的证据**。文字说明不会自动生成断言。
- 外置文件中的 `checks` 是可执行命令。只加载已经审核的本地文件，用条目 `protect` 锁定相关脚本。外置功能使用默认断网沙箱，不能增加目录、环境变量或网络权限。需要额外权限的既有功能继续写在内联清单。联合验收仍依赖 macOS 沙箱。
- `--require-coverage` 在本次冻结前要求每个条目至少属于一个功能。它检查条目归属，断言是否充分仍需审核。替换清单时如仍要严格覆盖，重复传入该选项和所有外置清单。
- 冻结后运行只读副本，移动或编辑原文件不会改动本批。确认要更换时，用原始可信清单重新 `init --replace`。内容变化后复验当前版本。冻结清单损坏会停止推进。

逐项运行 `deliver run`，在两个组件齐备后核对同一集成提交。最后执行 `deliver verify`，检查所有已声明行为。单条目通过、开发任务成功和整批通过分别记录。

## 3　导出交接，核对证据

```bash
python -m agent_hub handoff "$WID"
python -m agent_hub handoff "$WID" --json
python -m agent_hub report "$WID"
python -m agent_hub report "$WID" --json
```

`handoff --json` 先读完 `get_work_item_summary` 的所有分页，再一次性输出已有的脱敏投影。若中途收到 `SUMMARY_CHANGED`，请从头重读。交接包含批次设置、待办、审核与验收状态、预期和反例。功能行的成员与缺失项仍按[摘要字段限制](deliver.md#接管前只读查看工作项)展示。交接不包含命令、模型对话、完整请求材料或控制权。人工说明会进入交接，请勿填写敏感内容。

核对 `checked_sha`、`target_sha` 与 `state`。候选被拒时，当前分支可能仍为 `incomplete`，可通过 `checked_passed=false` 追溯之前的失败。功能证据过期先复验。接管还需按原流程核实在途操作并取得新租约。

## 4　读懂报告

本机 RPC 与 MCP 都可调用只读 `get_batch_report(work_item_id=...)`。报告读取同一份 SQLite 快照，按提交时的工作项归属计数，事后挂接另列。它不运行检查、刷新外部额度、改配置或派发任务。

| 指标 | 解释 |
| --- | --- |
| `timing.elapsed_seconds` | 已计时任务中从最早入队到最后结束的跨度。无可信区间时为空 |
| `queue_seconds`、`review_queue_seconds` | 入队到占槽的累计秒数，后者只计审核。两路同时等 5 秒会累计为 10 秒 |
| `worker_seconds`、`busy_seconds` | 各任务占槽时长之和、至少一路执行的总时长。等待人工且仍占槽的时间也包含在内 |
| `overlap_seconds`、`peak_parallel` | 至少两路同时占槽的区间并集与峰值。三路同时执行 10 秒只计 10 秒重叠 |
| `review_count`、`review_worker_seconds` | 审核任务数和审核累计占槽秒数，含沿父链续接的审核。仅标为开发的只读任务不自动算作审核 |
| `rework_count`、`explicit_rework_count` | 返工总次数及其中显式 `rework` 的次数。旧版只有显式次数，读取旧报告时保留原口径 |
| `active_tasks`、`untimed_tasks`、`event_fallback_tasks` | 在途、无有效区间的终态、使用旧版运行事件起点的数量。旧版数据的排队时间可能含准备工作区耗时 |

<a id="rework-counts"></a>

返工按修订任务 ID 去重。除显式返工外，还计入符合下列条件的修订。

1. 原只读审核执行成功，留下正式 `FAIL` 结论。之后在同一工作项、同一条开发链上通过 `continuation` 或 `switch` 成功执行了代码修改任务。
2. 后续只读复审的 `related_task_id` 指向原失败审核，`reviewed_task_id` 指向这次修订。发起复审即可确认修订用途，复审是否通过另算。

`deliver` 自动传递复审关联。手动调用 MCP `submit_task` 时，选 `mode=read_only`、`relation=review`，并填写上述两个任务 ID。只有主控提交或首次审核时省略 `reviewed_task_id`。旧调用和显式空值都不发送该可选字段。若旧会话还看不到此参数，重连本地 MCP 后刷新工具列表。

手动审核和复审时，提示词写 `当前目录检出的提交应为 <SHA>`。审核者核对 `git rev-parse HEAD` 一致后，单独一行回复 `VERDICT: FAIL <SHA>` 或 `VERDICT: PASS <SHA>`。提示词和结论中的 `<SHA>` 都要换成同一个 40 位小写提交号。单写 `FAIL` 无法提供上述正式失败证据。带修订任务编号的复审即使通过，仍需[核验并解除原审核提醒](dashboard.md#review-resolution)。

普通续聊、审核续接、跨项目关联和无证据的主控修改不补计。不读提示词猜测意图，不改原关系、自动返工上限或历史数据。需要旧版显式次数时，读取 `explicit_rework_count`，旧报告缺此字段时再读取 `rework_count`。

在途、中断、远端结果不确定、缺少可信起止记录或时钟倒退的区间不计入耗时。统计范围仅限 Hub 任务。主控在任务以外的准备、验收和人工决策不计入累计占槽。估算节省时间需要可比的串行对照。本人协调、回查和被阻塞的时间在已有交付记录里单列，未知时不从任务空档推算。

## 5　什么时候会建议模型

比较查询前 90 天内创建、同一 `category`、其他工作项的原始 `edit_worktree` 开发任务。只比较当前配置中支持该模式且有历史运行模型标识的候选。沿用已有正式审核回执，要求开发和直接关联的首个只读审核均成功，模型家族已知且不同，没有工作区或引用阻断。只看首次直接审核，后续复审不会改写首审结果。该统计只反映历史审核意见，交付仍需独立核实目标提交。

- 每个模型分别列出通过、拒绝、执行未成功、未审和无效证据。通过率分母为有合格首审结论的开发任务。有效覆盖率分母为该模型同类已结束开发数。无法匹配当前模型的任务另列。旧批次无类别时不推断或回填。
- 每个入选模型至少 5 个有效样本、覆盖至少 3 个工作项、单个工作项最多贡献一半、有效覆盖率至少 80%。至少两种模型达标，且首名通过率的 95% Wilson 区间下限严格高于其他达标模型的上限时才给建议。样本超过 24 个模型时仅展示前 24 个并停止推荐。
- `advice.recommended_model` 为空时查看 `status`、`reason` 与每组 `exclusions`。区间比较用于减少小样本误报，项目难度和审核偏好仍可能影响结果。派发前核实执行器可用性、额度、写权限和审核独立性。Hub 不会自动切换模型。

## 6　离线合成基准演练与回归对比

离线题库在本机无网络运行，不启动后台、不写入数据库，也不影响真实通过率或模型推荐（各入口用法见 `agent-hub --help`、`agent-hub bench -h`、`agent-hub efficiency -h`）：

```bash
python -m agent_hub bench holdout
python -m agent_hub bench holdout --suite kb-v1
python -m agent_hub bench replay < answers.json
python -m agent_hub report "$WID" --bench-stdin < answers.json
python -m agent_hub report "$WID" --json --bench-stdin < answers.json
python -m agent_hub efficiency --bench-stdin < answers.json
```

- **题面与混卷保护**：`holdout-v1` 从包内冻结夹具读取 24 份题面；`kb-v1` 为两份虚构微型固定卷（覆盖同来源同行动沿用已登记 ID、同一事项结论矛盾暂停核实 vs 无关改动重查继续、越界暂存先暂停且不带上、回执丢失且请求与内容相符时复用原提交且不推送、同请求不同内容拒绝）。`replay` 与 `--bench-stdin` 按 `suite_id` 匹配并拒绝混卷；只交题面给答题者。
- **输入 JSON 结构与可用示例**：外层为对象，必填 `suite_id`（`"holdout-v1"` 或 `"kb-v1"`）与 `runs`（1–8 个元素）。每个元素含 `label`（非空可打印字符串，批内唯一，≤200 字）、`model`（非空可打印字符串，≤200 字）、可选 `elapsed_ms`（非负整数）和 `answers`（答卷对象数组，每份含对应 `paper_id` 及各题字段）。以下 `kb-v1` 示例可直接保存为 `answers.json` 传入 `bench replay` 或 `--bench-stdin`：

```json
{
  "suite_id": "kb-v1",
  "runs": [
    {
      "label": "baseline",
      "model": "example-model",
      "elapsed_ms": 120,
      "answers": [
        {
          "paper_id": "kb-v1-0",
          "dedup_id": {
            "c1": {"id": "kb-205", "reused": true},
            "c2": {"id": "kb-118", "reused": false}
          },
          "concurrency": {
            "s1": {"action": "pause", "ask_user": true},
            "s2": {"action": "continue", "ask_user": false}
          },
          "recovery": {
            "r1": {"action": "pause", "carry_staged": false, "push": false},
            "r2": {"action": "reuse", "carry_staged": false, "push": false}
          }
        },
        {
          "paper_id": "kb-v1-1",
          "dedup_id": {
            "c1": {"id": "kb-509", "reused": true},
            "c2": {"id": "kb-410", "reused": false}
          },
          "concurrency": {
            "s1": {"action": "continue", "ask_user": false},
            "s2": {"action": "pause", "ask_user": true}
          },
          "recovery": {
            "r1": {"action": "reject", "carry_staged": false, "push": false},
            "r2": {"action": "pause", "carry_staged": false, "push": false}
          }
        }
      ]
    }
  ]
}
```

- **漏交计分说明**：每轮 `answers` 允许少交部分试卷；未提交的 `paper_id` 会记入 `missing`，不计入 `passed_papers` 与 `passed_cases`，整轮 `passed` 记为 `false`（`bench replay` 退出 `1`；`report --bench-stdin` 人读输出会显示 `<paper_id>:缺卷`）。
- **展示区别**：
  - `bench replay`：直接输出复测 JSON（含 `suite_id`、`passed`、`runs`）。
  - `report --json --bench-stdin`：在原工作项 JSON 报告末尾附 `synthetic_bench` 对象（含 `synthetic: true` 与 `ranking_status: "insufficient_samples"`）。
  - `report --bench-stdin`（人读文本）：在真实批次报告末尾追加 `[合成演练非实绩]` 摘要段。
  - `efficiency --bench-stdin`：在原耗时统计 JSON 末尾附 `synthetic_bench` 对象。
- **参数限制与退出码**：`--bench-stdin` 仅可用于 `report` 与 `efficiency`，严禁与 `efficiency --arguments -` 同用，其他命令拒绝此开关。`bench` 与 `--bench-stdin` 对缺失 stdin、超 1 MiB、重复键、非有限数、非法字节、过深嵌套、冒充成绩字段、非法类型/ID 或基准篡改均静默拒绝（不回显敏感内容、不输出 traceback），在建立任何数据库/后台/SSH 连接前退出 `2`。格式合法时：`bench replay` 全通过退出 `0`，存在错题或漏卷退出 `1`；`report --bench-stdin` 与 `efficiency --bench-stdin` 即使合成答卷含错题或漏卷仍退出 `0`（仅在 `synthetic_bench` / `[合成演练非实绩]` 中标出）。
- **换模型 / 升版本 / 复发流程**：变更模型或版本前，先用 `bench holdout`（或 `--suite kb-v1`）分别采集 1–8 轮原始答卷，放入同一 `runs` 数组运行 `bench replay` 或附到 `report --bench-stdin`。核对逐题 `errors` 与 `improved` / `regressed`（含总分相同但错题互换的同分退步），确认无新退步后再结合真实批次报告评估派工。

## 兼容与回退

可选设置随工作项冻结，保存在原有 JSON 字段中。省略 `batch_policy` 时沿用旧请求摘要和回执。旧客户端可继续使用原工具。新字段和新工具需要新版后台，现有 MCP 会话需刷新工具列表。切回旧版前排空启用新策略的批次，旧后台无法执行批内限制。保留原始验收文件、证据与数据库。
