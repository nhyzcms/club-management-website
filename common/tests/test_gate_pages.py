"""站内直出页：Django 模板 + webpack 单文件内联标签 + 觉之瞳主题。"""
from __future__ import annotations

import html
import json
import random
import re
import tempfile
from pathlib import Path

from django.template import Context, Template
from django.template.loader import render_to_string
from django.test import SimpleTestCase, override_settings

from common import satori
from common.gate_pages import format_duration, wait_text


class DurationFormatTest(SimpleTestCase):
    def test_format_duration(self):
        self.assertEqual(format_duration(0), "0 秒")
        self.assertEqual(format_duration(45), "45 秒")
        self.assertEqual(format_duration(60), "1 分钟")
        self.assertEqual(format_duration(125), "2 分 5 秒")
        self.assertEqual(format_duration(3600), "1 小时")
        self.assertEqual(format_duration(3660), "1 小时 1 分钟")

    def test_wait_text(self):
        self.assertEqual(wait_text(None), "请稍后再试")
        self.assertEqual(wait_text(0), "请稍后再试")
        self.assertEqual(wait_text(30), "约 30 秒后")


class GateBundleTagTest(SimpleTestCase):
    TEMPLATE = Template("{% load gate_assets %}{% gate_bundle %}")

    def test_missing_bundle_renders_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(GATE_BUNDLE_DIR=Path(tmp) / "none"):
                rendered = self.TEMPLATE.render(Context({}))
        self.assertEqual(rendered.strip(), "")

    def test_inlines_single_bundle_and_escapes_closing_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "gate.abcdef0123456789.js"
            bundle.write_text(
                'window.__gate=1;var s="</script>";crypto.subtle.digest("SHA-256", b);',
                encoding="utf-8",
            )
            with override_settings(GATE_BUNDLE_DIR=Path(tmp)):
                rendered = self.TEMPLATE.render(Context({}))
        self.assertTrue(rendered.startswith("<script>"))
        self.assertIn("crypto.subtle.digest", rendered)
        self.assertIn("<\\/script>", rendered)
        self.assertNotIn('"</script>"', rendered)


class SatoriThemeDataTest(SimpleTestCase):
    """觉之瞳 × 古明地觉：台词池与二创插画署名数据。"""

    def test_line_pools_cover_every_page_and_state(self):
        for kind, states in satori.SATORI_LINES.items():
            pools = satori.line_pools(kind)
            self.assertEqual(set(pools), set(states), kind)
            for state, lines in pools.items():
                self.assertTrue(lines, f"{kind}.{state} 台词池为空")
                self.assertTrue(all(isinstance(x, str) and x.strip() for x in lines))
                self.assertEqual(len(lines), len(set(lines)), f"{kind}.{state} 有重复台词")
        # 每个页面都至少有一组「等待/初见」和一组「就绪/成功」替换台词，避免审美疲劳
        for kind in ("throttled", "banned", "common", "login"):
            self.assertIn("ready", satori.SATORI_LINES[kind])
            self.assertGreaterEqual(len(satori.line_pools(kind)["ready"]), 5)
        self.assertGreaterEqual(len(satori.line_pools("challenge")["success"]), 5)

    def test_pick_line_respects_exclude(self):
        rng = random.Random(7)
        pool = satori.SATORI_LINES["challenge"]["greet"]
        exclude = pool[0]
        for _ in range(20):
            self.assertNotEqual(satori.pick_line("challenge", "greet", exclude=exclude, rng=rng), exclude)

    def test_lines_do_not_leak_policy_parameters(self):
        joined = "\n".join(
            line for states in satori.SATORI_LINES.values() for lines in states.values() for line in lines
        )
        for needle in ("30 分钟", "4,096", "4096", "r9_score", "难度"):
            self.assertNotIn(needle, joined)

    def test_art_metadata_complete(self):
        for kind in ("challenge", "banned", "throttled", "common", "login"):
            art = satori.art_info(kind)
            for key in ("artist", "title", "pixiv_id", "alt", "stamp"):
                self.assertTrue(art[key], f"{kind}.{key}")
            self.assertRegex(art["pixiv_id"], r"^\d+$")


class GateThemeTemplateTest(SimpleTestCase):
    """觉之瞳主题：气泡组件、二创署名组件与公共壳。"""

    def test_satori_bubble_tag_injects_random_line_and_pools(self):
        rendered = Template("{% load gate_assets %}{% satori_bubble 'challenge' 'greet' %}").render(Context({}))
        self.assertIn('class="gate-oracle"', rendered)
        self.assertIn("古明地 觉", rendered)
        self.assertIn("地灵殿主人", rendered)
        self.assertIn('id="satori-line"', rendered)
        match = re.search(r'data-satori-pools="([^"]*)"', rendered)
        assert match is not None
        pools = json.loads(html.unescape(match.group(1)))
        self.assertIn("greet", pools)
        self.assertIn("reading", pools)
        self.assertIn("success", pools)
        line_match = re.search(r'id="satori-line"[^>]*>([^<]+)</p>', rendered)
        assert line_match is not None
        self.assertIn(html.unescape(line_match.group(1)).strip(), pools["greet"])

    def test_satori_art_tag_credits_artist_and_stamp(self):
        rendered = Template("{% load gate_assets %}{% satori_art 'challenge' %}").render(Context({}))
        self.assertIn("gate-art--challenge", rendered)
        self.assertIn("花夜（はなや）", rendered)
        self.assertIn("https://www.pixiv.net/artworks/109149355", rendered)
        self.assertIn("Pixiv #109149355", rendered)
        self.assertIn(">验证<", rendered)
        self.assertIn('role="img"', rendered)
        self.assertIn("第三只眼", rendered)

    def test_base_brand_and_credit(self):
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(GATE_BUNDLE_DIR=Path(tmp) / "none"):
                html_doc = render_to_string("common/gate/base.html", {})
        self.assertIn("访问提示 · 觉之瞳", html_doc)
        self.assertIn("SATORI EYE", html_doc)
        self.assertNotIn("读心风控", html_doc)
        self.assertIn("gate-satori-theme", html_doc)
        self.assertIn("古明地觉", html_doc)
        self.assertIn("同人插画版权归各画师所有", html_doc)
        self.assertIn("© ZUN", html_doc)
        self.assertIn('data-theme="light"', html_doc)
