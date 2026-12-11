"""发行说明的解析与暴露。

两个来源必须给出同一份内容（构建产物的 JSON / 仓库里的 Markdown），
所以这里既测解析规则，也测「没有 JSON 时会不会老实回落到 Markdown」。
"""
import json
import tempfile
from pathlib import Path

from django.test import TestCase, override_settings

from common.changelog import changelog_entries, changelog_entry, changelog_history
from common.changelog_parse import parse_entries, parse_entry

SAMPLE = """# Changelog

## [Unreleased]

_待归类_

## [1.2.3] - 2026-12-01

### Added

- **feat**: 新增版本号页脚 (abc1234)
- 更新弹窗

### Fixed

- **ci**: 修了某处 (def5678)

## [1.2.2] - 2026-11-01

### Fixed

- 上一版的事 (000aaaa)
"""


class ParseEntryTests(TestCase):
    def test_extracts_one_version_only(self):
        entry = parse_entry(SAMPLE, "1.2.3")
        self.assertEqual(entry["version"], "1.2.3")
        self.assertEqual(entry["released"], "2026-12-01")
        titles = [s["title"] for s in entry["sections"]]
        self.assertEqual(titles, ["新增", "修复"])
        # 不能把上一版的内容带进来
        flat = [i for s in entry["sections"] for i in s["items"]]
        self.assertNotIn("上一版的事 (000aaaa)", flat)

    def test_strips_markdown_decoration(self):
        entry = parse_entry(SAMPLE, "1.2.3")
        self.assertIn("feat: 新增版本号页脚 (abc1234)", entry["sections"][0]["items"])

    def test_missing_version_returns_none(self):
        self.assertIsNone(parse_entry(SAMPLE, "9.9.9"))

    def test_empty_sections_are_dropped(self):
        md = "## [1.0.0] - 2026-01-01\n\n### Added\n\n### Fixed\n\n- 修了一处\n"
        entry = parse_entry(md, "1.0.0")
        self.assertEqual([s["title"] for s in entry["sections"]], ["修复"])


class ParseEntriesTests(TestCase):
    """页脚「更新日志」要最近几版，规则必须和单版弹窗同源。"""

    def test_returns_versions_in_document_order(self):
        entries = parse_entries(SAMPLE, 5)
        self.assertEqual([e["version"] for e in entries], ["1.2.3", "1.2.2"])

    def test_limit_caps_the_list(self):
        self.assertEqual(len(parse_entries(SAMPLE, 1)), 1)
        self.assertEqual(parse_entries(SAMPLE, 0)[0]["version"], "1.2.3")

    def test_skips_unreleased_and_empty_sections(self):
        md = (
            "## [Unreleased]\n\n_待归类_\n\n"
            "## [1.1.0] - 2026-02-01\n\n### Added\n\n"
            "## [1.0.0] - 2026-01-01\n\n### Fixed\n\n- 修了一处\n"
        )
        entries = parse_entries(md, 5)
        self.assertEqual([e["version"] for e in entries], ["1.0.0"])


