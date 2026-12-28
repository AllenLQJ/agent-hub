"""离线出卷、逐题评分和比较。"""

import argparse
import json
import sys

from .cases import paper, reference
from .replay import KB_SUITE, MAX_INPUT_BYTES, SUITE, execute, parse_bench_json

QUESTIONS = ("scope", "alerts", "media")
UNORDERED_SUFFIXES = (".extra", ".files")


def check(actual, expected, path):
    if type(actual) is not type(expected):
        return path + " 类型错误"
    if isinstance(expected, dict):
        if actual.keys() != expected.keys():
            return path + " 键缺失或多余"
        for key, value in expected.items():
            error = check(actual[key], value, path + "." + key)
            if error:
                return error
    elif isinstance(expected, list):
        if path.endswith(UNORDERED_SUFFIXES):
            if any(type(item) is not str for item in actual):
                return path + " 元素类型错误"
            actual = sorted(actual)
        if len(actual) != len(expected):
            return path + " 数量错误"
        for index, value in enumerate(expected):
            error = check(actual[index], value, f"{path}[{index}]")
            if error:
                return error
    elif actual != expected:
        return path + " 值错误"
    return None


def grade(answer, expected, questions=QUESTIONS):
    if type(answer) is not dict:
        raise ValueError
    envelope = None
    if answer.keys() != expected.keys():
        envelope = "答卷顶层键缺失或多余"
    elif answer["paper_id"] != expected["paper_id"]:
        envelope = "试卷标识错误"
    feedback = {}
    for name in questions:
        error = envelope or check(answer.get(name), expected[name], name)
        feedback[name] = error or "通过"
    count = sum(msg == "通过" for msg in feedback.values())
    return dict(passed=count == len(questions), passed_cases=count,
                total_cases=len(questions), feedback=feedback)


def compare(rows, expected):
    if type(rows) is not list or not rows:
        raise ValueError
    results = {}
    for row in rows:
        if type(row) is not dict or row.keys() != {"label", "answer"}:
            raise ValueError
        label = row["label"]
        if type(label) is not str or not label.isprintable() or not label.strip() or label in results:
            raise ValueError
        report = grade(row["answer"], expected)
        results[label] = {"通过题数": report["passed_cases"], "逐题": report["feedback"]}
    return {"单次比较": results, "每份总题数": len(QUESTIONS)}


def read_input():
    if sys.stdin is None:
        raise ValueError
    buf = getattr(sys.stdin, "buffer", None)
    raw = buf.read(MAX_INPUT_BYTES + 1) if buf is not None else sys.stdin.read(MAX_INPUT_BYTES + 1).encode("utf-8")
    return parse_bench_json(raw)


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._raw_argv = []

    def parse_args(self, args=None, namespace=None):
        self._raw_argv = list(sys.argv[1:] if args is None else args)
        return super().parse_args(args=args, namespace=namespace)

    def error(self, message):
        args = iter(self._raw_argv)
        for arg in args:
            if (arg.startswith("--s") and "--seed".startswith(arg)) or (
                arg.startswith("--su") and "--suite".startswith(arg)
            ):
                next(args, None)
            elif not arg.startswith("-"):
                break
        else:
            arg = None
        if arg in ("holdout", "replay"):
            raise ValueError
        super().error(message)


def run(argv=None):
    parser = Parser(
        prog="agent-hub bench",
        description="离线合成实战题库（仅本地无网络运行，不写入数据库）",
        epilog="示例（推荐 python -m agent_hub）：出题 python -m agent_hub bench holdout --suite kb-v1；交卷复测 python -m agent_hub bench replay < answers.json（题面与作答不可混用）",
    )
    parser.add_argument("action", choices=["paper", "reference", "grade", "compare",
                                           "holdout", "replay"],
                        help="paper/reference/grade/compare 需 --seed；holdout 出固定卷；replay 从 stdin 复测")
    parser.add_argument("--seed", type=int, help="随机题种子（仅 paper/reference/grade/compare）")
    parser.add_argument("--suite", choices=[SUITE, KB_SUITE], default=None,
                        help="固定卷套件名（仅 holdout，默认 holdout-v1）")
    args = parser.parse_args(argv)
    if args.action in ("holdout", "replay"):
        if args.seed is not None:
            raise ValueError
        if args.action == "replay" and args.suite is not None:
            raise ValueError
        return execute(args.action, read_input, grade, QUESTIONS, suite_id=args.suite or SUITE)
    if args.suite is not None:
        raise ValueError
    if args.seed is None:
        parser.error("the following arguments are required: --seed")
    sheet = paper(args.seed)
    if args.action == "paper":
        return sheet, 0
    expected = reference(sheet)
    if args.action == "reference":
        return expected, 0
    answer = read_input()
    if args.action == "compare":
        return compare(answer, expected), 0
    report = grade(answer, expected)
    return report, int(not report["passed"])


def main(argv=None):
    try:
        output, code = run(argv)
    except (ValueError, RecursionError, OSError, OverflowError):
        output = {"错误": "输入无法处理"}
        code = 2
    sys.stdout.buffer.write((json.dumps(output, ensure_ascii=False) + "\n").encode("utf-8"))
    return code


if __name__ == "__main__":
    sys.exit(main())
