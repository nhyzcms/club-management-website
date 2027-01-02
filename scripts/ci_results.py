"""Reject empty or incomplete test runs even if a test process exited zero."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re


def django(log):
    summaries = re.findall(r"^Ran (\d+) tests? in .+$", log, re.M)
    outcomes = re.findall(r"^(OK|FAILED)(?: \((.*)\))?\s*$", log, re.M)
    if not summaries or not outcomes or outcomes[-1][0] != "OK":
        raise ValueError("Django 测试缺少成功结论")
    total = int(summaries[-1])
    discovered = re.findall(r"Found (\d+) test(?:s|\(s\))?\.", log)
    if discovered and int(discovered[-1]) != total:
        raise ValueError("Django 发现与执行的用例数量不一致")
    skipped = re.search(r"\bskipped=(\d+)", outcomes[-1][1])
    if total <= (int(skipped[1]) if skipped else 0):
        raise ValueError("Django 没有实际执行的用例")
    return total


def cases(report, browser, *, completed):
    if report["errors"]:
        raise ValueError(f"{browser} 存在全局错误")
    found = Counter()

    def visit(suite):
        for spec in suite.get("specs", []):
            for test in spec["tests"]:
                if test["projectName"] not in ("setup", browser):
                    raise ValueError("浏览器项目与报告不匹配")
                if completed and (
                    test["status"] != "expected" or test["expectedStatus"] != "passed"
                    or not test["results"] or any(r["status"] != "passed" for r in test["results"])
                ):
                    raise ValueError(f"{browser} 未通过或跳过了 {spec['title']}")
                found[test["projectName"], spec["id"]] += 1
        for child in suite.get("suites", []):
            visit(child)

    visit(report)
    if not any(project == browser for project, _ in found):
        raise ValueError(f"{browser} 没有业务用例")
    return found


def verify(browser, directory):
    def load(name):
        return json.loads((directory / name).read_text(encoding="utf-8"))

    planned = cases(load("plan.json"), browser, completed=False)
    actual = cases(load("results.json"), browser, completed=True)
    if planned != actual:
        raise ValueError(f"{browser} 实际用例与发现清单不一致")
    return sum(n for (project, _), n in actual.items() if project == browser)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("suite", choices=["django", "chromium", "firefox", "webkit"])
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    if args.suite == "django":
        django(args.path.read_text(encoding="utf-8"))
    else:
        print(f"{args.suite}: {verify(args.suite, args.path)} 个业务用例通过")
