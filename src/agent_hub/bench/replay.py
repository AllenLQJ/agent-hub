"""固定卷复测。只从本模块旁的冻结夹具或内建虚构题面构建评分基准。"""

from hashlib import sha256
import json
import math
from pathlib import Path
import re

from .cases import KB_QUESTIONS, kb_papers, kb_reference, reference

SUITE = "holdout-v1"
KB_SUITE = "kb-v1"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "holdout-v1.json"
PAPER_HASH = "38207d789f4ae1523d55a7ab9c5e17c38d9ef47202ec4e80ddb170c9d64191d0"
ANSWER_HASH = "4b1a8242b3633e6969fa1a0b710c9104dbd454b16dfb7b36770c39bc3e6d5fea"
KB_PAPER_HASH = "2457d756c6399a705ee024438f7cef6dfd0886f7cc48c858f80e9c612e3a0a6b"
KB_ANSWER_HASH = "578f4da36824f09a3fbccd382b755a693f9050c2291663d9d766299b627936a7"
MAX_INPUT_BYTES = 1024 * 1024


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError
        obj[key] = value
    return obj


def finite(token):
    value = float(token)
    if not math.isfinite(value):
        raise ValueError
    return value


def check_depth(value, depth=0):
    if isinstance(value, (dict, list)):
        if depth >= 64:
            raise ValueError
        for child in value.values() if isinstance(value, dict) else value:
            check_depth(child, depth + 1)


def parse_bench_json(raw_bytes):
    if len(raw_bytes) > MAX_INPUT_BYTES:
        raise ValueError
    text = raw_bytes.decode("utf-8")
    data = json.loads(text, object_pairs_hook=unique_object,
                      parse_constant=finite, parse_float=finite)
    check_depth(data)
    return data


def _canon_hash(value):
    canonical = json.dumps(value, sort_keys=True, ensure_ascii=False,
                           separators=(",", ":"), allow_nan=False)
    return sha256(canonical.encode()).hexdigest()


def baseline(suite_id=SUITE):
    if suite_id == KB_SUITE:
        papers = kb_papers()
        if _canon_hash(papers) != KB_PAPER_HASH:
            raise ValueError
        answers = [kb_reference(sheet) for sheet in papers]
        if _canon_hash(answers) != KB_ANSWER_HASH:
            raise ValueError
        return papers, {answer["paper_id"]: answer for answer in answers}
    if suite_id != SUITE:
        raise ValueError
    raw = FIXTURE.read_bytes()
    if sha256(raw).hexdigest() != PAPER_HASH:
        raise ValueError
    papers = json.loads(raw.decode("utf-8"))
    answers = [reference(sheet) for sheet in papers]
    if _canon_hash(answers) != ANSWER_HASH:
        raise ValueError
    return papers, {answer["paper_id"]: answer for answer in answers}


def validate(row, labels, expected):
    required = {"label", "model", "answers"}
    if type(row) is not dict or row.keys() - {"elapsed_ms"} != required:
        raise ValueError
    for field in ("label", "model"):
        value = row[field]
        if type(value) is not str or not value.isprintable() or not value.strip() or len(value) > 200:
            raise ValueError
    if row["label"] in labels:
        raise ValueError
    labels.add(row["label"])
    if "elapsed_ms" in row:
        elapsed = row["elapsed_ms"]
        if type(elapsed) is not int or elapsed < 0:
            raise ValueError
    if type(row["answers"]) is not list:
        raise ValueError
    indexed = {}
    for answer in row["answers"]:
        if type(answer) is not dict:
            raise ValueError
        pid = answer.get("paper_id")
        if type(pid) is not str or pid not in expected or pid in indexed:
            raise ValueError
        indexed[pid] = answer
    return indexed


