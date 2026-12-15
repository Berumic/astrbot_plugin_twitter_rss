"""Unit tests for modular split, template rendering, dark theme trimming, palette calibration, and font cache."""

from __future__ import annotations

import colorsys
import json
import pathlib
import sys
import tempfile
import unittest

import jinja2
from PIL import Image

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from astrbot_plugin_twitter_rss.constants import MACARON_PALETTES
from astrbot_plugin_twitter_rss.palette import (
    _extract_macaron_palette_from_image_sync,
    _load_html_template,
)
from test_command_scope import Plugin


class VisualAndModuleTests(unittest.TestCase):
    def test_template_loader_reads_disk_templates(self):
        card = _load_html_template("tweet_card.html")
        digest = _load_html_template("daily_digest.html")
        self.assertIn("theme-dark", card)
        self.assertIn("digest-footer", digest)

    def test_tweet_card_themes_video_and_verified_badge(self):
        env = jinja2.Environment(autoescape=True)
        tmpl = env.from_string(_load_html_template("tweet_card.html"))
        light_html = tmpl.render(
            card_theme="light",
            author_name="Artist",
            author_initial="A",
            username="artist",
            is_verified=False,
            has_video=True,
            subscription_hashtag="插画",
            orig_body="hello",
            orig_tags=["#插画"],
            translated_body="你好",
            translated_tags=["#插画"],
            display_images=["1.jpg", "2.jpg", "3.jpg"],
            pub_date="2026-12-15 15:00",
        )
        self.assertIn('class="theme-light"', light_html)
        self.assertNotIn('<span class="verified-badge">', light_html)
        self.assertIn("video-play-overlay", light_html)
        self.assertIn("count-3", light_html)
        self.assertIn("#插画", light_html)

        dark_html = tmpl.render(
            card_theme="dark",
            author_name="Official",
            author_initial="O",
            username="official",
            is_verified=True,
            has_video=False,
            orig_body="dark mode",
            pub_date="2026-12-15 15:05",
        )
        dark_body = dark_html.split("<body>", 1)[1]
        self.assertIn('class="theme-dark"', dark_html)
        self.assertIn('<span class="verified-badge">', dark_body)
        self.assertNotIn("video-play-overlay", dark_body)

    def test_dark_mode_trim_preserves_dark_card_body(self):
        # 20x20 dark card (#15202b) wrapped by 4px sentinel border (#010101)
        with tempfile.TemporaryDirectory() as folder:
            img_path = pathlib.Path(folder) / "dark_card.png"
            im = Image.new("RGB", (28, 28), (1, 1, 1))
            for y in range(4, 24):
                for x in range(4, 24):
                    im.putpixel((x, y), (21, 32, 43))
            im.save(img_path)

            Plugin._trim_rendered_image_sync(str(img_path), dark_mode=True)
            with Image.open(img_path) as out:
                self.assertEqual(out.size, (20, 20))
                self.assertEqual(out.getpixel((10, 10)), (21, 32, 43))

    def test_yellow_green_macaron_accent_is_darkened_for_contrast(self):
        with tempfile.TemporaryDirectory() as folder:
            img_path = pathlib.Path(folder) / "yellow.png"
            # Pure warm yellow image (H ~ 0.16)
            Image.new("RGB", (64, 64), (245, 225, 45)).save(img_path)
            pal = _extract_macaron_palette_from_image_sync(str(img_path), MACARON_PALETTES[0])
            r, g, b = [int(x.strip()) for x in pal["accent_rgb"].split(",")]
            _, lightness, _ = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
            self.assertLessEqual(lightness, 0.39)

    def test_font_css_is_cached(self):
        css1 = Plugin._render_font_css()
        css2 = Plugin._render_font_css()
        self.assertIs(css1, css2)

    def test_sanitize_schema_strips_runtime_accounts(self):
        from astrbot_plugin_twitter_rss.scripts.sanitize_schema import sanitize_schema

        raw = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        cleaned = sanitize_schema(raw)
        sw_items = cleaned["group_subscriptions"]["templates"]["group_rule"]["items"]["account_switches"]["items"]
        self.assertEqual(sw_items["account"]["options"], [])
        self.assertFalse(any(k.startswith("ov_") for k in sw_items))


if __name__ == "__main__":
    unittest.main()
