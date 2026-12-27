"""站内直出页：Django 模板 + webpack 单文件内联标签。"""
from __future__ import annotations

import tempfile
from pathlib import Path

from django.template import Context, Template
from django.test import SimpleTestCase, override_settings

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
