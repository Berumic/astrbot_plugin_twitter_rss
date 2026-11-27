"""Exercise actual plugin methods without starting AstrBot or making network calls."""
import ast
import asyncio
import base64
import copy
import datetime
import hashlib
import html
import email.utils
import xml.etree.ElementTree as ET
import logging
import json
import pathlib
import tempfile
from pathlib import Path
import random
import re
import time
import unicodedata
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit, quote
import unittest
import httpx
from furigana import annotate_original
from unittest.mock import AsyncMock, Mock, patch


def load_plugin_methods():
    tree = ast.parse((Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8-sig"))
    wanted = {
        "_get_setting", "_get_group_rules", "_clean_str_list", "_extract_clean_handle",
        "_get_rule_accounts", "_get_rule_hashtags", "_tweet_identity", "_tweet_contains_hashtag", "_resolve_target_umo",
        "_record_event_umo", "_find_or_create_group_rule", "check_all_accounts",
        "test_push_for_group", "tw_test", "tw_check", "run_daily_digest", "_matches_rule_subscription",
        "_render_font_css", "push_tweet_to_umo", "_send_to_umo", "_should_send_original_images", "_tweet_external_links", "_is_non_retryable_delivery_error", "_is_unsupported_rich_media_error",
        "_extract_direct_tweet_url", "_build_tweet_from_status_url",
        "_get_hashtag_search_urls", "_build_hashtag_search_url", "_fetch_hashtag_tweets",
        "_migrate_grouped_config", "_parse_rss_xml", "_parse_hashtag_feed", "_analyze_retweet_and_quote", "_clean_html_to_text",
        "_extract_images_and_videos", "_parse_pub_date", "_extract_external_links",
        "_prepare_tweet_media", "_fetch_video_details_from_feed", "_extract_media_from_fx_dict",
        "_download_video_cached",
        "_migrate_group_read_state",
        "_validate_rendered_image_sync", "_render_html_to_image", "_http_get_with_recovery",
        "_init_http_client", "_normalize_proxy_url", "_fetch_feed_response", "_feed_host",
        "_feed_hosts", "_cool_down_feed",
        "_digest_tick", "_set_account_unavailable", "tw_list",
        "_account_availability_suffix", "_ingest_account_switches_from_rules",
        "_account_switch_panels", "_format_override_summary", "_parse_switch_mode",
        "_get_ai_prompt", "_evaluate_vision_for_group", "_evaluate_text_for_group",
        "_normalize_translated_tags", "_extract_json_dict",
    }
    original = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TwitterRssPlugin")
    methods = [n for n in original.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in wanted]
    for method in methods:
        if method.name.startswith("tw_"):
            method.decorator_list = []
    sections = next(n for n in tree.body if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "CONFIG_SECTIONS" for t in n.targets))
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
                             *[n for n in tree.body if isinstance(n, ast.Assign) and any(
                                 isinstance(t, ast.Name) and t.id in {
                                     "DEFAULT_HASHTAG_SEARCH_URLS", "LEGACY_HASHTAG_SEARCH_URL", "LEGACY_HASHTAG_FALLBACK_URLS",
                                 } for t in n.targets)],
                             ast.ClassDef(name="Plugin", bases=[], keywords=[], body=methods, decorator_list=[])], type_ignores=[])
    prompt_defaults = next(n for n in tree.body if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "AI_PROMPT_DEFAULTS" for t in n.targets))
    status_pattern = next(n for n in tree.body if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_STATUS_URL_RE" for t in n.targets))
    namespace = dict(unicodedata=unicodedata, ET=ET, html=html, email=email, _STATUS_URL_RE=re.compile(ast.literal_eval(status_pattern.value.args[0]), re.I), asyncio=asyncio, copy=copy, random=random, re=re, base64=base64, hashlib=hashlib, httpx=httpx, json=json,
                     AI_PROMPT_DEFAULTS=ast.literal_eval(prompt_defaults.value),
                     annotate_original=annotate_original,
                     __file__=str(Path(__file__).resolve().parents[1] / "main.py"),
                     TWEET_CARD_TMPL="tweet-template",
                     time=time, datetime=datetime, pathlib=pathlib,
                     MACARON_PALETTES=[{}], DAILY_DIGEST_TMPL="digest-template",
                     _clean_digest_text=lambda text, **kwargs: text,
                     _compute_harmonious_digest_theme=lambda items, theme: (theme, theme, theme),
                     MessageChain=lambda items: items,
                     logger=logging.getLogger("scope-tests"), CONFIG_SECTIONS=ast.literal_eval(sections.value), urlsplit=urlsplit, quote=quote)
    exec(compile(ast.fix_missing_locations(module), "main.py (extracted methods)", "exec"), namespace)
    return namespace["Plugin"]


Plugin = load_plugin_methods()


class Event:
    unified_msg_origin = "platform:GroupMessage:A"

    def get_group_id(self):
        return "A"

    def plain_result(self, text):
        return text


class CommandScopeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.rule = dict(group_name="A", target_umo=Event.unified_msg_origin,
                         twitter_accounts=["alice", "bob", "carol", "dave"], twitter_hashtags=["art"])
        self.other = dict(group_name="B", target_umo="platform:GroupMessage:B", twitter_accounts=["foreign"])
        self.plugin = p = Plugin()
        p.config = {"group_subscriptions": [self.rule, self.other]}
        p.state = {}
        p.history_tweets = []
        p._lock = asyncio.Lock()
        p._not_found_accounts = set()
        p._should_skip_tweet = Mock(return_value=False)
        p._prepare_tweet_media = AsyncMock(side_effect=lambda tweet: tweet)
        p.evaluate_tweet_for_group = AsyncMock(side_effect=lambda tweet, rule: (True, tweet))
        p.push_tweet_to_umo = AsyncMock(return_value=True)
        p._save_state = AsyncMock()
        p._save_history = AsyncMock()
        p._save_plugin_config = Mock()
        p._sync_subscribed_accounts_to_schema = Mock()
        p._has_admin_permission = Mock(return_value=True)
        p._fetch_account_tweets = AsyncMock(side_effect=self.tweets)
        p._fetch_hashtag_tweets = AsyncMock(side_effect=lambda tag: self.tweets("#" + tag))

    async def test_missing_account_is_retained_during_check_and_test(self):
        p = self.plugin
        before = copy.deepcopy(p.config)
        async def missing(account):
            await p._set_account_unavailable(account, True)
            return []
        p._fetch_account_tweets = AsyncMock(side_effect=missing)
        p._fetch_hashtag_tweets = AsyncMock(return_value=[])
        await p.check_all_accounts(manual=True, target_rule=self.rule)
        await p.test_push_for_group(self.rule, limit=1, target_account="alice")
        self.assertEqual(p.config, before)
        p._save_plugin_config.assert_not_called()
        self.assertIn("alice", p.state["unavailable_accounts"])

    async def test_settings_mark_missing_account_without_changing_handle_or_switches(self):
        p = self.plugin
        p.state["unavailable_accounts"] = {"alice": "疑似不存在或暂不可用"}
        p._ingest_account_switches_from_rules()
        self.assertEqual(self.rule["twitter_accounts"][0], "alice [疑似不存在或暂不可用]")
        self.assertEqual(p._get_rule_accounts(self.rule)[0], "alice")
        self.assertEqual(self.rule["account_switches"]["account"], "alice [疑似不存在或暂不可用]")
        self.assertIn("ov_alice__push_image", self.rule["account_switches"])
        await p._set_account_unavailable("alice", False)
        p._sync_subscribed_accounts_to_schema.assert_called_once()
        p._ingest_account_switches_from_rules()
        self.assertEqual(self.rule["twitter_accounts"][0], "alice")
        self.assertEqual(self.rule["account_switches"]["account"], "alice")

    async def test_account_status_is_persisted_and_cleared_on_recovery(self):
        p = self.plugin
        await p._set_account_unavailable("@Alice", True)
        self.assertIn("alice", p.state["unavailable_accounts"])
        p._save_state.assert_awaited_once()
        await p._set_account_unavailable("ALICE", False)
        self.assertNotIn("alice", p.state["unavailable_accounts"])
        self.assertNotIn("alice", p._not_found_accounts)
        self.assertEqual(p._save_state.await_count, 2)

    async def test_subscription_list_displays_persisted_warning(self):
        p = self.plugin
        p.state["unavailable_accounts"] = {"alice": "疑似不存在或暂不可用"}
        p._format_account_with_overrides = Mock(side_effect=lambda a, r: "@" + a)
        p._get_global_type_defaults = Mock(return_value=dict.fromkeys(
            ["retweet", "quote_retweet", "reply", "text", "image"], True))
        messages = [m async for m in p.tw_list(Event())]
        self.assertIn("@alice ⚠️ [疑似不存在或暂不可用]", messages[0])
        self.assertNotIn("@bob ⚠️", messages[0])

    @staticmethod
    def tweets(account):
        return [dict(id=f"{account}-{i}", username=account) for i in range(5)]

    async def test_video_download_stream_cache_and_failure_cleanup(self):
        p = self.plugin
        url = "https://video.twimg.com/demo.mp4"
        body = b"\x00\x00\x00\x18ftypisom" + b"0" * 2048
        with tempfile.TemporaryDirectory() as folder:
            p.image_cache_dir = pathlib.Path(folder)
            p._get_setting = Mock(side_effect=lambda key, default=None: default)
            async def chunks():
                yield body[:1024]
                yield body[1024:]
            response = Mock(status_code=200, headers={"content-length": str(len(body))})
            response.aiter_bytes = lambda *args: chunks()
            stream = AsyncMock()
            stream.__aenter__.return_value = response
            client = AsyncMock()
            client.stream = Mock(return_value=stream)
            manager = AsyncMock()
            manager.__aenter__.return_value = client
            with patch.object(httpx, "AsyncClient", return_value=manager):
                path = await p._download_video_cached(url)
                self.assertEqual(pathlib.Path(path).read_bytes(), body)
                client.stream.reset_mock()
                self.assertEqual(await p._download_video_cached(url), path)
                client.stream.assert_not_called()
                stream.__aenter__.side_effect = httpx.ReadTimeout("slow download")
                with self.assertRaisesRegex(RuntimeError, "ReadTimeout"):
                    await p._download_video_cached(url + "?another=1")
                self.assertEqual(list(pathlib.Path(folder).glob("*.part")), [])

    def test_direct_tweet_url_command_parsing(self):
        make_event = lambda text: SimpleNamespace(message_str=text)
        self.assertEqual(
            Plugin._extract_direct_tweet_url(make_event("/tw https://x.com/shioc621/status/2083944524024553725")),
            "https://x.com/shioc621/status/2083944524024553725",
        )
        self.assertEqual(
            Plugin._extract_direct_tweet_url(make_event("tw+ https://twitter.com/a/status/123。")),
            "https://twitter.com/a/status/123",
        )
        self.assertEqual(
            Plugin._extract_direct_tweet_url(make_event("tw https://fxtwitter.com/a/status/123")),
            "https://fxtwitter.com/a/status/123",
        )
        self.assertEqual(Plugin._extract_direct_tweet_url(make_event("/tw sub")), "")
        self.assertEqual(Plugin._extract_direct_tweet_url(make_event("hello /tw https://x.com/a/status/123")), "")

    async def test_random_count_limits_sources_and_one_tweet_per_source(self):
        p = self.plugin
        stats = await p.test_push_for_group(self.rule, limit=3)
        fetched = [c.args[0] for c in p._fetch_account_tweets.await_args_list]
        fetched += ["#" + c.args[0] for c in p._fetch_hashtag_tweets.await_args_list]
        self.assertEqual(len(fetched), 3)
        self.assertTrue(set(fetched) <= {"alice", "bob", "carol", "dave", "#art"})
        self.assertEqual(stats["sampled"], 3)
        self.assertEqual({c.args[0]["username"] for c in p.evaluate_tweet_for_group.await_args_list}, set(fetched))
        self.assertTrue(all(c.args[1] == self.rule["target_umo"] for c in p.push_tweet_to_umo.await_args_list))

    async def test_failed_or_empty_sources_do_not_expand_sample(self):
        p = self.plugin
        p._fetch_account_tweets = AsyncMock(side_effect=[RuntimeError("timeout"), []])
        with patch.object(random, "sample", side_effect=lambda pool, k: list(pool)[:k]):
            stats = await p.test_push_for_group(self.rule, limit=2)
        self.assertEqual(p._fetch_account_tweets.await_count, 2)
        p._fetch_hashtag_tweets.assert_not_awaited()
        self.assertEqual(stats["sampled"], 0)

    async def test_type_filter_does_not_fetch_replacements(self):
        p = self.plugin
        p._should_skip_tweet.return_value = True
        stats = await p.test_push_for_group(self.rule, limit=2)
        self.assertEqual(stats["subscriptions"], 2)
        self.assertEqual(stats["sampled"], 0)
        p.evaluate_tweet_for_group.assert_not_awaited()

    async def test_duplicate_tweet_does_not_expand_source_selection(self):
        p = self.plugin
        p._fetch_account_tweets.side_effect = lambda _: [dict(id="same", username="alice")]
        with patch.object(random, "sample", side_effect=lambda pool, k: list(pool)[:k]):
            stats = await p.test_push_for_group(self.rule, limit=2)
        self.assertEqual(stats["subscriptions"], 2)
        self.assertEqual(stats["sampled"], 1)

    async def test_explicit_account_fetches_once_and_samples_two_tweets(self):
        p = self.plugin
        stats = await p.test_push_for_group(self.rule, limit=2, target_account="@specified")
        p._fetch_account_tweets.assert_awaited_once_with("specified")
        p._fetch_hashtag_tweets.assert_not_awaited()
        self.assertEqual(stats["sampled"], 2)

    async def test_check_fetches_and_processes_only_target_group(self):
        p = self.plugin
        with self.assertLogs("scope-tests", level="INFO") as logs:
            stats = await p.check_all_accounts(manual=True, target_rule=self.rule)
        self.assertEqual({c.args[0] for c in p._fetch_account_tweets.await_args_list}, {"alice", "bob", "carol", "dave"})
        p._fetch_hashtag_tweets.assert_awaited_once_with("art")
        self.assertGreater(stats["pushed"], 0)
        self.assertTrue(all(c.args[1] is self.rule for c in p.evaluate_tweet_for_group.await_args_list))
        self.assertTrue(all(c.args[1] == self.rule["target_umo"] for c in p.push_tweet_to_umo.await_args_list))
        self.assertNotIn(self.other["target_umo"], str(p.state))
        self.assertIn("手动检查 群[A]", "\n".join(logs.output))

    async def test_changed_group_target_keeps_seen_and_retries_unsent(self):
        p = self.plugin
        self.rule.update(__template_key="group_rule", twitter_accounts=["alice"], twitter_hashtags=[])
        old = "old:GroupMessage:old"
        old_key = f"{old}::alice"
        p.state = {"seen_ids": {old_key: ["https://x.com/alice/status/100", "102"]},
                   "initialized_keys": [old_key], "group_read_targets": {"group_rule": old}}
        p._fetch_account_tweets = AsyncMock(return_value=[dict(id=str(i), username="alice") for i in [99, 100, 101, 102, 103]])
        stats = await p.check_all_accounts(target_rule=self.rule)
        self.assertEqual(stats["pushed"], 2)
        self.assertEqual([c.args[0]["id"] for c in p.push_tweet_to_umo.await_args_list], ["101", "103"])
        self.assertIn(old_key, p.state["seen_ids"])
        self.assertEqual(p.state["group_read_targets"]["group_rule"], self.rule["target_umo"])

    def test_legacy_target_recovery_uses_unique_inactive_subscription_match(self):
        p = self.plugin
        old = "old:GroupMessage:A"
        p.state = {"seen_ids": {f"{old}::{account}": ["100"] for account in ["alice", "bob", "carol", "dave", "#art"]},
                   "initialized_keys": [f"{old}::alice"]}
        p._migrate_group_read_state(self.rule, self.rule["target_umo"])
        self.assertEqual(p.state["seen_ids"][f"{self.rule['target_umo']}::alice"], ["100"])
        self.assertIn(f"{self.rule['target_umo']}::alice", p.state["initialized_keys"])

    def test_legacy_target_recovery_never_merges_other_active_or_ambiguous_groups(self):
        p = self.plugin
        self.rule.update(twitter_accounts=["alice"], twitter_hashtags=[])
        self.other["twitter_accounts"] = ["alice"]
        p.state = {"seen_ids": {f"{self.other['target_umo']}::alice": ["100"]}}
        p._migrate_group_read_state(self.rule, self.rule["target_umo"])
        self.assertNotIn(f"{self.rule['target_umo']}::alice", p.state["seen_ids"])
        p.state = {"seen_ids": {f"old:GroupMessage:{n}::alice": ["100"] for n in [1, 2]}}
        p._migrate_group_read_state(self.rule, self.rule["target_umo"])
        self.assertNotIn(f"{self.rule['target_umo']}::alice", p.state["seen_ids"])

    async def test_deeper_fallback_feed_does_not_replay_initial_history(self):
        p = self.plugin
        self.rule.update(twitter_accounts=["alice"], twitter_hashtags=[])
        p._fetch_account_tweets = AsyncMock(return_value=[dict(id="200", username="alice")])
        await p.check_all_accounts(target_rule=self.rule)
        p.push_tweet_to_umo.assert_not_awaited()
        p._fetch_account_tweets.return_value = [dict(id=str(i), username="alice") for i in [100, 150, 200, 201]]
        stats = await p.check_all_accounts(target_rule=self.rule)
        self.assertEqual(stats["pushed"], 1)
        self.assertEqual(p.push_tweet_to_umo.await_args.args[0]["id"], "201")
        p._fetch_account_tweets.return_value.append(dict(id="202", username="alice"))
        p.push_tweet_to_umo.side_effect = [False, True]
        await p.check_all_accounts(target_rule=self.rule)
        stats = await p.check_all_accounts(target_rule=self.rule)
        self.assertEqual(stats["pushed"], 1)
        self.assertEqual(p.push_tweet_to_umo.await_args.args[0]["id"], "202")

    async def test_manual_check_cannot_fall_back_to_global(self):
        with self.assertRaises(ValueError):
            await self.plugin.check_all_accounts(manual=True)
        self.plugin._fetch_account_tweets.assert_not_awaited()

    async def test_background_scan_still_includes_all_groups(self):
        with self.assertLogs("scope-tests", level="INFO") as logs:
            await self.plugin.check_all_accounts()
        self.assertIn("foreign", [c.args[0] for c in self.plugin._fetch_account_tweets.await_args_list])
        self.assertIn("后台扫描 全部群聊", "\n".join(logs.output))

    async def test_check_command_passes_current_group(self):
        self.plugin.check_all_accounts = AsyncMock(return_value=dict(fetched=0, new=0, pushed=0))
        _ = [text async for text in self.plugin.tw_check(Event())]
        self.plugin.check_all_accounts.assert_awaited_once_with(manual=True, target_rule=self.rule)

    async def test_test_command_parses_both_count_forms(self):
        p = self.plugin
        stats = dict(fetched=5, sampled=2, evaluated=2, pushed=2, filtered=0, failed=0, subscriptions=2)
        p.test_push_for_group = AsyncMock(return_value=stats)
        _ = [text async for text in p.tw_test(Event(), "2")]
        p.test_push_for_group.assert_awaited_once_with(group_rule=self.rule, limit=2, target_account="")
        p.test_push_for_group.reset_mock()
        _ = [text async for text in p.tw_test(Event(), "@specified", "2")]
        p.test_push_for_group.assert_awaited_once_with(group_rule=self.rule, limit=2, target_account="specified")

    async def test_unbound_commands_never_claim_template_or_scan(self):
        p = self.plugin
        template = dict(group_name="template", target_umo="", twitter_accounts=["template_account"])
        p.config["group_subscriptions"] = [template, self.other]
        before = copy.deepcopy(p.config)
        p.check_all_accounts = AsyncMock()
        p.test_push_for_group = AsyncMock()
        for command in (p.tw_check, p.tw_test):
            messages = [text async for text in command(Event())]
            self.assertIn("未绑定", messages[0])
        p.check_all_accounts.assert_not_awaited()
        p.test_push_for_group.assert_not_awaited()
        p._save_plugin_config.assert_not_called()
        self.assertEqual(p.config, before)

    async def test_busy_command_reports_queue_before_fetching(self):
        p = self.plugin
        await p._lock.acquire()
        command = p.tw_test(Event(), "2")
        try:
            message = await command.__anext__()
            self.assertIn("已排队", message)
            self.assertIn("尚未开始抓取", message)
            p._fetch_account_tweets.assert_not_awaited()
            p._fetch_hashtag_tweets.assert_not_awaited()
        finally:
            p._lock.release()
            await command.aclose()

    async def test_digest_renders_archives_and_sends_local_subscription_count(self):
        p = self.plugin
        p.history_tweets = [dict(id="1", username="alice", timestamp=time.time()-60, text="new work"),
                            dict(id="2", username="foreign", timestamp=time.time()-60, text="other group")]
        p._call_llm = AsyncMock(return_value="result")
        p._extract_json_dict = Mock(return_value={"items": [{"tweet_index": 0, "title": "new work", "summary": "summary"}]})
        p._render_html_to_image = AsyncMock(return_value="digest.png")
        p._archive_daily_digest = AsyncMock(return_value="archived.png")
        p._make_image_comp = Mock(side_effect=lambda path: path)
        p.context = SimpleNamespace(send_message=AsyncMock())
        for tag_only in (False, True):
            with self.subTest(tag_only=tag_only):
                if tag_only:
                    self.rule["twitter_accounts"] = []
                    p.history_tweets[0]["subscription_hashtags"] = ["art"]
                    p._extract_json_dict.return_value = {}  # Also exercise AI fallback.
                ok, path = await p.run_daily_digest(target_rule=self.rule)
                self.assertTrue(ok)
                data = p._render_html_to_image.await_args.args[1]
                self.assertEqual(data["account_count"], 1 if tag_only else 5)
                self.assertEqual(data["total_count"], 1)
                self.assertEqual(len(data["items"]), 1)
                self.assertEqual(p._archive_daily_digest.await_args.kwargs["render_data"], data)
                self.assertEqual(p.context.send_message.await_args.args[0], self.rule["target_umo"])

    async def test_scheduled_digest_freezes_window_and_saves_edition_before_render(self):
        p = self.plugin
        edition = datetime.datetime.now().replace(microsecond=0)
        p.history_tweets = [
            dict(id="before", username="alice", timestamp=edition.timestamp()-60, text="included"),
            dict(id="after", username="alice", timestamp=edition.timestamp()+60, text="excluded"),
        ]
        p._call_llm = AsyncMock(return_value="result")
        p._extract_json_dict = Mock(return_value={"items": [{"tweet_index": 0, "title": "news", "summary": "summary"}]})
        p._archive_daily_digest = AsyncMock(return_value="archive.png")
        async def render(*args):
            # The exact edition is persisted even if rendering fails afterwards.
            self.assertEqual(p._archive_daily_digest.await_count, 1)
            self.assertEqual(p._archive_daily_digest.await_args.kwargs["digest_img_path"], "")
            return "rendered.png"
        p._render_html_to_image = AsyncMock(side_effect=render)
        p._make_image_comp = Mock(side_effect=lambda path: path)
        p.context = SimpleNamespace(send_message=AsyncMock())
        ok, _ = await p.run_daily_digest(target_rule=self.rule, scheduled_at=edition)
        self.assertTrue(ok)
        data = p._render_html_to_image.await_args.args[1]
        self.assertEqual(data["total_count"], 1)
        self.assertEqual(data["scheduled_at"], edition.isoformat())
        self.assertEqual(p._archive_daily_digest.await_count, 2)

    async def test_render_preserves_styled_unicode_and_quote_text(self):
        text = "ʕ̢·͡˔·Ɂ̡̣ ⋈ 𝙉𝙚𝙬 𝘼𝙡𝙗𝙪𝙢 𝙍𝙚𝙡𝙚𝙖𝙨𝙚 ⋈ ʕ̢·͡˔·Ɂ̡̣"
        tweet = dict(orig_body=text, translated_body=text, author_name=text,
                     quote_info={"orig_body": text, "display_images": ["https://example.org/Ａ.jpg"]})
        before = copy.deepcopy(tweet)
        self.plugin._render_html_to_image = AsyncMock(side_effect=RuntimeError("stop before sending"))
        with self.assertRaisesRegex(RuntimeError, "stop before sending"):
            await Plugin.push_tweet_to_umo(self.plugin, tweet, self.rule["target_umo"])
        payload = self.plugin._render_html_to_image.await_args.args[1]
        for field in ("orig_body", "translated_body", "author_name", "quote_info"):
            self.assertEqual(payload[field], tweet[field])
        self.assertEqual(tweet, before)

    async def test_proactive_send_marks_qq_group_scene_and_rejects_false_result(self):
        p = self.plugin
        platform = Mock()
        platform.meta.return_value.id = "default_1905597608"
        platform.remember_session_scene = Mock()
        platform._allow_group_proactive_send = False
        p.context = SimpleNamespace(
            platform_manager=SimpleNamespace(platform_insts=[platform]),
            send_message=AsyncMock(return_value=True),
        )
        umo = "default_1905597608:GroupMessage:0BE46DBF041818B40E1B0CDAFDC67BA0"
        self.assertTrue(await p._send_to_umo(umo, "chain"))
        platform.remember_session_scene.assert_called_once_with(umo.rsplit(":", 1)[-1], "group")
        self.assertTrue(platform._allow_group_proactive_send)
        p.context.send_message.return_value = False
        with self.assertRaisesRegex(RuntimeError, "消息未发送"):
            await p._send_to_umo(umo, "chain")

    async def test_furigana_setting_controls_actual_render_payload(self):
        tweet = dict(orig_body="明日は学校へ行きます。", translated_body="明天去学校。")
        self.plugin._render_html_to_image = AsyncMock(side_effect=RuntimeError("stop before send"))
        for enabled, style in ((True, "平假名"), (True, "罗马音"), (False, "罗马音")):
            self.plugin.config["push_format_config"] = {
                "enable_japanese_furigana": enabled, "japanese_furigana_style": style,
            }
            with self.assertRaisesRegex(RuntimeError, "stop before send"):
                await Plugin.push_tweet_to_umo(self.plugin, tweet, self.rule["target_umo"])
            payload = self.plugin._render_html_to_image.await_args.args[1]
            self.assertEqual("orig_body_ruby" in payload, enabled)
            self.assertEqual(payload["translated_body"], tweet["translated_body"])
            if enabled:
                reading = "gakkou" if style == "罗马音" else "がっこう"
                self.assertIn(f"<rt>{reading}</rt>", payload["orig_body_ruby"])

    async def test_image_originals_and_video_covers_follow_separate_delivery_rules(self):
        p = self.plugin
        p.config["push_format_config"] = {"enable_japanese_furigana": False, "enable_merge_forward_over_3": True, "merge_forward_image_threshold": 1}
        p._render_html_to_image = AsyncMock(return_value="card.png")
        p._make_image_comp = Mock(side_effect=lambda path: "image:" + path)
        p._make_video_comp = Mock(side_effect=lambda path: "video:" + path)
        p._tweet_external_links = Mock(return_value=[])
        p._send_to_umo = AsyncMock(return_value=True)
        cases = [
            ({}, {}, [["image:card.png"], ["image:original.jpg"]]),
            ({}, {"send_original_images": False}, [["image:card.png"]]),
            ({"has_video": True, "local_videos": ["clip.mp4"]}, {}, [["image:card.png"], ["video:clip.mp4"]]),
            ({"has_video": True, "video_urls": ["https://video.twimg.com/clip.mp4"]}, {}, [["image:card.png"]]),
        ]
        for fields, rule, expected in cases:
            with self.subTest(fields=fields, rule=rule), patch("asyncio.sleep", new_callable=AsyncMock):
                p._send_to_umo.reset_mock()
                tweet = dict(id="media-1", username="alice", local_images=["original.jpg"], **fields)
                await Plugin.push_tweet_to_umo(p, tweet, self.rule["target_umo"], group_rule=rule)
                self.assertEqual([call.args[1] for call in p._send_to_umo.await_args_list], expected)

    async def test_unsupported_rich_media_falls_back_to_card_and_completes(self):
        p = self.plugin
        p.config["push_format_config"] = {"enable_japanese_furigana": False, "enable_merge_forward_over_3": True, "merge_forward_image_threshold": 1}
        p._render_html_to_image = AsyncMock(return_value="card.png")
        p._make_image_comp = Mock(side_effect=lambda path: "image:" + path)
        p._make_video_comp = Mock(side_effect=lambda path: "video:" + path)
        p._tweet_external_links = Mock(return_value=[])
        p._send_to_umo = AsyncMock(side_effect=[
            True,
            RuntimeError("ServerError: 富媒体文件格式不支持"),
        ])
        result = await Plugin.push_tweet_to_umo(
            p,
            {"id": "unsupported-1", "username": "alice", "has_video": True, "local_videos": ["bad.mp4"]},
            self.rule["target_umo"],
        )
        self.assertIsNot(result, False)
        self.assertEqual(
            [call.args[1] for call in p._send_to_umo.await_args_list],
            [["image:card.png"], ["video:bad.mp4"]],
        )
        self.assertTrue(Plugin._is_unsupported_rich_media_error(RuntimeError("富媒体文件格式不支持")))
        self.assertFalse(Plugin._is_unsupported_rich_media_error(RuntimeError("网络超时")))

    async def test_content_policy_failure_is_terminal_and_not_reported_for_retry(self):
        p = self.plugin
        self.assertTrue(Plugin._is_non_retryable_delivery_error(RuntimeError("消息内容违规")))
        self.assertTrue(Plugin._is_non_retryable_delivery_error(RuntimeError("content violation")))
        self.assertFalse(Plugin._is_non_retryable_delivery_error(RuntimeError("网络超时")))
        p._render_html_to_image = AsyncMock(return_value="card.png")
        p._make_image_comp = Mock(return_value="image")
        p._tweet_external_links = Mock(return_value=[])
        p._send_to_umo = AsyncMock(side_effect=RuntimeError("消息内容违规"))
        with self.assertRaisesRegex(RuntimeError, "消息内容违规"):
            await Plugin.push_tweet_to_umo(
                p, {"id": "policy-1", "username": "alice", "orig_body": "test"},
                self.rule["target_umo"],
            )
        p._send_to_umo.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()


class HashtagMatchingTests(unittest.TestCase):
    def test_hashtag_requires_exact_hash_token(self):
        self.assertTrue(Plugin._tweet_contains_hashtag({"text": "新作 #桃源郷屋さん"}, "桃源郷屋さん"))
        self.assertFalse(Plugin._tweet_contains_hashtag({"text": "桃源郷よすぎるだろ"}, "桃源郷屋さん"))
        self.assertFalse(Plugin._tweet_contains_hashtag({"text": "#桃源郷屋さん別"}, "桃源郷屋さん"))

    def test_search_results_are_filtered_by_exact_hashtag(self):
        rss = """<rss><channel><item><title>桃源郷よすぎる</title><link>https://nitter.test/no_1as2/status/1</link><description>桃源郷よすぎる</description></item><item><title>#桃源郷屋さん</title><link>https://nitter.test/alice/status/2</link><description>#桃源郷屋さん</description></item></channel></rss>"""
        p = Plugin()
        tweets = p._parse_hashtag_feed(rss, "桃源郷屋さん")
        self.assertEqual([t["username"] for t in tweets], ["alice"])


class HashtagSearchTests(unittest.IsolatedAsyncioTestCase):
    TAG = "桃源郷屋さん"
    HOSTS = ("primary.example", "backup.example", "last.example")
    RSS = """<rss><channel><item><title>新作 #{tag}</title>
        <link>https://source.example/artist/status/123</link>
        <description>新作 #{tag}</description></item></channel></rss>"""

    def setUp(self):
        self.plugin = Plugin()
        self.templates = [f"https://{host}/search/rss?f=tweets&q={{query}}" for host in self.HOSTS]
        self.plugin.config = {"source_config": {"hashtag_search_urls": self.templates}}
        self.plugin._http_get_with_recovery = AsyncMock(side_effect=self.get)
        self.responses = {}
        self.requested = []

    async def get(self, url):
        parsed = urlsplit(url)
        self.assertEqual(parse_qs(parsed.query)["q"], ["#" + self.TAG])
        self.requested.append(parsed.hostname)
        outcome = self.responses[parsed.hostname]
        if isinstance(outcome, Exception):
            raise outcome
        status, body, *headers = outcome
        return httpx.Response(status, text=body, headers=headers[0] if headers else None,
                              request=httpx.Request("GET", url))

    async def test_primary_wins_even_if_backup_has_better_health_score(self):
        self.plugin._feed_hosts()[self.HOSTS[0]] = {"pending": 2}
        self.responses[self.HOSTS[0]] = (200, self.RSS.format(tag=self.TAG))
        result = await self.plugin._fetch_hashtag_tweets(self.TAG)
        self.assertEqual(self.requested, [self.HOSTS[0]])
        self.assertEqual([t["subscription_hashtag"] for t in result], [self.TAG])

    async def test_timeout_then_rate_limit_follow_configured_order(self):
        self.responses.update(zip(self.HOSTS, (
            httpx.ConnectTimeout("timed out"), (429, "", {"Retry-After": "60"}),
            (200, self.RSS.format(tag=self.TAG)),
        )))
        self.assertEqual(len(await self.plugin._fetch_hashtag_tweets(self.TAG)), 1)
        self.assertEqual(self.requested, list(self.HOSTS))
        self.assertEqual(self.plugin._feed_hosts()[self.HOSTS[1]]["cooldown_reason"], "HTTP 429")

    async def test_all_unavailable_logs_one_warning_with_reasons(self):
        self.responses.update(zip(self.HOSTS, (
            (503, ""), (200, "<html>challenge"), httpx.ConnectError("offline"),
        )))
        with self.assertLogs("scope-tests", "WARNING") as captured:
            self.assertEqual(await self.plugin._fetch_hashtag_tweets(self.TAG), [])
        self.assertEqual(self.requested, list(self.HOSTS))
        self.assertEqual(len(captured.output), 1)
        for reason in ("HTTP 503", "响应不是有效 XML", "ConnectError"):
            self.assertIn(reason, captured.output[0])

    async def test_valid_no_match_does_not_trigger_warning_or_cooldown(self):
        self.responses.update(zip(self.HOSTS, (
            (200, self.RSS.format(tag=self.TAG + "別")),
            (200, "<rss><channel /></rss>"), (503, ""),
        )))
        with self.assertNoLogs("scope-tests", "WARNING"):
            self.assertEqual(await self.plugin._fetch_hashtag_tweets(self.TAG), [])
        self.assertEqual(self.requested, list(self.HOSTS))
        self.assertNotIn("cooldown", self.plugin._feed_hosts()[self.HOSTS[0]])

    def test_legacy_default_upgrades_and_custom_order_is_preserved(self):
        old_default = [
            f"https://{host}/search/rss?f=tweets&q={{query}}"
            for host in ("nitter.kareem.one", "nitter.meowing.monster", "nitter.pp.ua", "nitter.netbub.com")
        ]
        for legacy, expected in (
            (old_default, ["ruf.st", "nitter.mie.foundation"]),
            (self.templates[::-1], list(reversed(self.HOSTS))),
        ):
            with self.subTest(expected=expected):
                self.plugin.config = {"source_config": {
                    "hashtag_search_urls": [], "hashtag_search_url": legacy[0],
                    "hashtag_search_fallback_urls": legacy[1:],
                }}
                self.assertTrue(self.plugin._migrate_grouped_config())
                self.assertFalse(self.plugin._migrate_grouped_config())
                urls = self.plugin._get_hashtag_search_urls(self.TAG)
                self.assertEqual([urlsplit(u).hostname for u in urls], expected)


class QuoteFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_rss_quote_survives_unavailable_detail_api(self):
        p = Plugin()
        rss = """<rss><channel><item>
        <title>My comment</title><link>https://x.com/alice/status/123</link>
        <description><![CDATA[<p>My comment</p><blockquote><a href="https://x.com/bob/status/456">Original quoted text</a></blockquote>]]></description>
        </item></channel></rss>"""
        tweet = p._parse_rss_xml(rss, "alice")[0]
        self.assertTrue(tweet["is_quote"])
        self.assertEqual(tweet["text"], "My comment")
        self.assertEqual(tweet["quote_data"]["text"], "Original quoted text")
        p._fetch_user_profile_cached = AsyncMock(return_value={})
        p._fetch_single_status_cached = AsyncMock(return_value={})
        p._download_image_cached = AsyncMock(return_value=(None, None))
        p._split_tweet_body_and_tags = lambda text: (text, [])
        prepared = await p._prepare_tweet_media(tweet)
        self.assertEqual(prepared["orig_body"], "My comment")
        self.assertEqual(prepared["quote_info"]["orig_body"], "Original quoted text")
        self.assertEqual(prepared["quote_info"]["username"], "bob")

    async def test_missing_quote_content_remains_retryable(self):
        p = Plugin()
        p._fetch_user_profile_cached = AsyncMock(return_value={})
        p._fetch_single_status_cached = AsyncMock(return_value={})
        with self.assertRaises(RuntimeError):
            await p._prepare_tweet_media(dict(username="alice", is_quote=True,
                                              quote_username="bob", quote_status_id="456"))


class NitterVideoTests(unittest.IsolatedAsyncioTestCase):
    def make_rss(self):
        return """<rss><channel><item><title>my post</title>
        <link>https://x.com/pk_gmd40639/status/2119140287528538452</link>
        <description><![CDATA[<p>my post</p>
        <a href="https://nitter.test/pk_gmd40639/status/2119140287528538452#m">
        <br>Video<br><img src="https://pbs.twimg.com/media/cover.jpg" /></a>]]></description>
        </item></channel></rss>"""

    async def test_nitter_cover_link_is_video_and_label_is_not_body(self):
        tweet = Plugin()._parse_rss_xml(self.make_rss(), "pk_gmd40639")[0]
        self.assertTrue(tweet["has_video"])
        self.assertEqual(tweet["video_urls"], [])
        self.assertEqual(tweet["images"], ["https://pbs.twimg.com/media/cover.jpg"])
        self.assertEqual(tweet["text"], "my post")

    async def test_word_video_with_plain_photo_does_not_trigger_video(self):
        p = Plugin()
        images, videos, has_video = p._extract_images_and_videos(
            ET.Element("item"), '<p>Video</p><img src="https://pbs.twimg.com/media/photo.jpg" />')
        self.assertFalse(has_video)
        self.assertEqual(videos, [])

    async def test_api_failure_uses_rss_then_downloads_video(self):
        p = Plugin()
        tweet = p._parse_rss_xml(self.make_rss(), "pk_gmd40639")[0]
        p._fetch_user_profile_cached = AsyncMock(return_value={})
        p._fetch_single_status_cached = AsyncMock(return_value={})
        p._fetch_video_details_from_feed = AsyncMock(return_value={
            "video_urls": ["https://video.twimg.com/movie.mp4"], "images": tweet["images"]})
        p._download_image_cached = AsyncMock(return_value=("cover.jpg", "data:image/jpeg;base64,abc"))
        p._download_video_cached = AsyncMock(return_value="movie.mp4")
        p._split_tweet_body_and_tags = lambda text: (text, [])
        prepared = await p._prepare_tweet_media(tweet)
        self.assertEqual(prepared["local_videos"], ["movie.mp4"])
        p._fetch_video_details_from_feed.assert_awaited_once_with("pk_gmd40639", "2119140287528538452")
        p._download_video_cached.assert_awaited_once_with("https://video.twimg.com/movie.mp4")

    async def test_feed_fallback_only_accepts_exact_id(self):
        p = Plugin()
        def response(body):
            return httpx.Response(200, text=body, request=httpx.Request("GET", "https://feed.test"))
        p._fetch_feed_response = AsyncMock(side_effect=[response("first"), response("second")])
        p._parse_rss_xml = Mock(side_effect=[
            [{"id": "999", "video_urls": ["wrong.mp4"]}],
            [{"id": "https://x.com/alice/status/123", "video_urls": ["correct.mp4"]}],
        ])
        detail = await p._fetch_video_details_from_feed("alice", "123")
        self.assertEqual(detail["video_urls"], ["correct.mp4"])

    async def test_video_without_any_url_remains_retryable(self):
        p = Plugin()
        tweet = p._parse_rss_xml(self.make_rss(), "pk_gmd40639")[0]
        p._fetch_user_profile_cached = AsyncMock(return_value={})
        p._fetch_single_status_cached = AsyncMock(return_value={})
        p._fetch_video_details_from_feed = AsyncMock(return_value={})
        p._download_image_cached = AsyncMock(return_value=("cover.jpg", "base64"))
        p._split_tweet_body_and_tags = lambda text: (text, [])
        with self.assertRaisesRegex(RuntimeError, "视频直链"):
            await p._prepare_tweet_media(tweet)




