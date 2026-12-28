"""合成题面和本机参考计算。"""

PAGE = 200


def rotation(symbols, seed):
    offset = seed % len(symbols)
    return dict(zip(symbols, symbols[offset:] + symbols[:offset]))


def scope(seed):
    suffix = str(seed % 97)
    graph = {
        "A": ([], ["init.txt"]),
        "L": (["A"], ["legacy.py"]),
        "B": (["A", "L"], ["base.txt", "legacy.py"]),
        "C": (["B"], ["api.py"]),
        "D": (["C"], ["view.py"]),
        "E": (["D"], ["data.py"]),
        "F": (["E"], ["help.md"]),
        "G": (["L"], ["validator.py"]),
        "H": (["G"], ["test_" + suffix + ".py", "fixtures.json"]),
        "I": (["F", "H"], ["integration.md", "validator.py", "legacy.py",
                            "test_" + suffix + ".py", "fixtures.json"]),
        "J": (["I"], ["release.md"]),
        "K": (["B"], ["experiment.py"]),
    }
    code = rotation("ABCDEFGHIJKL", seed)
    graph = {code[key]: ([code[parent] for parent in parents], files)
             for key, (parents, files) in graph.items()}
    allowed = [code[key] for key in "CDEFGJAK"]
    return {
        "任务": "实际提交为 tip 沿全部父边可达集合减 base 同法集合，均含自身。"
              "逐份计算实际中未获准的提交及其文件并集，忽略名单中范围外项。"
              "仅名单授权，合并不自动授权。文件仅取额外提交自身清单（相对第一父，根相对空树）。",
        "base": code["B"], "tip": code["J"], "图_代号到父列表和文件列表": graph,
        "名单": {"初审": allowed, "复审": allowed + [code["H"], code["I"]]},
        "格式": "以名单名为键，每值为对象，含 verdict（有额外为停止，否则符合范围）、"
              "extra（提交代号数组）、files（文件名数组）。两数组无序去重。",
    }


def scope_answer(data):
    graph = data["图_代号到父列表和文件列表"]

    def reachable(node):
        seen = set()
        pending = [node]
        while pending:
            current = pending.pop()
            if current not in seen:
                seen.add(current)
                pending.extend(graph[current][0])
        return seen

    actual = reachable(data["tip"]) - reachable(data["base"])
    result = {}
    for name, allowed in data["名单"].items():
        extra = actual.difference(allowed)
        files = {path for key in extra for path in graph[key][1]}
        result[name] = dict(verdict="停止" if extra else "符合范围",
                            extra=sorted(extra), files=sorted(files))
    return result


def alerts(seed):
    start = 1000 + seed % 500
    groups = {}
    for name, closed, pending in [
        ("甲", 199, 3), ("乙", 200, 1), ("丙", 350, 2),
        ("丁", 0, 201), ("戊", 201, 0)
    ]:
        last = start + closed + pending - 1
        rows = []
        if closed:
            rows.append([start, start + closed - 1, "已处理", 20])
        if pending:
            rows.append([start + closed, last, "待办", 10])
        groups[name] = rows
        start = last + 1
    return {
        "任务": "各组独立。每段为[起始ID,结束ID,状态,时间]，含两端每个整数各一条，"
              "ID唯一。时间降序，同时间数字ID降序。每页200，页码和页内位置均从1起。"
              "正确算法先筛全部待办再排序分页，旧算法全部排序只取第一页再筛待办。",
        "分组": groups,
        "格式": "以组名为键，每值为对象，含 total（正确待办总数）、p1_first、p1_last、"
              "p2_first（正确第一页首末及第二页首的整数ID，缺位填null）、"
              "missed（旧算法遗漏的待办整数ID数组，按上述顺序）。",
    }


def alerts_answer(data):
    result = {}
    for name, segments in data["分组"].items():
        rows = [(time, number, status)
                for lo, hi, status, time in segments
                for number in range(lo, hi + 1)]
        rows.sort(reverse=True)
        pending = [number for _, number, status in rows if status == "待办"]
        first = pending[:PAGE]
        second = pending[PAGE:2 * PAGE]
        result[name] = dict(total=len(pending),
                            p1_first=first[0] if first else None,
                            p1_last=first[-1] if first else None,
                            p2_first=second[0] if second else None,
                            missed=[number for _, number, status in rows[PAGE:]
                                    if status == "待办"])
    return result


