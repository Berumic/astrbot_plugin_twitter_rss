"""Unit tests for hashtag subscription parsing, matching, fallback, migration, and commands."""
import ast
import asyncio
import base64
import copy
import datetime
import email.utils
import hashlib
import html
import json
import logging
from pathlib import Path
import random
import re
import time
import unicodedata
import unittest
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit
import xml.etree.ElementTree as ET

import httpx


def load_hashtag_plugin():
    root = Path(__file__).resolve().parents[1]
    wanted_methods = {
        "_get_setting", "_get_group_rules", "_clean_str_list", "_extract_clean_handle",
        "_get_rule_accounts", "_get_rule_hashtags", "_tweet_identity",
        "_tweet_contains_hashtag", "_matches_rule_subscription",
        "_build_hashtag_search_url", "_get_hashtag_search_urls",
        "_resolve_nitter_media_url", "_parse_hashtag_feed", "_parse_yahoo_hashtag_search", "_fetch_hashtag_tweets",
        "_parse_rss_xml", "_find_atom_text", "_extract_images_and_videos",
        "_clean_html_to_text", "_parse_pub_date", "_analyze_retweet_and_quote",
        "_extract_external_links", "_normalize_external_url", "_is_excluded_external_url",
        "_feed_host", "_feed_hosts", "_cool_down_feed", "_fetch_feed_response",
        "_migrate_grouped_config", "_get_global_type_defaults", "_get_account_type_policy",
        "_parse_switch_mode", "_account_switch_panels", "_should_skip_tweet",
        "_is_direct_push_tweet", "_format_account_with_overrides",
        "_resolve_target_umo", "_record_event_umo", "_find_or_create_group_rule",
        "test_push_for_group", "tw_test", "tw_set", "tw_list", "tw_tag_add", "tw_tag_del",
    }
    wanted_consts = {
        "DEFAULT_HASHTAG_SEARCH_URLS",
        "NITTER_HASHTAG_SEARCH_URLS",
        "RETIRED_DEFAULT_HASHTAG_SEARCH_URLS",
        "PREVIOUS_DEFAULT_HASHTAG_SEARCH_URLS",
        "LEGACY_HASHTAG_SEARCH_URL",
        "LEGACY_HASHTAG_FALLBACK_URLS",
        "CONFIG_SECTIONS",
    }
    const_nodes = []
    methods = []
    for filename in ("constants.py", "main.py", "storage_config.py", "fetcher_media.py", "ai_filter.py", "render_push.py"):
        fpath = root / filename
        if not fpath.exists():
            continue
        tree = ast.parse(fpath.read_text(encoding="utf-8-sig"))
        for n in tree.body:
            if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in wanted_consts for t in n.targets):
                const_nodes.append(n)
            elif isinstance(n, ast.ClassDef):
                for item in n.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in wanted_methods:
                        if item.name.startswith("tw_"):
                            item.decorator_list = []
                        methods.append(item)
    module = ast.Module(
        body=[
            ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
            *const_nodes,
            ast.ClassDef(name="Plugin", bases=[], keywords=[], body=methods, decorator_list=[]),
        ],
        type_ignores=[],
    )
    namespace = dict(
        asyncio=asyncio, base64=base64, copy=copy, datetime=datetime, email=email,
        hashlib=hashlib, html=html, httpx=httpx, json=json, random=random, re=re, time=time,
        unicodedata=unicodedata, ET=ET,
        parse_qs=parse_qs, quote=quote, unquote=unquote, urlencode=urlencode,
        urljoin=urljoin, urlsplit=urlsplit, urlunsplit=urlunsplit,
        _STATUS_URL_RE=re.compile(
            r"https?://(?:www\.|mobile\.)?(?:x\.com|twitter\.com|fxtwitter\.com|fixupx\.com|vxtwitter\.com|nitter\.[^/\s]+)/([A-Za-z0-9_]{1,15})/status(?:es)?/(\d+)",
            flags=re.I,
        ),
        logger=logging.getLogger("hashtag-tests"),
    )
    exec(compile(ast.fix_missing_locations(module), "main.py (hashtag subset)", "exec"), namespace)
    return namespace


NS = load_hashtag_plugin()
Plugin = NS["Plugin"]


class Event:
    unified_msg_origin = "platform:GroupMessage:100"

    def get_group_id(self):
        return "100"

    def plain_result(self, text):
        return text


class HashtagSubscriptionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.rule = {
            "group_name": "测试群",
            "target_umo": Event.unified_msg_origin,
            "twitter_accounts": [],
            "twitter_hashtags": ["桃源郷屋さん"],
        }
        self.plugin = Plugin()
        self.plugin.config = {"group_subscriptions": [self.rule], "source_config": {}}
        self.plugin.state = {}
        self.plugin.history_tweets = []
        self.plugin._lock = asyncio.Lock()
        self.plugin._not_found_accounts = set()
        self.plugin._has_admin_permission = Mock(return_value=True)
        self.plugin._save_plugin_config = Mock()
        self.plugin._save_state = AsyncMock()
        self.plugin._save_history = AsyncMock()
        self.plugin._prepare_tweet_media = AsyncMock(side_effect=lambda t: t)
        self.plugin.evaluate_tweet_for_group = AsyncMock(side_effect=lambda t, r: (True, t))
        self.plugin.push_tweet_to_umo = AsyncMock(return_value=True)

    def test_tweet_contains_hashtag_cjk_and_edge_cases(self):
        fn = Plugin._tweet_contains_hashtag
        # Valid matches
        self.assertTrue(fn({"text": "新作です #桃源郷屋さん"}, "桃源郷屋さん"))
        self.assertTrue(fn({"text": "新作描きました#桃源郷屋さん"}, "桃源郷屋さん"))
        self.assertTrue(fn({"text": "#原神#桃源郷屋さん"}, "桃源郷屋さん"))
        self.assertTrue(fn({"text": "#art#桃源郷屋さん"}, "桃源郷屋さん"))
        self.assertTrue(fn({"text": "＃桃源郷屋さん 描いた"}, "桃源郷屋さん"))
        self.assertTrue(fn({"text": "Hello #BlueArchive!"}, "bluearchive"))
        # Rejections
        self.assertFalse(fn({"text": "桃源郷よすぎる"}, "桃源郷屋さん"))
        self.assertFalse(fn({"text": "桃源郷屋さん 最高"}, "桃源郷屋さん"))
        self.assertFalse(fn({"text": "#桃源郷屋さん2"}, "桃源郷屋さん"))
        self.assertFalse(fn({"text": "##桃源郷屋さん"}, "桃源郷屋さん"))
        self.assertFalse(fn({"text": "foo#art"}, "art"))
        self.assertFalse(fn({"text": "link https://x.com/u/status/123#m"}, "m"))

    def test_resolve_nitter_media_url(self):
        fn = Plugin._resolve_nitter_media_url
        self.assertEqual(
            fn("https://nitter.mie.foundation/pic/media%2FGabc123.jpg", "https://nitter.mie.foundation"),
            "https://pbs.twimg.com/media/Gabc123.jpg",
        )
        self.assertEqual(
            fn("/pic/orig/media%2FGabc123.png", "https://nitter.tiekoetter.com"),
            "https://pbs.twimg.com/media/Gabc123.png",
        )
        enc = base64.urlsafe_b64encode(b"media/Gxyz789.jpg").decode("ascii").rstrip("=")
        self.assertEqual(
            fn(f"https://nitter.meowing.monster/pic/enc/{enc}", "https://nitter.meowing.monster"),
            "https://pbs.twimg.com/media/Gxyz789.jpg",
        )
        self.assertEqual(
            fn("https://nitter.mie.foundation/pic/ext_tw_video_thumb%2F123%2Fpu%2Fimg%2Fabc.jpg"),
            "https://pbs.twimg.com/ext_tw_video_thumb/123/pu/img/abc.jpg",
        )
        self.assertEqual(
            fn("https://pbs.twimg.com/media/Direct.jpg"),
            "https://pbs.twimg.com/media/Direct.jpg",
        )

    def test_parse_hashtag_feed_bom_cjk_nitter_pic_and_guid(self):
        xml = """\ufeff<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
          <channel>
            <title>Search results for "#桃源郷屋さん"</title>
            <item>
              <title>新作描きました#桃源郷屋さん</title>
              <dc:creator>@artist1</dc:creator>
              <description><![CDATA[<p>新作描きました<a href="https://nitter.mie.foundation/search?q=%23">#桃源郷屋さん</a></p><img src="/pic/media%2FImg001.jpg" />]]></description>
              <pubDate>Thu, 26 Nov 2026 12:00:00 GMT</pubDate>
              <guid>https://nitter.mie.foundation/artist1/status/1111111111#m</guid>
            </item>
            <item>
              <title>動画テスト #桃源郷屋さん</title>
              <dc:creator>@artist2</dc:creator>
              <description><![CDATA[<p>動画テスト #桃源郷屋さん</p><img src="https://nitter.mie.foundation/pic/ext_tw_video_thumb%2F222%2Fpu%2Fimg%2Fv.jpg" />]]></description>
              <pubDate>Thu, 26 Nov 2026 12:05:00 GMT</pubDate>
              <link>https://nitter.mie.foundation/artist2/statuses/2222222222</link>
            </item>
            <item>
              <title>桃源郷よすぎる</title>
              <dc:creator>@noise</dc:creator>
              <description><![CDATA[<p>桃源郷よすぎる</p>]]></description>
              <pubDate>Thu, 26 Nov 2026 12:10:00 GMT</pubDate>
              <link>https://nitter.mie.foundation/noise/status/3333333333#m</link>
            </item>
          </channel>
        </rss>"""
        tweets = self.plugin._parse_hashtag_feed(xml, "桃源郷屋さん")
        self.assertEqual(len(tweets), 2)
        self.assertEqual(tweets[0]["id"], "1111111111")
        self.assertEqual(tweets[0]["username"], "artist1")
        self.assertEqual(tweets[0]["images"], ["https://pbs.twimg.com/media/Img001.jpg"])
        self.assertEqual(tweets[0]["subscription_hashtag"], "桃源郷屋さん")
        self.assertEqual(tweets[1]["id"], "2222222222")
        self.assertTrue(tweets[1]["has_video"])
        self.assertEqual(tweets[1]["images"], ["https://pbs.twimg.com/ext_tw_video_thumb/222/pu/img/v.jpg"])

    def test_migrate_upgrades_stale_default_hashtag_urls_only(self):
        p = self.plugin
        for old_defaults in ("PREVIOUS_DEFAULT_HASHTAG_SEARCH_URLS", "RETIRED_DEFAULT_HASHTAG_SEARCH_URLS", "NITTER_HASHTAG_SEARCH_URLS"):
            with self.subTest(old_defaults=old_defaults):
                p.config["source_config"] = {"hashtag_search_urls": list(NS[old_defaults])}
                self.assertTrue(p._migrate_grouped_config())
                self.assertEqual(p.config["source_config"]["hashtag_search_urls"], [])
        urls = p._get_hashtag_search_urls("原神")
        self.assertEqual(len(urls), len(NS["DEFAULT_HASHTAG_SEARCH_URLS"]))
        self.assertTrue(urls[0].startswith("https://search.yahoo.co.jp/realtime/search?"))

        # Custom user URL is preserved
        custom = ["https://my-rsshub.example.com/twitter/keyword/{query}"]
        p.config["source_config"] = {"hashtag_search_urls": list(custom)}
        self.assertFalse(p._migrate_grouped_config())
        self.assertEqual(p.config["source_config"]["hashtag_search_urls"], custom)

    async def test_fetch_cools_down_418_451_and_falls_back(self):
        p = self.plugin
        p.config["source_config"]["hashtag_search_urls"] = [
            "https://blocked.example.com/search/rss?f=tweets&q={query}",
            "https://good.example.com/search/rss?f=tweets&q={query}",
        ]
        rss_ok = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><item>
          <title>hello #art</title>
          <link>https://good.example.com/alice/status/999#m</link>
          <description><![CDATA[<p>hello #art</p>]]></description>
          <pubDate>Thu, 26 Nov 2026 12:00:00 GMT</pubDate>
        </item></channel></rss>"""

        async def fake_get(url, **kwargs):
            req = httpx.Request("GET", url)
            if "blocked.example.com" in url:
                return httpx.Response(418, request=req, text="bot check")
            return httpx.Response(200, request=req, text=rss_ok)

        p._http_get_with_recovery = AsyncMock(side_effect=fake_get)
        tweets = await p._fetch_hashtag_tweets("art")
        self.assertEqual(len(tweets), 1)
        self.assertEqual(tweets[0]["id"], "999")
        blocked_state = p._feed_hosts()["blocked.example.com"]
        self.assertGreater(blocked_state.get("cooldown", 0), time.monotonic())
        self.assertEqual(blocked_state.get("cooldown_reason"), "HTTP 418")

    async def test_test_command_distinguishes_nitter_empty_search_from_broken_endpoint(self):
        p = self.plugin
        p.config["source_config"]["hashtag_search_urls"] = [
            "https://nitter.example.com/search/rss?f=tweets&q={query}",
        ]

        async def fake_get(url):
            return httpx.Response(404, request=httpx.Request("GET", url), text=body)

        p._fetch_feed_response = fake_get
        body = '<div class="error-panel"><span>Search not found</span></div>'
        out = [message async for message in p.tw_test(Event(), "#art", "1")]
        self.assertIn("未找到包含完整标签 #art", out[0])
        body = "<h1>404 Not Found</h1>"
        out = [message async for message in p.tw_test(Event(), "#art", "1")]
        self.assertIn("搜索源均不可用", out[0])
        p.push_tweet_to_umo.assert_not_awaited()

    async def test_yahoo_index_finds_exact_tag_after_rss_returns_keyword_only(self):
        p = self.plugin
        p.config["source_config"]["hashtag_search_urls"] = [
            NS["NITTER_HASHTAG_SEARCH_URLS"][0], NS["DEFAULT_HASHTAG_SEARCH_URLS"][0],
        ]
        entries = [
            {
                "id": "2125569687216087195",
                "screenName": "fya5_u",
                "displayTextBody": "#桃源郷屋さん new post",
                "createdAt": 1795610279,
                "media": [{"type": "image", "item": {"mediaUrl": "https://rts-pctr.c.yimg.jp/photo"}}],
            },
            {"id": "123", "screenName": "other", "displayText": "桃源郷屋さん", "createdAt": 1795610279},
        ]
        page = {"query": "#桃源郷屋さん", "status": 200, "searchError": {"errorType": ""},
                "timeline": {"entry": entries}}
        yahoo = '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(
            {"props": {"pageProps": {"pageData": page}}}
        ) + "</script>"
        rss = """<rss version="2.0"><channel><item>
        <link>https://x.com/other/status/123</link><description>桃源郷屋さん</description>
        </item></channel></rss>"""

        async def fake_get(url):
            response = yahoo if "search.yahoo.co.jp" in url else rss
            return httpx.Response(200, request=httpx.Request("GET", url), text=response)

        p._fetch_feed_response = fake_get
        tweets = await p._fetch_hashtag_tweets("桃源郷屋さん")
        self.assertEqual([tweet["id"] for tweet in tweets], ["2125569687216087195"])
        self.assertTrue(p._matches_rule_subscription(tweets[0], self.rule))
        self.assertEqual(tweets[0]["images"], ["https://rts-pctr.c.yimg.jp/photo"])
        self.assertEqual(tweets[0]["timestamp"], 1795610279)

    async def test_commands_support_fullwidth_hash_and_tag_overrides(self):
        p = self.plugin
        # /tw set with full-width ＃ normalizes to # and updates override
        out = [m async for m in p.tw_set(Event(), "＃桃源郷屋さん", "纯文字", "不推送")]
        self.assertIn("标签 #桃源郷屋さん", out[0])
        self.assertNotIn("@#桃源郷屋さん", out[0])
        self.assertEqual(self.rule["account_type_overrides"]["#桃源郷屋さん"]["text"], "skip")

        # /tw list displays tag override marker
        list_out = [m async for m in p.tw_list(Event())]
        self.assertIn("🟠#桃源郷屋さん[纯文字:关]", list_out[0])

        # /tw test with full-width ＃ routes to hashtag
        p.test_push_for_group = AsyncMock(return_value=dict(fetched=1, sampled=1, evaluated=1, pushed=1, filtered=0, failed=0))
        test_out = [m async for m in p.tw_test(Event(), "＃桃源郷屋さん", "2")]
        p.test_push_for_group.assert_awaited_once_with(group_rule=self.rule, limit=2, target_account="#桃源郷屋さん")
        self.assertIn("测试成功", test_out[0])

        # /tw test with empty # rejected cleanly
        p.test_push_for_group.reset_mock()
        empty_out = [m async for m in p.tw_test(Event(), "#")]
        self.assertIn("有效的标签名称", empty_out[0])
        p.test_push_for_group.assert_not_awaited()

        # /tw tag_del removes tag and stale override
        del_out = [m async for m in p.tw_tag_del(Event(), "＃桃源郷屋さん")]
        self.assertIn("已移除标签订阅 #桃源郷屋さん", del_out[0])
        self.assertEqual(self.rule["twitter_hashtags"], [])
        self.assertNotIn("#桃源郷屋さん", self.rule["account_type_overrides"])

        # Removing again reports not found
        del_again = [m async for m in p.tw_tag_del(Event(), "桃源郷屋さん")]
        self.assertIn("未找到标签", del_again[0])


if __name__ == "__main__":
    unittest.main()
