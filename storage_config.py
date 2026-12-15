"""StorageConfigMixin."""

from __future__ import annotations
import asyncio, base64, colorsys, copy, datetime, email.utils, hashlib, html, io, json, math, mimetypes, pathlib, random, re, shutil, time, unicodedata, xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit
import httpx
import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools, register
from .constants import *
from .constants import _EMOJI_RE, _FORBIDDEN_META_KEYWORDS, _STATUS_URL_RE
from .furigana import annotate_original
from .palette import DAILY_DIGEST_TMPL, TWEET_CARD_TMPL, _clean_digest_text, _compute_harmonious_digest_theme, _extract_macaron_palette_from_image_sync, _load_html_template


class StorageConfigMixin:
    @staticmethod
    def _load_json_sync(path: pathlib.Path, default: Any) -> Any:
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning(f"[TwitterRSS] 读取 JSON 文件 {path} 失败: {e}")
            return default

    async def _save_state(self):
        if not hasattr(self, "_state_write_lock"):
            self._state_write_lock = asyncio.Lock()
        async with self._state_write_lock:
            # 清理超过 7 天的富媒体降级标记，避免 state.json 随时间无限膨胀
            fallbacks = self.state.get("terminal_media_fallbacks")
            if isinstance(fallbacks, dict) and fallbacks:
                cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)
                stale_keys = []
                for k, v in fallbacks.items():
                    if not isinstance(v, dict):
                        continue
                    at_raw = str(v.get("at") or "").strip()
                    if not at_raw:
                        continue
                    try:
                        ts = datetime.datetime.fromisoformat(at_raw)
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=datetime.timezone.utc)
                        if ts < cutoff:
                            stale_keys.append(k)
                    except ValueError:
                        continue
                for k in stale_keys:
                    fallbacks.pop(k, None)
            payload = json.dumps(self.state, ensure_ascii=False, indent=2)
            def _write():
                temporary = self.state_file.with_suffix(".json.tmp")
                temporary.write_text(payload, encoding="utf-8")
                temporary.replace(self.state_file)
            await asyncio.to_thread(_write)

    async def _save_digest_archive(self):
        def _write():
            self.digest_archive_file.write_text(
                json.dumps(self.digest_archive, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        await asyncio.to_thread(_write)

    @staticmethod
    def _parse_query_date(date_str: str) -> str:
        """
        将用户输入的日期解析为标准的 YYYY-MM-DD 格式：
        支持：今天/昨天/前天、2026-10-14、2026.10.14、2026/10/14、20261014、10-14、10.14、10月14日
        """
        s = (date_str or "").strip()
        if not s:
            return ""
        now = datetime.datetime.now()
        if s in ("今天", "今日", "today", "Today"):
            return now.strftime("%Y-%m-%d")
        if s in ("昨天", "昨日", "yesterday", "Yesterday"):
            return (now - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        if s in ("前天", "前日"):
            return (now - datetime.timedelta(days=2)).strftime("%Y-%m-%d")

        if re.match(r"^\d{8}$", s):
            return f"{s[:4]}-{s[4:6]}-{s[6:8]}"

        m_full = re.match(r"^(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})日?$", s)
        if m_full:
            y, m, d = int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
            return f"{y:04d}-{m:02d}-{d:02d}"

        m_short = re.match(r"^(\d{1,2})[-./月](\d{1,2})日?$", s)
        if m_short:
            m, d = int(m_short.group(1)), int(m_short.group(2))
            return f"{now.year:04d}-{m:02d}-{d:02d}"

        return ""

    async def _archive_daily_digest(
        self,
        umo: str,
        group_name: str,
        date_key: str,
        digest_img_path: str,
        render_data: dict[str, Any],
    ) -> str:
        """将生成的每日要闻长图及元数据持久化归档到本地 digest_archive 目录"""
        umo_hash = hashlib.md5(umo.encode("utf-8")).hexdigest()[:12]
        archived_img_path = self.digest_archive_dir / f"digest_{umo_hash}_{date_key}.png"

        def _copy_img():
            src_p = pathlib.Path(digest_img_path)
            if src_p.exists() and src_p.is_file():
                self._validate_rendered_image_sync(str(src_p))
                shutil.copy2(src_p, archived_img_path)

        await asyncio.to_thread(_copy_img)

        light_items: list[dict[str, Any]] = []
        for it in render_data.get("items", []):
            light_items.append(
                {
                    "category": it.get("category", ""),
                    "username": it.get("username", ""),
                    "author_name": it.get("author_name", ""),
                    "pub_date": it.get("pub_date", ""),
                    "title": it.get("title", ""),
                    "summary": it.get("summary", ""),
                    "raw_image_url": it.get("raw_image_url", ""),
                    "palette": it.get("palette", {}),
                }
            )

        group_bucket = self.digest_archive.setdefault(umo, {})
        group_bucket[date_key] = {
            "date_key": date_key,
            "date_str": render_data.get("date_str", date_key.replace("-", ".")),
            "group_name": group_name,
            "umo": umo,
            "image_path": str(archived_img_path),
            "total_count": render_data.get("total_count", 0),
            "account_count": render_data.get("account_count", 0),
            "item_count": len(light_items),
            "theme": render_data.get("theme", {}),
            "theme_mid": render_data.get("theme_mid", {}),
            "theme_end": render_data.get("theme_end", {}),
            "items_meta": light_items,
            "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "scheduled_at": render_data.get("scheduled_at"),
        }
        await self._save_digest_archive()
        return str(archived_img_path)

    async def _get_or_rerender_archived_digest(
        self, umo: str, date_key: str
    ) -> tuple[bool, str]:
        """根据群聊 UMO 与日期 YYYY-MM-DD 调取本地归档的日报图片；若原图被清理则根据归档元数据重新渲染"""
        group_bucket = self.digest_archive.get(umo, {})
        record = group_bucket.get(date_key)

        if not record:
            umo_tail = umo.split(":")[-1]
            for k_umo, bucket in self.digest_archive.items():
                if k_umo.endswith(umo_tail) and date_key in bucket:
                    record = bucket[date_key]
                    break

        if not record:
            return False, ""

        img_path_str = str(record.get("image_path") or "")
        if img_path_str and pathlib.Path(img_path_str).exists():
            try:
                await asyncio.to_thread(self._validate_rendered_image_sync, img_path_str)
                return True, img_path_str
            except (ValueError, OSError):
                logger.warning(f"[TwitterRSS] 日报归档图片无效，将从元数据重新渲染: {img_path_str}")

        items_meta = record.get("items_meta") or []
        if not items_meta:
            return False, ""

        rebuilt_items: list[dict[str, Any]] = []
        for it in items_meta:
            thumb_src = ""
            raw_u = it.get("raw_image_url", "")
            if raw_u:
                _, b64_uri = await self._download_image_cached(raw_u)
                thumb_src = b64_uri or raw_u
            rebuilt_items.append(
                {
                    "category": it.get("category", "资讯速递"),
                    "username": it.get("username", ""),
                    "author_name": it.get("author_name", ""),
                    "pub_date": it.get("pub_date", ""),
                    "title": it.get("title", ""),
                    "summary": it.get("summary", ""),
                    "thumb_src": thumb_src,
                    "palette": it.get("palette") or MACARON_PALETTES[0],
                }
            )

        render_data = {
            "date_str": record.get("date_str") or date_key.replace("-", "."),
            "group_name": record.get("group_name") or "",
            "generated_at": record.get("generated_at") or "",
            "total_count": record.get("total_count", len(rebuilt_items)),
            "account_count": record.get("account_count", 0),
            "theme": record.get("theme") or MACARON_PALETTES[0],
            "theme_mid": record.get("theme_mid") or MACARON_PALETTES[0],
            "theme_end": record.get("theme_end") or MACARON_PALETTES[0],
            "items": rebuilt_items,
        }
        _loader = globals().get("_load_html_template")
        digest_tmpl = _loader("daily_digest.html") if callable(_loader) else DAILY_DIGEST_TMPL
        new_img_path = await self._render_html_to_image(digest_tmpl, render_data)
        umo_hash = hashlib.md5(umo.encode("utf-8")).hexdigest()[:12]
        archived_img_path = self.digest_archive_dir / f"digest_{umo_hash}_{date_key}.png"
        try:
            shutil.copy2(new_img_path, archived_img_path)
            record["image_path"] = str(archived_img_path)
            await self._save_digest_archive()
            return True, str(archived_img_path)
        except Exception:
            return True, new_img_path

    async def _clear_local_cache(self, scope: str = "cache") -> dict[str, Any]:
        """
        清理本地缓存：
        - scope="cache" (默认): 清理本地推文缓存 (history_tweets.json)、图片缓存 (img_cache/) 及内存缓存，保留日报归档与已读记录
        - scope="archive": 仅清理历史日报归档 (digest_archive/ 与 digest_archive.json)
        - scope="all": 清理所有本地缓存（推文缓存、图片缓存、历史日报归档、已读 seen_ids）
        """
        scope_clean = (scope or "cache").strip().lower()
        removed_files = 0
        freed_bytes = 0

        def _delete_dir_files(directory: pathlib.Path):
            nonlocal removed_files, freed_bytes
            if not directory.exists():
                return
            for p in directory.iterdir():
                if p.is_file():
                    try:
                        freed_bytes += p.stat().st_size
                        p.unlink()
                        removed_files += 1
                    except Exception:
                        pass

        cleared_tweets = 0
        cleared_archives = 0

        if scope_clean in ("cache", "default", "tweets", "images", "all"):
            cleared_tweets = len(self.history_tweets)
            self.history_tweets = []
            await self._save_history()
            await asyncio.to_thread(_delete_dir_files, self.image_cache_dir)
            self._user_profile_cache.clear()
            self._status_detail_cache.clear()
            self._not_found_accounts.clear()

        if scope_clean in ("archive", "digest", "all"):
            for bucket in self.digest_archive.values():
                cleared_archives += len(bucket)
            self.digest_archive = {}
            await self._save_digest_archive()
            await asyncio.to_thread(_delete_dir_files, self.digest_archive_dir)

        if scope_clean == "all":
            self.state["seen_ids"] = {}
            self.state["initialized_keys"] = []
            self.state["initial_seen_floors"] = {}
            self.state["group_read_targets"] = {}
            await self._save_state()

        return {
            "scope": scope_clean,
            "removed_files": removed_files,
            "freed_mb": round(freed_bytes / (1024 * 1024), 2),
            "cleared_tweets": cleared_tweets,
            "cleared_archives": cleared_archives,
        }

    async def _save_history(self):
        cutoff = time.time() - 48 * 3600
        self.history_tweets = [
            t for t in self.history_tweets if t.get("timestamp", 0) >= cutoff
        ]

        def _write():
            self.history_file.write_text(
                json.dumps(self.history_tweets, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        await asyncio.to_thread(_write)

    def _save_plugin_config(self):
        if hasattr(self.config, "save_config"):
            try:
                self.config.save_config()
            except Exception as e:
                logger.warning(f"[TwitterRSS] 保存插件配置失败: {e}")
        self._sync_subscribed_accounts_to_schema()

    @staticmethod
    def _extract_clean_handle(raw_str: Any) -> str:
        """
        从可能带有状态圆点/修改标记的显示字符串（如 '🟠 ProjMoonStudio [纯文字:直接推送]' 或 '⚪ rasra25'）
        中提取纯净的推特账号名（如 'ProjMoonStudio'）。
        """
        s = str(raw_str or "").strip()
        if not s:
            return ""
        if s.startswith(("http://", "https://")):
            return s.split()[0].strip()
        tag_match = re.match(r"^[^\w@#＃]*[#＃](\w+)", s, flags=re.UNICODE)
        if tag_match:
            return f"#{tag_match.group(1)}"
        # 移除开头的彩色圆点 Emoji 或特殊符号
        s = re.sub(r"^[^A-Za-z0-9_@]+", "", s).strip()
        # 截取空白符、方括号、圆括号或全角括号之前的账号主体
        s = re.split(r"[\s\[\(（【]", s, maxsplit=1)[0].strip().lstrip("@")
        return s

    @classmethod
    def _format_override_summary(cls, ov_dict: dict[str, Any]) -> str:
        """生成单账号已修改开关的简短中文摘要，如 '转推:推送,纯文字:直接推送'"""
        if not isinstance(ov_dict, dict) or not ov_dict:
            return ""
        label_map = {"retweet": "转推", "quote_retweet": "引用转推", "reply": "回复", "text": "纯文字", "image": "图片"}
        mode_cn = {"direct": "直接推送", "push": "推送", "skip": "不推送"}
        parts: list[str] = []
        for k in ("retweet", "quote_retweet", "reply", "text", "image"):
            if k in ov_dict:
                m = cls._parse_switch_mode(ov_dict.get(k))
                if m in mode_cn:
                    parts.append(f"{label_map[k]}:{mode_cn[m]}")
        return ",".join(parts)

    @classmethod
    def _account_switch_panels(cls, switches: Any) -> dict[str, Any]:
        if isinstance(switches, list):
            return {
                cls._extract_clean_handle(entry.get("account")): entry
                for entry in switches
                if isinstance(entry, dict) and cls._extract_clean_handle(entry.get("account"))
            }
        if not isinstance(switches, dict):
            return {}
        panels = dict(switches)
        for key, value in switches.items():
            if key.startswith("ov_") and "__push_" in key:
                account, field = key[3:].split("__", 1)
                panels.setdefault(account, {})[field] = value
        return panels

    def _account_availability_suffix(self, account: str) -> str:
        key = self._extract_clean_handle(account).lower()
        statuses = self.state.get("unavailable_accounts", {})
        return " [疑似不存在或暂不可用]" if key in statuses else ""

    def _ingest_account_switches_from_rules(self) -> bool:
        """
        将各群 group_rule['account_switches'] 中每个订阅账号各自独立的四项开关面板同步持久化到
        group_rule['account_type_overrides'] 中，并自动为已修改账号在列表与面板标题中加上 🟠 颜色标记。
        """
        dirty = False
        key_map = {
            "retweet": "push_retweet",
            "quote_retweet": "push_quote_retweet",
            "reply": "push_reply",
            "text": "push_text",
            "image": "push_image",
        }
        mode_to_ui = {"direct": "直接推送", "push": "推送", "skip": "不推送"}

        for r in self._get_group_rules():
            overrides_map = r.setdefault("account_type_overrides", {})
            if not isinstance(overrides_map, dict):
                overrides_map = {}
                r["account_type_overrides"] = overrides_map

            # 1. 先将 overrides_map 中旧的 bool 值统一规范化为 'push'/'skip'/'direct'
            for k_acct, ov_val in list(overrides_map.items()):
                if isinstance(ov_val, dict):
                    norm_ov: dict[str, str] = {}
                    for ks, mv in ov_val.items():
                        pm = self._parse_switch_mode(mv)
                        if pm is not None:
                            norm_ov[ks] = pm
                    if norm_ov:
                        overrides_map[k_acct] = norm_ov
                    else:
                        overrides_map.pop(k_acct, None)

            sw = self._account_switch_panels(r.get("account_switches"))
            if not isinstance(sw, dict):
                sw = {}
                r["account_switches"] = sw

            # 2. 兼容读取旧版顶层选中的 account 字段（若存在）
            legacy_acct = self._extract_clean_handle(sw.get("account"))
            if legacy_acct and any(k_cfg in sw for k_cfg in key_map.values()):
                acct_lower = legacy_acct.lower()
                legacy_ov: dict[str, str] = {}
                for k_short, k_cfg in key_map.items():
                    pm = self._parse_switch_mode(sw.get(k_cfg))
                    if pm is not None:
                        legacy_ov[k_short] = pm
                if legacy_ov:
                    overrides_map[acct_lower] = legacy_ov
                    dirty = True
                for old_k in ("account", "push_retweet", "push_quote_retweet", "push_reply", "push_text", "push_image"):
                    if old_k in sw:
                        sw.pop(old_k, None)
                        dirty = True

            # 3. 读取每个账号自己独立的子面板 sw[acct_key] = {"push_retweet": ..., "push_reply": ..., "push_text": ..., "push_image": ...}
            for sub_key, sub_val in list(sw.items()):
                if not isinstance(sub_val, dict):
                    continue
                raw_k = sub_key[3:] if sub_key.startswith("ov_") else sub_key
                clean_sub_acct = self._extract_clean_handle(raw_k)
                if not clean_sub_acct:
                    continue
                acct_lower = clean_sub_acct.lower()
                new_ov: dict[str, str] = {}
                for k_short, k_cfg in key_map.items():
                    pm = self._parse_switch_mode(sub_val.get(k_cfg))
                    if pm is not None:
                        new_ov[k_short] = pm
                if new_ov:
                    if overrides_map.get(acct_lower) != new_ov:
                        overrides_map[acct_lower] = new_ov
                        dirty = True
                elif acct_lower in overrides_map:
                    overrides_map.pop(acct_lower, None)
                    dirty = True

            # 4. 按照本群当前订阅的纯净账号列表，规范化构建每个账号在 sw 中的独立开关字典，并给已修改账号在 twitter_accounts 中标上 🟠
            clean_accts = self._get_rule_accounts(r)
            switch_targets = clean_accts + [f"#{tag}" for tag in self._get_rule_hashtags(r)]
            decorated_list: list[str] = []
            normalized_sw: dict[str, str] = {}
            selected = self._extract_clean_handle(sw.get("account")).lower()

            for a in switch_targets:
                ov = overrides_map.get(a.lower(), {})
                summary = self._format_override_summary(ov)
                if a in clean_accts:
                    if summary:
                        decorated_list.append(f"🟠 {a} [{summary}]" + self._account_availability_suffix(a))
                    else:
                        decorated_list.append(a + self._account_availability_suffix(a))

                display = (f"{a} [已修改: {summary}]" if summary else a) + self._account_availability_suffix(a)
                if a.lower() == selected or "account" not in normalized_sw:
                    normalized_sw["account"] = display
                for k_short, k_cfg in key_map.items():
                    normalized_sw[f"ov_{a}__{k_cfg}"] = mode_to_ui.get(ov.get(k_short, ""), "默认")

            if r.get("twitter_accounts") != decorated_list:
                r["twitter_accounts"] = decorated_list
                dirty = True

            if r.get("account_switches") != normalized_sw:
                r["account_switches"] = normalized_sw
                dirty = True

        return dirty

    def _get_ai_prompt(self, key: str) -> str:
        """Use the built-in prompt when an editable prompt is empty."""
        value = self._get_setting(key, AI_PROMPT_DEFAULTS[key])
        return str(value) if value is not None and str(value).strip() else AI_PROMPT_DEFAULTS[key]

    def _get_setting(self, key: str, default: Any = None) -> Any:
        for section, (_, fields) in CONFIG_SECTIONS.items():
            if key in fields:
                values = self.config.get(section)
                if isinstance(values, dict) and key in values:
                    return values[key]
                break
        return self.config.get(key, default)

    def _migrate_grouped_config(self) -> bool:
        """Move legacy flat settings into sections, preserving saved values over new defaults."""
        changed = False
        for section, (_, fields) in CONFIG_SECTIONS.items():
            for field in fields:
                if field in self.config:
                    if not isinstance(self.config.get(section), dict):
                        self.config[section] = {}
                    self.config[section][field] = self.config.pop(field)
                    changed = True
        sources = self.config.get("source_config")
        if not isinstance(sources, dict):
            return changed
        current_urls = sources.get("hashtag_search_urls")
        stale_default_lists = (
            list(NITTER_HASHTAG_SEARCH_URLS),
            list(RETIRED_DEFAULT_HASHTAG_SEARCH_URLS),
            list(PREVIOUS_DEFAULT_HASHTAG_SEARCH_URLS),
            [LEGACY_HASHTAG_SEARCH_URL, *LEGACY_HASHTAG_FALLBACK_URLS],
        )
        if isinstance(current_urls, list) and current_urls in stale_default_lists:
            sources["hashtag_search_urls"] = []
            changed = True

        legacy_primary = sources.get("hashtag_search_url") or ""
        legacy_fallbacks = sources.get("hashtag_search_fallback_urls") or []
        if not legacy_primary and not legacy_fallbacks:
            return changed

        if not sources.get("hashtag_search_urls"):
            if legacy_primary == LEGACY_HASHTAG_SEARCH_URL and legacy_fallbacks == LEGACY_HASHTAG_FALLBACK_URLS:
                sources["hashtag_search_urls"] = []
            else:
                fallbacks = legacy_fallbacks if isinstance(legacy_fallbacks, list) else []
                sources["hashtag_search_urls"] = [legacy_primary or LEGACY_HASHTAG_SEARCH_URL, *fallbacks]
        sources["hashtag_search_url"] = ""
        sources["hashtag_search_fallback_urls"] = []
        return True

    @staticmethod
    def _group_config_schema(schema: dict[str, Any]) -> None:
        for section, (label, fields) in CONFIG_SECTIONS.items():
            existing = schema.get(section, {}).get("items", {})
            items = {}
            for field in fields:
                definition = schema.pop(field, existing.get(field))
                if definition is not None:
                    items[field] = definition
            schema[section] = {"description": label, "type": "object", "items": items}

    def _sync_subscribed_accounts_to_schema(self):
        """
        为每个群聊生成可独立编辑的账号列表，每个账号保存四项推送策略。
        """
        try:
            import copy
            dirty = self._ingest_account_switches_from_rules()

            rules = self._get_group_rules()
            per_group_sw_items: dict[str, tuple[str, dict[str, Any]]] = {}

            for idx, r in enumerate(rules):
                t_key = "group_rule" if idx == 0 else f"group_rule_{idx}"
                if r.get("__template_key") != t_key:
                    r["__template_key"] = t_key
                    dirty = True
                gname = str(r.get("group_name") or f"群聊 {idx + 1}")
                accts = self._get_rule_accounts(r) + [f"#{tag}" for tag in self._get_rule_hashtags(r)]
                ov_map = r.get("account_type_overrides") or {}

                acct_panels: dict[str, Any] = {}
                for a in accts:
                    ov = ov_map.get(a.lower(), {}) if isinstance(ov_map, dict) else {}
                    summary = self._format_override_summary(ov)
                    desc_title = (
                        f"🟠 @{a} 【已修改: {summary}】"
                        if summary
                        else f"⚪ @{a} （默认全局设置）"
                    )
                    acct_panels[a] = {
                        "description": desc_title,
                        "type": "object",
                        "items": {
                            "push_retweet": {
                                "description": "转推 (RT)",
                                "type": "string",
                                "options": ["默认", "推送", "直接推送", "不推送"],
                                "default": "默认",
                            },
                            "push_quote_retweet": {
                                "description": "引用转推",
                                "type": "string",
                                "options": ["默认", "推送", "直接推送", "不推送"],
                                "default": "默认",
                            },
                            "push_reply": {
                                "description": "回复",
                                "type": "string",
                                "options": ["默认", "推送", "直接推送", "不推送"],
                                "default": "默认",
                            },
                            "push_text": {
                                "description": "纯文字",
                                "type": "string",
                                "options": ["默认", "推送", "直接推送", "不推送"],
                                "default": "默认",
                            },
                            "push_image": {
                                "description": "图片",
                                "type": "string",
                                "options": ["默认", "推送", "直接推送", "不推送"],
                                "default": "默认",
                            },
                        },
                    }
                per_group_sw_items[t_key] = (gname, acct_panels)

            if not per_group_sw_items:
                per_group_sw_items["group_rule"] = ("群聊独立订阅与标签配置", {})

            # 若配置数据发生了规范化或持久化更新，立即写回配置文件磁盘，防止刷新页面丢失！
            if dirty and hasattr(self.config, "save_config"):
                try:
                    self.config.save_config()
                except Exception as save_err:
                    logger.debug(f"[TwitterRSS] 保存单账号开关配置跳过: {save_err}")

            def _apply_options_to_schema_dict(s_dict: dict[str, Any]) -> bool:
                original_schema = copy.deepcopy(s_dict)
                changed_flag = False
                for key, (description, hint) in {
                    "vision_system_prompt": (
                        '图片筛选：系统提示词',
                        '定义图片识别与翻译助手角色。留空使用默认值。',
                    ),
                    "vision_filter_instructions": (
                        '图片筛选：任务提示词',
                        '自定义图片标签识别与翻译要求。各群标签、推文内容、图片和 JSON 返回格式由插件自动附加，无需占位符；标签名称应原样返回。留空使用默认值。',
                    ),
                    "text_system_prompt": (
                        '文本筛选：系统提示词',
                        '定义推文价值判断与翻译助手角色。留空使用默认值。',
                    ),
                    "text_filter_instructions": (
                        '文本筛选：任务提示词',
                        '自定义文本评估与翻译要求。各群独立文本筛选标准、作者、正文、标签和 JSON 返回格式由插件自动附加，无需占位符。留空使用默认值。',
                    ),
                }.items():
                    s_dict[key] = {
                        "description": description, "type": "text",
                        "default": AI_PROMPT_DEFAULTS[key], "hint": hint,
                    }
                s_dict["enable_japanese_furigana"] = {
                    "description": "日语原文汉字注音", "type": "bool", "default": True,
                    "hint": "在日语原文与引用推文的汉字上方显示小号平假名或罗马音，正文和话题标签均支持。不修改中文翻译；本地词典不调用 AI，专名及多音字读音可能不准确。纯汉字且无假名的内容不自动注音。",
                }
                s_dict["japanese_furigana_style"] = {
                    "description": "日语原文注音样式", "type": "string", "default": "平假名",
                    "options": ["平假名", "罗马音"],
                    "hint": "开启日语原文汉字注音后生效：在汉字上方显示平假名或赫本式罗马音。正文、话题标签和引用推文使用同一样式。",
                }
                s_dict["include_external_links"] = {
                    "description": "推送时附带站外链接", "type": "bool", "default": True,
                    "hint": "自动附带推文正文、RSS 超链接及引用推文中的站外 HTTP(S) 链接，以可点击文本发送并去重。排除 X/Twitter、自有媒体域名及常见推特镜像；短链优先使用订阅源提供的展开地址。",
                }
                s_dict["direct_link_force_push"] = {
                    "description": "/tw 链接强制推送", "type": "bool", "default": True,
                    "hint": "开启时，发送 /tw <推文链接> 会跳过本群账号类型、视觉标签和文本价值筛选，处理翻译后直接渲染发送；关闭后按当前群聊规则审查。",
                }
                test_field = copy.deepcopy(s_dict.get("test_push_tweet_count") or s_dict.get("fetch_config", {}).get("items", {}).get("test_push_tweet_count", {}))
                test_field.update({
                    "description": "随机测试默认订阅数量", "type": "int", "default": 3,
                    "hint": "/tw test 3 只随机测试本群 3 个订阅，各抽取 1 条推文，失败或无候选时不扩展到其他订阅。/tw test <账号> 2 仅从指定账号随机抽取 2 条。沿用本群筛选规则。",
                })
                s_dict["test_push_tweet_count"] = test_field
                s_dict["http_proxy"] = {
                    "description": "HTTP/HTTPS 代理地址（可选）", "type": "string", "default": "",
                    "hint": "支持 127.0.0.1:7890，省略协议时自动补 http://；也可填写完整 HTTP/HTTPS 或 SOCKS5 地址（SOCKS 需 socksio）。留空不指定代理。格式无效时记录错误并暂停后台任务，修正后重载生效。",
                }
                concurrency_fields = {
                    "fetch_concurrency": {
                        "description": "订阅抓取并发数", "type": "int", "default": 4,
                        "hint": "同时抓取不同账号或标签的任务数，范围 1~12。优先分散到不同站点；同一源站串行并保留请求间隔。",
                    },
                    "processing_concurrency": {
                        "description": "分群筛选推送并发数", "type": "int", "default": 3,
                        "hint": "同时执行分群 AI 筛选与推送的任务数，范围 1~8。各群独立评估，同一群按队列处理。",
                    },
                    "request_interval_seconds": {
                        "description": "同源站订阅抓取间隔秒数（防高频限流）", "type": "float", "default": 1.5,
                        "hint": "同一源站两次订阅请求开始时间的最小间隔；不同站点可并发。FxTwitter、FixupX 和 FxTwitter API 共用限速。429 按 Retry-After 冷却并回退。",
                    },
                    "max_video_download_mb": {
                        "description": "单个视频最大下载大小（MB）", "type": "int", "default": 256,
                        "hint": "推文视频超过此大小时保留视频封面但跳过完整视频下载，避免占满缓存和发送接口。",
                    },
                }
                for field, definition in concurrency_fields.items():
                    if s_dict.get(field) != definition:
                        s_dict[field] = definition
                        changed_flag = True
                search_fields = {
                    "hashtag_search_urls": {
                        "description": "标签搜索源（按顺序尝试）", "type": "list", "default": [],
                        "hint": "列表第一项为主源，其余按顺序回退。每项须含 {query}，插件会替换为编码后的 #标签。留空恢复内置公共源，无需密钥，可能限流。只填一项时不回退。",
                    },
                    "hashtag_search_url": {
                        "description": "旧版标签搜索主源", "type": "string", "default": "", "invisible": True,
                    },
                    "hashtag_search_fallback_urls": {
                        "description": "旧版标签搜索回退源", "type": "list", "default": [], "invisible": True,
                    },
                }
                for field, definition in search_fields.items():
                    if s_dict.get(field) != definition:
                        s_dict[field] = definition
                        changed_flag = True
                try:
                    templates_dict = s_dict.get("group_subscriptions", {}).get("templates", {})
                    if not isinstance(templates_dict, dict) or "group_rule" not in templates_dict:
                        return False
                    base_tmpl = copy.deepcopy(templates_dict["group_rule"])

                    for old_k in list(templates_dict.keys()):
                        if old_k.startswith("group_rule_") and old_k not in per_group_sw_items:
                            templates_dict.pop(old_k, None)
                            changed_flag = True

                    for t_key, (gname, acct_panels) in per_group_sw_items.items():
                        if t_key not in templates_dict:
                            templates_dict[t_key] = copy.deepcopy(base_tmpl)
                            changed_flag = True
                        tmpl_obj = templates_dict[t_key]
                        tag_field = {
                            "description": "本群订阅的推特标签列表",
                            "type": "list", "default": [],
                            "hint": "按 #标签 搜索不限账号的推文，例如 原神、ブルアカ，可省略 #。需配置标签搜索 RSS 接口；与图片 AI 筛选标签不同。",
                        }
                        if tmpl_obj["items"].get("twitter_hashtags") != tag_field:
                            reordered = {}
                            for field_key, field_value in tmpl_obj["items"].items():
                                if field_key == "twitter_hashtags":
                                    continue
                                reordered[field_key] = field_value
                                if field_key == "twitter_accounts":
                                    reordered["twitter_hashtags"] = tag_field
                            tmpl_obj["items"] = reordered
                            changed_flag = True
                        expected_name = (
                            "群聊独立订阅与标签配置"
                            if t_key == "group_rule"
                            else f"群聊独立订阅与标签配置 ({gname})"
                        )
                        if tmpl_obj.get("name") != expected_name:
                            tmpl_obj["name"] = expected_name
                            changed_flag = True

                        sw_obj = tmpl_obj.get("items", {}).get("account_switches")
                        if isinstance(sw_obj, dict):
                            group = next((rule for rule in rules if rule.get("__template_key") == t_key), {})
                            overrides = group.get("account_type_overrides", {})
                            choices = []
                            fields = {}
                            for account in acct_panels:
                                summary = self._format_override_summary(overrides.get(account.lower(), {}))
                                choice = (f"{account} [已修改: {summary}]" if summary else account) + self._account_availability_suffix(account)
                                choices.append(choice)
                                for key, label in (("push_retweet", "转推 (RT)"), ("push_quote_retweet", "引用转推"), ("push_reply", "回复"), ("push_text", "纯文字"), ("push_image", "图片")):
                                    fields[f"ov_{account}__{key}"] = {
                                        "description": label, "type": "string", "default": "默认",
                                        "options": ["默认", "推送", "直接推送", "不推送"],
                                        "condition": {"account_switches.account": choice},
                                    }
                            fields = {"account": {"description": "账号", "type": "string", "default": choices[0] if choices else "", "options": choices}, **fields}
                            expected = {
                                "description": "单账号独立推送开关",
                                "type": "object",
                                "items": fields,
                            }
                            if sw_obj != expected:
                                tmpl_obj["items"]["account_switches"] = expected
                                changed_flag = True
                except Exception:
                    pass
                self._group_config_schema(s_dict)
                return s_dict != original_schema

            # 1. 更新内存中的 config.schema 及 AstrBot StarMetadata.config_schema（实时生效无需重启）
            mem_schema = getattr(self.config, "schema", None)
            if isinstance(mem_schema, dict):
                _apply_options_to_schema_dict(mem_schema)

            ctx_obj = getattr(self, "context", None)
            if ctx_obj is not None and hasattr(ctx_obj, "get_all_stars"):
                try:
                    for star_meta in ctx_obj.get_all_stars() or []:
                        if getattr(star_meta, "name", "") == "astrbot_plugin_twitter_rss":
                            cs = getattr(star_meta, "config_schema", None)
                            if isinstance(cs, dict):
                                _apply_options_to_schema_dict(cs)
                except Exception:
                    pass

            # 2. 更新插件目录下的 _conf_schema.json 文件
            schema_file = pathlib.Path(__file__).resolve().parent / "_conf_schema.json"
            if schema_file.exists():
                disk_schema = json.loads(schema_file.read_text(encoding="utf-8"))
                if _apply_options_to_schema_dict(disk_schema):
                    schema_file.write_text(
                        json.dumps(disk_schema, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
        except Exception as e:
            logger.debug(f"[TwitterRSS] 同步已订阅账号至下拉选项跳过: {e}")

    def _get_group_rules(self) -> list[dict[str, Any]]:
        raw = self._get_setting("group_subscriptions", [])
        if not isinstance(raw, list):
            return []
        return [
            r
            for r in raw
            if isinstance(r, dict)
            and str(r.get("__template_key", "group_rule")).startswith("group_rule")
        ]

    def _get_account_rule_cards(self) -> list[dict[str, Any]]:
        """获取在 group_subscriptions 中添加的所有【单账号独立推送开关 (account_rule)】卡片"""
        raw = self._get_setting("group_subscriptions", [])
        cards: list[dict[str, Any]] = []
        if isinstance(raw, list):
            for r in raw:
                if isinstance(r, dict) and r.get("__template_key") == "account_rule":
                    cards.append(r)
                elif isinstance(r, dict) and isinstance(r.get("account_rules"), list):
                    for sub_r in r["account_rules"]:
                        if isinstance(sub_r, dict):
                            cards.append(sub_r)
        return cards

    def _resolve_target_umo(self, target_umo: str) -> str:
        """将纯数字群号自动解析为完整 unified_msg_origin"""
        t = str(target_umo or "").strip()
        if not t:
            return ""
        if ":" in t:
            return t
        umo_map: dict[str, str] = self.state.get("group_umo_map", {})
        if t in umo_map:
            return umo_map[t]
        return f"aiocqhttp:GroupMessage:{t}"

    def _record_event_umo(self, event: AstrMessageEvent):
        umo = str(event.unified_msg_origin or "").strip()
        gid = ""
        if hasattr(event, "get_group_id"):
            try:
                gid = str(event.get_group_id() or "").strip()
            except Exception:
                gid = ""
        if gid and umo:
            umo_map = self.state.setdefault("group_umo_map", {})
            if umo_map.get(gid) != umo:
                umo_map[gid] = umo

    def _find_or_create_group_rule(
        self, event: AstrMessageEvent, create_if_missing: bool = True
    ) -> dict[str, Any] | None:
        """查找或自动创建当前群聊/会话对应的独立订阅与标签过滤配置"""
        self._record_event_umo(event)
        umo = str(event.unified_msg_origin or "").strip()
        gid = ""
        if hasattr(event, "get_group_id"):
            try:
                gid = str(event.get_group_id() or "").strip()
            except Exception:
                gid = ""

        rules = self._get_group_rules()
        for r in rules:
            cfg_target = str(r.get("target_umo", "") or "").strip()
            if cfg_target == umo or (gid and cfg_target == gid):
                if cfg_target != umo and umo:
                    r["target_umo"] = umo
                    self._save_plugin_config()
                return r

        if not create_if_missing:
            return None

        # 如果有一条未绑定 target_umo 的模板配置，自动将其绑定到当前会话
        for r in rules:
            if not str(r.get("target_umo", "") or "").strip():
                r["target_umo"] = umo
                if not r.get("group_name") or r.get("group_name") == "未命名群聊":
                    r["group_name"] = f"群聊 {gid}" if gid else f"会话 {umo.split(':')[-1]}"
                self._save_plugin_config()
                return r

        new_rule: dict[str, Any] = {
            "__template_key": "group_rule",
            "group_name": f"群聊 {gid}" if gid else f"会话 {umo.split(':')[-1]}",
            "target_umo": umo,
            "twitter_accounts": [],
            "twitter_hashtags": [],
            "account_switches": {},
            "enable_vision_tag_filter": True,
            "must_include_image_tags": ["二次元"],
            "any_include_image_tags": ["插画", "美少女", "萝莉", "立绘", "动漫角色"],
            "exclude_image_tags": ["NSFW", "血腥暴力", "广告二维码", "纯文字聊天截图"],
            "enable_text_ai_filter": True,
            "text_filter_prompt": (
                "请判断这条推文是否值得推送：重要动态、有趣创作、高质量作品分享值得推送；"
                "纯广告、无意义水帖不值得推送。"
            ),
            "enable_daily_digest": True,
        }
        rules.append(new_rule)
        self.config["group_subscriptions"] = rules
        self._save_plugin_config()
        return new_rule

    @staticmethod
    def _clean_str_list(raw: Any) -> list[str]:
        if not isinstance(raw, list):
            return []
        return [str(x).strip() for x in raw if str(x).strip()]

    @classmethod
    def _get_rule_accounts(cls, rule: dict[str, Any]) -> list[str]:
        raw_list = cls._clean_str_list(rule.get("twitter_accounts", []))
        res: list[str] = []
        seen_lower: set[str] = set()
        for item in raw_list:
            clean_h = cls._extract_clean_handle(item)
            if clean_h and clean_h.lower() not in seen_lower:
                seen_lower.add(clean_h.lower())
                res.append(clean_h)
        return res

    @classmethod
    def _get_rule_hashtags(cls, rule: dict[str, Any]) -> list[str]:
        tags: dict[str, str] = {}
        for raw in cls._clean_str_list(rule.get("twitter_hashtags", [])):
            tag = raw.lstrip("#＃").strip()
            if tag and re.fullmatch(r"\w+", tag, flags=re.UNICODE):
                tags.setdefault(tag.casefold(), tag)
        return list(tags.values())

    @staticmethod
    def _tweet_identity(tweet_or_id: Any) -> str:
        if isinstance(tweet_or_id, dict):
            raw = str(tweet_or_id.get("id") or "")
            link = str(tweet_or_id.get("link") or "")
        else:
            raw, link = str(tweet_or_id), ""
        match = re.search(r"/status(?:es)?/(\d+)", raw) or re.search(r"/status(?:es)?/(\d+)", link)
        return match.group(1) if match else raw

    @staticmethod
    def _tweet_contains_hashtag(tweet: dict[str, Any], tag: str) -> bool:
        """Return true only when the tweet visibly contains the exact hashtag token."""
        normalized_tag = unicodedata.normalize("NFKC", str(tag or "")).strip().lstrip("#＃").casefold()
        if not normalized_tag:
            return False
        text_parts = [
            tweet.get("text", ""),
            tweet.get("title", ""),
            tweet.get("orig_body", ""),
            " ".join(tweet.get("orig_tags", []) or []),
        ]
        haystack = unicodedata.normalize("NFKC", "\n".join(str(part or "") for part in text_parts)).casefold()
        # Strip URLs so URL fragments like https://x.com/u/status/1#m never match.
        haystack = re.sub(r"https?://\S+", " ", haystack)
        # Hashtag subscriptions require the # marker and an exact token. Allowing
        # non-ASCII word characters before # supports CJK tweets without spaces
        # (e.g. 新作描きました#ブルアカ) and chained tags (#原神#ブルアカ) while still
        # rejecting keyword-only matches and ASCII word fragments (foo#bar, ##tag).
        for chain in re.finditer(r"(?<![A-Za-z0-9_#])(?:#\w+)+", haystack, flags=re.UNICODE):
            tokens = [token for token in chain.group(0).split("#") if token]
            if normalized_tag in tokens:
                return True
        return False

    def _matches_rule_subscription(self, tweet: dict[str, Any], rule: dict[str, Any]) -> bool:
        accounts = {account.casefold() for account in self._get_rule_accounts(rule)}
        tags = {tag.casefold() for tag in self._get_rule_hashtags(rule)}
        matched_tags = {str(tag).casefold() for tag in tweet.get("subscription_hashtags", [])}
        if tweet.get("subscription_hashtag"):
            matched_tags.add(str(tweet["subscription_hashtag"]).casefold())
        if str(tweet.get("username", "")).casefold() in accounts:
            return True
        return any(
            tag in matched_tags and self._tweet_contains_hashtag(tweet, tag)
            for tag in tags
        )