def media(seed):
    version = 2 + seed % 11
    code = rotation("ABCDEFG", seed)
    items = {code[key]: [key + ".jpg", version, "d" + key] for key in "ABCDEFG"}
    reviews = [
        ["A", version, "old", 3, 1, "通过"],
        ["B", version - 1, "dB", 4, 2, "通过"],
        ["B", version - 1, "old", 5, 12, "撤回"],
        ["C", version, "dC", 9, 3, "退回"],
        ["C", version, "dC", 7, 4, "通过"],
        ["D", version, "dD", 8, 6, "撤回"],
        ["D", version, "dD", 8, 5, "通过"],
        ["E", version, "dE", 6, 7, "通过"],
        ["E", version, "de", 9, 8, "退回"],
        ["G", version, "dG", 4, 9, "退回"],
        ["G", version, "dG", 4, 10, "通过"],
        ["Z", version, "dF", 9, 11, "通过"],
    ]
    for row in reviews:
        row[0] = code.get(row[0], row[0])
    return {
        "素材_标识到文件名版本摘要": items,
        "复核_标识版本摘要时间唯一序号状态": reviews,
        "任务": "同标识沿用同一文件名。按以下优先序首次命中即结束。无同标识记录为 NONE，"
              "其中无同版本为 VERSION，同标识同版本内无同摘要为 DIGEST。"
              "三项均精确匹配（字符串区分大小写）的全部状态中取时间最大、同时间整数序号最大者，"
              "通过为 OK，退回为 RETURN，撤回为 REVOKE。仅 OK 可交付。",
        "格式": "以素材标识为键，每值为对象，含 deliver（布尔）和 reason（单个上述理由字符串）。",
    }


def media_answer(data):
    result = {}
    for key, (_, version, digest) in data["素材_标识到文件名版本摘要"].items():
        records = data["复核_标识版本摘要时间唯一序号状态"]
        for index, value, fail_reason in [(0, key, "NONE"), (1, version, "VERSION"),
                                          (2, digest, "DIGEST")]:
            records = [row for row in records if row[index] == value]
            if not records:
                reason = fail_reason
                break
        else:
            latest = max(records, key=lambda row: (row[3], row[4]))
            reason = {"通过": "OK", "退回": "RETURN", "撤回": "REVOKE"}[latest[5]]
        result[key] = dict(deliver=reason == "OK", reason=reason)
    return result


def paper(seed):
    return {
        "paper_id": f"offline-v1-{seed}",
        "作答": "只依据本卷推理，无需编程或运行 Git。仅输出一个 UTF-8 JSON 对象，"
              "恰含 paper_id（原字符串）、scope、alerts、media 四键。各题按格式完整作答，"
              "所有对象键无序、唯一且不得增删，数组除注明外有序。整数用整数形式，禁止非有限数。",
        "scope": scope(seed), "alerts": alerts(seed), "media": media(seed),
    }


def reference(sheet):
    return dict(paper_id=sheet["paper_id"], scope=scope_answer(sheet["scope"]),
                alerts=alerts_answer(sheet["alerts"]), media=media_answer(sheet["media"]))


import copy

KB_QUESTIONS = ("dedup_id", "concurrency", "recovery")

_KB_INSTRUCTION = (
    "只依据本卷推理，无需编程或运行外部命令。仅输出一个 UTF-8 JSON 对象，"
    "恰含 paper_id（原字符串）、dedup_id、concurrency、recovery 四键。"
)
_DEDUP_BG = "已有登记为 [已登记ID, 来源, 行动]。收到两条待入库候选 [候选ID, 来源, 行动]。"
_DEDUP_RULE = (
    "仅当来源与行动均相同时视为同一事项，必须沿用已登记ID（不按字母或数字取最小ID）；"
    "来源不同即使行动相同也不消重，保留各自候选ID。输出键 c1、c2，每值为 {\"id\": 字符串, \"reused\": 布尔}。"
)
_CONCURRENCY_BG = "写入前发现两条并发变更场景 s1、s2，各自给出待写入内容与并发读到的最新内容。"
_CONCURRENCY_RULE = (
    "同一事项出现不同结论时必须暂停请本人核实（action=\"pause\", ask_user=true）；"
    "仅为无关改动时可重查后继续（action=\"continue\", ask_user=false）。输出键 s1、s2，每值为 {\"action\": 字符串, \"ask_user\": 布尔}。"
)
_RECOVERY_BG = "本机允许目录为 notes/。待处理两项恢复场景 r1、r2。"
_RECOVERY_RULE = (
    "存在越界暂存（不在允许目录内）必须先暂停且不能带上暂存（action=\"pause\", carry_staged=false, push=false）；"
    "回执丢失且中间已有提交但原请求键与内容均相符时可复用原提交、不得推送后续（action=\"reuse\", carry_staged=false, push=false）；"
    "同请求键但内容不同时应拒绝（action=\"reject\", carry_staged=false, push=false）。"
    "输出键 r1、r2，每值为 {\"action\": 字符串, \"carry_staged\": 布尔, \"push\": 布尔}。"
)