def _score_runs(data, grade, questions_by_suite):
    if type(data) is not dict or data.keys() != {"suite_id", "runs"}:
        raise ValueError
    suite_id = data["suite_id"]
    if type(suite_id) is not str or suite_id not in questions_by_suite:
        raise ValueError
    if type(data["runs"]) is not list or not 1 <= len(data["runs"]) <= 8:
        raise ValueError

    questions = questions_by_suite[suite_id]
    _, expected = baseline(suite_id)
    labels = set()
    runs = []
    order = [(pid, name) for pid in expected for name in questions]
    previous = None
    for row in data["runs"]:
        answers = validate(row, labels, expected)
        run = {key: value for key, value in row.items() if key != "answers"}
        passed = set()
        errors = {}
        counts = dict.fromkeys(questions, 0)
        for pid, standard in expected.items():
            if pid not in answers:
                continue
            feedback = grade(answers[pid], standard, questions=questions)["feedback"]
            for name, message in feedback.items():
                if message == "通过":
                    counts[name] += 1
                    passed.add((pid, name))
                else:
                    errors.setdefault(pid, {})[name] = message
        run.update(passed_papers=len(answers) - len(errors), passed_cases=len(passed),
                   by_question=counts, missing=[pid for pid in expected if pid not in answers],
                   errors=errors)
        if previous is not None:
            run["improved"] = [key for key in order if key in passed and key not in previous]
            run["regressed"] = [key for key in order if key in previous and key not in passed]
        runs.append(run)
        previous = passed
    success = all(run["passed_papers"] == len(expected) for run in runs)
    result = dict(suite_id=suite_id, passed=success, runs=runs)
    return result, int(not success), len(expected), len(order)


def execute(action, read_input, grade, questions, suite_id=SUITE):
    if action == "holdout":
        papers, _ = baseline(suite_id)
        return dict(suite_id=suite_id, papers=papers), 0
    data = read_input()
    result, code, _, _ = _score_runs(data, grade, {SUITE: questions, KB_SUITE: KB_QUESTIONS})
    return result, code


def score_bench_bytes(raw_bytes):
    from . import QUESTIONS, grade
    data = parse_bench_json(raw_bytes)
    result, _, total_papers, total_cases = _score_runs(
        data, grade, {SUITE: QUESTIONS, KB_SUITE: KB_QUESTIONS}
    )
    return {
        "synthetic": True,
        "note": "合成离线题库本地重评分（演练非实绩，不计入真实统计或派工建议）",
        "suite_id": result["suite_id"],
        "passed": result["passed"],
        "total_papers": total_papers,
        "total_cases": total_cases,
        "ranking_status": "insufficient_samples",
        "ranking_note": "当前样本不足，不作排名",
        "runs": result["runs"],
    }


def _clean_tag(text, limit=36):
    cleaned = re.sub(r"\s+", " ", "".join(ch for ch in str(text) if ch.isprintable())).strip()
    if len(cleaned) > limit:
        return cleaned[:limit - 1] + "…"
    return cleaned or "-"


def _fmt_items(items, limit=6):
    if len(items) <= limit:
        return ", ".join(items)
    return ", ".join(items[:limit]) + f" 等共{len(items)}项"


def render_bench_summary(summary):
    lines = [
        f"[合成演练非实绩] 离线题库 {summary['suite_id']} 本地重评分"
        "（当前样本不足，不作排名；不影响真实统计与派工建议）"
    ]
    prev_cases = None
    for run in summary["runs"]:
        label = _clean_tag(run["label"])
        model = _clean_tag(run["model"])
        wrong = [f"{pid}:{q}" for pid, qmap in run["errors"].items() for q in qmap]
        wrong.extend(f"{pid}:缺卷" for pid in run["missing"])
        parts = [
            f"  {label} ({model})  通过 {run['passed_cases']}/{summary['total_cases']}"
            f"（整卷 {run['passed_papers']}/{summary['total_papers']}）"
        ]
        parts.append("错题: " + (_fmt_items(wrong) if wrong else "无"))
        regressed = run.get("regressed") or []
        improved = run.get("improved") or []
        if regressed:
            tag = "同分退步" if prev_cases is not None and run["passed_cases"] == prev_cases else "退步"
            parts.append(f"{tag}: " + _fmt_items([f"{pid}:{q}" for pid, q in regressed], 4))
        if improved:
            parts.append("改善: " + _fmt_items([f"{pid}:{q}" for pid, q in improved], 4))
        lines.append("  ".join(parts))
        prev_cases = run["passed_cases"]
    return "\n".join(lines)