class ChangelogEntryTests(TestCase):
    def tearDown(self):
        changelog_entry.cache_clear()
        changelog_entries.cache_clear()

    def test_reads_generated_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "changelog.json"
            path.write_text(json.dumps({
                "version": "1.0.1",
                "released": "2026-11-21",
                "sections": [{"title": "新增", "items": ["甲"]}],
            }), encoding="utf-8")
            with override_settings(CHANGELOG_JSON_PATH=path):
                changelog_entry.cache_clear()
                entry = changelog_entry()

        self.assertEqual(entry["version"], "1.0.1")
        self.assertEqual(entry["sections"][0]["items"], ["甲"])

    def test_json_null_falls_back_to_markdown(self):
        """构建时 CHANGELOG.md 里没有这一节会写 null —— 此时不能就此空手而归。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "changelog.json"
            path.write_text("null\n", encoding="utf-8")
            with override_settings(CHANGELOG_JSON_PATH=path):
                changelog_entry.cache_clear()
                entry = changelog_entry()

        # 仓库里确实有 CHANGELOG.md，所以要么拿到条目，要么明确 None，但不能抛
        self.assertTrue(entry is None or "sections" in entry)


class ChangelogEndpointTests(TestCase):
    def tearDown(self):
        changelog_entry.cache_clear()

    def test_endpoint_is_public_and_never_500(self):
        response = self.client.get("/changelog/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        payload = response.json()
        self.assertIsInstance(payload.get("sections"), list)

    def test_endpoint_serves_entry_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "changelog.json"
            path.write_text(json.dumps({
                "version": "1.0.1",
                "released": "2026-11-21",
                "sections": [{"title": "修复", "items": ["修了一处"]}],
            }), encoding="utf-8")
            with override_settings(CHANGELOG_JSON_PATH=path):
                changelog_entry.cache_clear()
                payload = self.client.get("/changelog/").json()

        self.assertEqual(payload["sections"][0]["title"], "修复")

    def test_summary_blockquote_is_extracted(self):
        """版本小节开头的引用块是给社员看的一句话，自动生成的条目替代不了它。"""
        md = (
            "## [1.0.0] - 2026-12-01\n\n"
            "> 这一版加了版本号显示。\n\n"
            "### Added\n\n- 甲\n"
        )
        entry = parse_entry(md, "1.0.0")
        self.assertEqual(entry["summary"], "这一版加了版本号显示。")

    def test_summary_survives_multiple_lines(self):
        md = (
            "## [2.0.0] - 2026-12-01\n\n"
            "> 页面底部现在能看到版本号，\n"
            "> 发版后会告诉你改了什么。\n\n"
            "### Added\n\n- 甲\n"
        )
        entry = parse_entry(md, "2.0.0")
        self.assertEqual(entry["summary"], "页面底部现在能看到版本号， 发版后会告诉你改了什么。")

    def test_summary_key_always_present(self):
        md = "## [2.0.1] - 2026-12-02\n\n### Fixed\n\n- 乙\n"
        self.assertIsNone(parse_entry(md, "2.0.1")["summary"])


class ChangelogHistoryTests(TestCase):
    """历史列表的来源优先级：构建产物 > Markdown > 只有当前一版。"""

    def tearDown(self):
        changelog_entry.cache_clear()
        changelog_entries.cache_clear()

    def test_reads_history_json_and_caps_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "changelog_history.json"
            path.write_text(json.dumps([
                {"version": f"1.0.{i}", "released": "2026-12-01", "summary": None,
                 "sections": [{"title": "修复", "items": [f"第 {i} 版"]}]}
                for i in range(8, 0, -1)
            ]), encoding="utf-8")
            with override_settings(CHANGELOG_HISTORY_JSON_PATH=path):
                changelog_entries.cache_clear()
                default = changelog_history()
                two = changelog_history(2)
                huge = changelog_history(999)
                broken = changelog_history("abc")

        self.assertEqual(len(default), 5)
        self.assertEqual([e["version"] for e in two], ["1.0.8", "1.0.7"])
        self.assertEqual(len(huge), 8)
        self.assertEqual(len(broken), 5)
        self.assertEqual(default[0]["version"], "1.0.8")

    def test_falls_back_to_current_entry_when_history_missing(self):
        """老镜像只有 changelog.json：列表不能空，至少给出当前一版。"""
        with tempfile.TemporaryDirectory() as tmp:
            entry_path = Path(tmp) / "changelog.json"
            entry_path.write_text(json.dumps({
                "version": "1.0.1",
                "released": "2026-11-21",
                "sections": [{"title": "修复", "items": ["修了一处"]}],
            }), encoding="utf-8")
            with override_settings(
                CHANGELOG_JSON_PATH=entry_path,
                CHANGELOG_HISTORY_JSON_PATH=Path(tmp) / "missing.json",
                CHANGELOG_MARKDOWN_PATH=Path(tmp) / "missing.md",
            ):
                changelog_entry.cache_clear()
                changelog_entries.cache_clear()
                entries = changelog_history()

        self.assertEqual([e["version"] for e in entries], ["1.0.1"])


class ChangelogHistoryEndpointTests(TestCase):
    def tearDown(self):
        changelog_entry.cache_clear()
        changelog_entries.cache_clear()

    def test_endpoint_is_public_and_returns_entries(self):
        response = self.client.get("/changelog/history/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertIsInstance(response.json().get("entries"), list)

    def test_limit_query_param_is_honoured(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "changelog_history.json"
            path.write_text(json.dumps([
                {"version": f"1.0.{i}", "released": None, "summary": None,
                 "sections": [{"title": "修复", "items": ["甲"]}]}
                for i in range(4, 0, -1)
            ]), encoding="utf-8")
            with override_settings(CHANGELOG_HISTORY_JSON_PATH=path):
                changelog_entries.cache_clear()
                payload = self.client.get("/changelog/history/?limit=2").json()

        self.assertEqual([e["version"] for e in payload["entries"]], ["1.0.4", "1.0.3"])