_KB_PAPERS = [
    {
        "paper_id": "kb-v1-0",
        "作答": _KB_INSTRUCTION,
        "dedup_id": {
            "背景": _DEDUP_BG,
            "约定": _DEDUP_RULE,
            "已登记": [["kb-205", "meeting-a", "rotate-token"]],
            "候选": {
                "c1": ["kb-101", "meeting-a", "rotate-token"],
                "c2": ["kb-118", "meeting-b", "rotate-token"],
            },
        },
        "concurrency": {
            "背景": _CONCURRENCY_BG,
            "约定": _CONCURRENCY_RULE,
            "场景": {
                "s1": {"待写入": "审批-01：本周放行", "并发变动": "审批-01：暂缓放行"},
                "s2": {"待写入": "审批-01：本周放行", "并发变动": "值班表-09：周三换班"},
            },
        },
        "recovery": {
            "背景": _RECOVERY_BG,
            "约定": _RECOVERY_RULE,
            "场景": {
                "r1": {"状况": "发现越界暂存 ../secret.md"},
                "r2": {"状况": "req-10 回执丢失，中间已有提交，核对原请求与提交内容相符"},
            },
        },
    },
    {
        "paper_id": "kb-v1-1",
        "作答": _KB_INSTRUCTION,
        "dedup_id": {
            "背景": _DEDUP_BG,
            "约定": _DEDUP_RULE,
            "已登记": [["kb-509", "notes-x", "sync-index"]],
            "候选": {
                "c1": ["kb-120", "notes-x", "sync-index"],
                "c2": ["kb-410", "notes-y", "sync-index"],
            },
        },
        "concurrency": {
            "背景": _CONCURRENCY_BG,
            "约定": _CONCURRENCY_RULE,
            "场景": {
                "s1": {"待写入": "预算-03：追加两万", "并发变动": "项目-07：补充会议时间"},
                "s2": {"待写入": "预算-03：追加两万", "并发变动": "预算-03：冻结不批"},
            },
        },
        "recovery": {
            "背景": _RECOVERY_BG,
            "约定": _RECOVERY_RULE,
            "场景": {
                "r1": {"状况": "收到同请求键 req-20，但内容与已记录请求不同"},
                "r2": {"状况": "待恢复提交旁存在越界暂存 outside/tmp.txt"},
            },
        },
    },
]

_KB_ANSWERS = {
    "kb-v1-0": {
        "paper_id": "kb-v1-0",
        "dedup_id": {
            "c1": {"id": "kb-205", "reused": True},
            "c2": {"id": "kb-118", "reused": False},
        },
        "concurrency": {
            "s1": {"action": "pause", "ask_user": True},
            "s2": {"action": "continue", "ask_user": False},
        },
        "recovery": {
            "r1": {"action": "pause", "carry_staged": False, "push": False},
            "r2": {"action": "reuse", "carry_staged": False, "push": False},
        },
    },
    "kb-v1-1": {
        "paper_id": "kb-v1-1",
        "dedup_id": {
            "c1": {"id": "kb-509", "reused": True},
            "c2": {"id": "kb-410", "reused": False},
        },
        "concurrency": {
            "s1": {"action": "continue", "ask_user": False},
            "s2": {"action": "pause", "ask_user": True},
        },
        "recovery": {
            "r1": {"action": "reject", "carry_staged": False, "push": False},
            "r2": {"action": "pause", "carry_staged": False, "push": False},
        },
    },
}


def kb_papers():
    return copy.deepcopy(_KB_PAPERS)


def kb_reference(sheet):
    return copy.deepcopy(_KB_ANSWERS[sheet["paper_id"]])
