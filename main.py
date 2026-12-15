"""AstrBot Twitter RSS Plugin."""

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
from .ai_filter import AiFilterMixin
from .fetcher_media import FetcherMediaMixin
from .render_push import RenderPushMixin
from .storage_config import StorageConfigMixin


@register(
    "astrbot_plugin_twitter_rss",
    "AstrBotUser",
    "按照推特 RSS 订阅获取推文，支持按群聊独立配置订阅账号与视觉标签过滤（必须包含+任意匹配+排除标签）、无黑边推文卡片渲染（含正文与蓝色标签翻译）+原图单独发送，以及每日24小时精选新闻长图推送",
    "v1.4.0",
    "https://github.com/AstrBotDevs/astrbot_plugin_twitter_rss",
)
class TwitterRssPlugin(StorageConfigMixin, FetcherMediaMixin, AiFilterMixin, RenderPushMixin, Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config: AstrBotConfig | dict[str, Any] = config if config is not None else {}
        if self._migrate_grouped_config() and hasattr(self.config, "save_config"):
            self.config.save_config()

        # 自动检测并迁移旧版失效的 rsshub.app 官方默认地址
        curr_base = str(self._get_setting("rss_base_url", "") or "").strip()
        if "rsshub.app/twitter/" in curr_base:
            self.config.setdefault("source_config", {})["rss_base_url"] = "https://fxtwitter.com/{username}/feed.xml"
            self._save_plugin_config()

        # 使用框架规范的 StarTools.get_data_dir 获取持久化数据目录
        try:
            data_dir = StarTools.get_data_dir("astrbot_plugin_twitter_rss")
        except TypeError:
            data_dir = StarTools.get_data_dir()
        self.data_dir = pathlib.Path(str(data_dir))
        self.image_cache_dir = self.data_dir / "image_cache"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.image_cache_dir.mkdir(parents=True, exist_ok=True)

        self.state_file = self.data_dir / "state.json"
        self.history_file = self.data_dir / "tweets_24h.json"
        self.digest_archive_dir = self.data_dir / "digest_archive"
        self.digest_archive_dir.mkdir(parents=True, exist_ok=True)
        self.digest_archive_file = self.data_dir / "digest_archive.json"

        self.state: dict[str, Any] = self._load_json_sync(
            self.state_file,
            default={
                "seen_ids": {},  # {f"{umo}::{account}": [tweet_id, ...]}
                "initialized_keys": [],  # [f"{umo}::{account}", ...]
                "last_digest_date": "",
                "group_umo_map": {},  # {group_id: unified_msg_origin}
            },
        )
        self.history_tweets: list[dict[str, Any]] = self._load_json_sync(
            self.history_file, default=[]
        )
        self.digest_archive: dict[str, dict[str, Any]] = self._load_json_sync(
            self.digest_archive_file, default={}
        )

        # 自动将旧版全局配置平滑迁移到按群聊分类的 group_subscriptions 中
        self._migrate_legacy_config()
        self._sync_subscribed_accounts_to_schema()

        self.http_client: httpx.AsyncClient | None = None
        self._not_found_accounts: set[str] = set()
        self._user_profile_cache: dict[str, dict[str, str]] = {}
        self._status_detail_cache: dict[str, dict[str, Any]] = {}
        self._poll_task: asyncio.Task | None = None
        self._digest_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._http_reinit_lock = asyncio.Lock()
        self._started = False

        # 确保在 WebUI 保存配置或热重载重新实例化插件时，即使未再次触发 on_astrbot_loaded 也能自动启动后台轮询与日志输出
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._ensure_started())
        except RuntimeError:
            pass

    def _migrate_legacy_config(self):
        """如果旧配置中有全局 twitter_accounts 或 push_targets，且 group_subscriptions 为空，则自动迁移"""
        groups = self._get_setting("group_subscriptions")
        if isinstance(groups, list) and len(groups) > 0:
            return

        old_targets = [
            str(x).strip()
            for x in (self._get_setting("push_targets", []) or [])
            if str(x).strip()
        ]
        old_accounts = [
            str(x).strip().lstrip("@")
            for x in (self._get_setting("twitter_accounts", []) or [])
            if str(x).strip()
        ]
        if not old_targets and not old_accounts:
            return

        old_must = [
            str(x).strip()
            for x in (self._get_setting("must_include_image_tags", []) or [])
            if str(x).strip()
        ]
        old_any = [
            str(x).strip()
            for x in (
                self._get_setting("any_include_image_tags")
                or self._get_setting("include_image_tags")
                or ["插画", "二次元"]
            )
            if str(x).strip()
        ]
        old_exc = [
            str(x).strip()
            for x in (
                self._get_setting("exclude_image_tags")
                or ["NSFW", "血腥暴力", "广告二维码"]
            )
            if str(x).strip()
        ]

        migrated: list[dict[str, Any]] = []
        target_list = old_targets if old_targets else [""]
        for idx, umo in enumerate(target_list, start=1):
            gname = umo.split(":")[-1] if umo else f"默认订阅群 {idx}"
            migrated.append(
                {
                    "__template_key": "group_rule",
                    "group_name": f"群聊 {gname}",
                    "target_umo": umo,
                    "twitter_accounts": list(old_accounts),
                    "enable_vision_tag_filter": bool(
                        self._get_setting("enable_vision_tag_filter", True)
                    ),
                    "must_include_image_tags": list(old_must),
                    "any_include_image_tags": list(old_any),
                    "exclude_image_tags": list(old_exc),
                    "enable_text_ai_filter": bool(
                        self._get_setting("enable_text_ai_filter", True)
                    ),
                    "text_filter_prompt": str(
                        self._get_setting(
                            "text_filter_prompt",
                            "请判断这条推文是否值得推送：重要动态、有趣创作、高质量作品分享值得推送；纯广告、无意义水帖不值得推送。",
                        )
                    ),
                    "enable_daily_digest": True,
                }
            )
        self.config["group_subscriptions"] = migrated
        self._save_plugin_config()
        logger.info(f"[TwitterRSS] 已将旧版配置平滑迁移为 {len(migrated)} 个分群独立配置。")

    async def initialize(self):
        await self._ensure_started()

    @filter.on_astrbot_loaded()
    async def on_astrbot_loaded(self):
        await self._ensure_started()

    async def _ensure_started(self):
        if self._started:
            return
        self._started = True
        try:
            await self._init_http_client()
        except (ValueError, ImportError) as exc:
            self._started = False
            logger.error(f"[TwitterRSS] HTTP 客户端初始化失败，后台任务暂未启动：{exc}。请修改代理配置后重载插件。")
            return
        self._poll_task = asyncio.create_task(self._poll_loop())
        self._digest_task = asyncio.create_task(self._digest_loop())
        rules = self._get_group_rules()
        total_accts = sum(len(self._get_rule_accounts(r)) for r in rules)
        interval_min = max(2, int(self._get_setting("poll_interval_minutes", 15) or 15))
        logger.info(
            f"[TwitterRSS] 插件后台服务已启动 | 分群规则数: {len(rules)} 个 | 累计订阅账号: {total_accts} 个 | 轮询间隔: {interval_min} 分钟"
        )

    @staticmethod
    def _normalize_proxy_url(value: Any) -> str | None:
        proxy = str(value or "").strip()
        if not proxy:
            return None
        if proxy.startswith("//"):
            proxy = "http:" + proxy
        elif "://" not in proxy:
            proxy = "http://" + proxy
        try:
            parsed = urlsplit(proxy)
            if parsed.scheme.lower() not in {"http", "https", "socks5", "socks5h"}:
                raise ValueError
            if not parsed.hostname or any(ch.isspace() for ch in parsed.hostname):
                raise ValueError
            if parsed.port is not None and parsed.port < 1:
                raise ValueError
            if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
                raise ValueError
        except ValueError:
            raise ValueError("代理地址格式无效，支持 127.0.0.1:7890 或 http://127.0.0.1:7890 等格式") from None
        return parsed._replace(scheme=parsed.scheme.lower()).geturl()

    async def _init_http_client(self):
        proxy = self._normalize_proxy_url(self._get_setting("http_proxy", ""))
        headers = {
            "User-Agent": (
                "AstrBot-TwitterRSS/1.3 (RSS Feed Reader; TelegramBot; "
                "+https://github.com/AstrBotDevs/AstrBot)"
            ),
            "Accept": (
                "application/rss+xml, application/atom+xml, application/xml, "
                "text/xml, application/json, */*;q=0.8"
            ),
        }
        try:
            new_client = httpx.AsyncClient(
                headers=headers,
                proxy=proxy,
                timeout=httpx.Timeout(14.0, connect=7.0, pool=5.0),
                limits=httpx.Limits(max_keepalive_connections=16, max_connections=32),
                follow_redirects=True,
            )
        except ImportError:
            raise ImportError("当前环境缺少 SOCKS 代理依赖，请安装 socksio 或改用 HTTP 代理") from None
        except (ValueError, httpx.InvalidURL):
            raise ValueError("无法创建 HTTP 客户端，请检查代理地址的协议、主机及端口格式") from None
        old_client = self.http_client
        self.http_client = new_client
        if not hasattr(self, "_http_users"):
            self._http_users = {}
            self._http_retired = set()
        if old_client and not old_client.is_closed:
            if self._http_users.get(old_client, 0):
                self._http_retired.add(old_client)
            else:
                await old_client.aclose()

    async def _http_get_with_recovery(self, url: str, **kwargs) -> httpx.Response:
        """Bound request lifetime and replace a stalled pool without aborting other requests."""
        if not hasattr(self, "_http_slots"):
            self._http_slots = asyncio.Semaphore(16)
            self._http_users = {}
            self._http_retired = set()
        async with self._http_slots:
            for attempt in range(2):
                async with self._http_reinit_lock:
                    if not self.http_client or self.http_client.is_closed:
                        await self._init_http_client()
                    client = self.http_client
                    self._http_users[client] = self._http_users.get(client, 0) + 1
                try:
                    try:
                        return await asyncio.wait_for(client.get(url, **kwargs), timeout=35)
                    except asyncio.TimeoutError as exc:
                        raise httpx.ReadTimeout("HTTP 请求总耗时超过 35 秒", request=httpx.Request("GET", url)) from exc
                except httpx.PoolTimeout:
                    if attempt:
                        raise
                    async with self._http_reinit_lock:
                        if self.http_client is client:
                            await self._init_http_client()
                            logger.warning(f"[TwitterRSS] 本地 HTTP 连接池阻塞，已重建并重试（非源站封禁）: {url}")
                finally:
                    self._http_users[client] -= 1
                    if not self._http_users[client]:
                        self._http_users.pop(client)
                        if client in self._http_retired:
                            self._http_retired.remove(client)
                            await client.aclose()

    def _feed_host(self, url: str) -> str:
        host = (urlsplit(url).hostname or "").lower()
        # Keep mirrors independent.  A timeout on fxtwitter.com must not suppress
        # fixupx.com or api.fxtwitter.com, otherwise fallback is defeated.
        return host or "unknown"

    def _feed_hosts(self) -> dict[str, dict[str, Any]]:
        if not hasattr(self, "_feed_host_states"):
            self._feed_host_states = {}
        return self._feed_host_states

    def _prioritize_feed_urls(self, urls: list[str]) -> list[str]:
        hosts = self._feed_hosts()
        now = time.monotonic()
        def priority(url):
            state = hosts.get(self._feed_host(url), {})
            return (state.get("cooldown", 0) > now, state.get("pending", 0), state.get("next", 0))
        return sorted(urls, key=priority)

    def _cool_down_feed(self, url: str, seconds: float = 30, reason: str = "") -> None:
        state = self._feed_hosts().setdefault(self._feed_host(url), {})
        now = time.monotonic()
        state["cooldown"] = max(state.get("cooldown", 0), now + max(1.0, seconds))
        state["failures"] = min(10, int(state.get("failures", 0) or 0) + 1)
        if reason:
            state["cooldown_reason"] = reason

    async def _fetch_feed_response(self, url: str) -> httpx.Response:
        """Serialize feed requests per upstream; other upstreams remain concurrent."""
        state = self._feed_hosts().setdefault(self._feed_host(url), {})
        lock = state.setdefault("lock", asyncio.Lock())
        state["pending"] = state.get("pending", 0) + 1
        try:
            async with lock:
                if state.get("cooldown", 0) > time.monotonic():
                    remain = max(1, int(state["cooldown"] - time.monotonic()))
                    host = self._feed_host(url)
                    raise RuntimeError(f"源站 {host} 冷却中（约 {remain} 秒），尝试其他源")
                delay = state.get("next", 0) - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                interval = max(0.3, float(self._get_setting("request_interval_seconds", 1.5) or 1.5))
                state["next"] = time.monotonic() + interval
                try:
                    resp = await self._http_get_with_recovery(url)
                except httpx.PoolTimeout:
                    # Local resource exhaustion is not evidence that this host failed.
                    raise
                except httpx.ConnectTimeout:
                    # A failed TCP connect can be caused by a transient route or
                    # proxy issue.  Cool only this exact host briefly.
                    self._cool_down_feed(url, 8, "connect timeout")
                    raise
                except httpx.ReadTimeout:
                    self._cool_down_feed(url, 15, "read timeout")
                    raise
                except httpx.RequestError:
                    self._cool_down_feed(url, 20, "request error")
                    raise
                if resp.status_code == 429:
                    retry_after = resp.headers.get("Retry-After", "60")
                    try:
                        seconds = float(retry_after)
                    except (ValueError, TypeError):
                        try:
                            seconds = email.utils.parsedate_to_datetime(retry_after).timestamp() - time.time()
                        except (ValueError, TypeError, OverflowError):
                            seconds = 60
                    self._cool_down_feed(url, max(1, seconds), "HTTP 429")
                elif resp.status_code == 403:
                    self._cool_down_feed(url, 60, "HTTP 403")
                elif resp.status_code in (410, 418, 451):
                    self._cool_down_feed(url, 120, f"HTTP {resp.status_code}")
                elif resp.status_code >= 500:
                    self._cool_down_feed(url, 30, f"HTTP {resp.status_code}")
                elif 200 <= resp.status_code < 400:
                    # A healthy response clears a previous transient cooldown.
                    state["failures"] = 0
                    state.pop("cooldown", None)
                    state.pop("cooldown_reason", None)
                return resp
        finally:
            state["pending"] -= 1

    async def terminate(self):
        self._started = False
        for task in (self._poll_task, self._digest_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        if self.http_client and not self.http_client.is_closed:
            await self.http_client.aclose()
        for retired in list(getattr(self, "_http_retired", set())):
            await retired.aclose()
        logger.info("[TwitterRSS] 插件后台任务与 HTTP 客户端已安全关闭。")

    async def _poll_loop(self):
        await asyncio.sleep(8)
        while self._started:
            try:
                await self.check_all_accounts(manual=False)
                await self._cleanup_image_cache()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[TwitterRSS] 定时轮询推文异常: {e}")

            interval_min = max(2, int(self._get_setting("poll_interval_minutes", 15) or 15))
            await asyncio.sleep(interval_min * 60)

    async def _digest_tick(self):
        """Retry each group's scheduled edition until local midnight, persisting successes."""
        if not self._get_setting("enable_daily_digest", True):
            return
        now = datetime.datetime.now()
        target_time = str(self._get_setting("daily_digest_time", "08:30") or "08:30").strip()
        hour, minute = map(int, target_time.split(":"))
        scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        today = now.strftime("%Y-%m-%d")
        jobs = self.state.setdefault("digest_deliveries", {})
        for umo in list(jobs):
            if jobs[umo].get("date") != today:
                del jobs[umo]
        if now < scheduled:
            return
        for rule in self._get_group_rules():
            if not rule.get("enable_daily_digest", True):
                continue
            umo = self._resolve_target_umo(rule.get("target_umo", ""))
            if not umo:
                continue
            job = jobs.setdefault(umo, {"date": today, "scheduled_at": scheduled.isoformat(),
                                        "sent": False, "retry_at": 0})
            if job.get("sent") or job.get("terminal_error") or time.time() < job.get("retry_at", 0):
                continue
            edition_time = datetime.datetime.fromisoformat(job["scheduled_at"])
            if datetime.datetime.now().date() != edition_time.date():
                break
            job["retry_at"] = time.time() + 300
            await self._save_state()
            try:
                archive = self.digest_archive.get(umo, {}).get(today, {})
                if archive and archive.get("scheduled_at") == job["scheduled_at"]:
                    ok, path = await self._get_or_rerender_archived_digest(umo, today)
                    if not ok:
                        raise RuntimeError("当日日报归档无法恢复")
                    if datetime.datetime.now().date() != edition_time.date():
                        break
                    result = await self._send_to_umo(umo, MessageChain([self._make_image_comp(path)]))
                    if result is False:
                        raise RuntimeError("日报发送失败")
                    sent = True
                else:
                    sent, _ = await self.run_daily_digest(target_rule=rule, scheduled_at=edition_time)
                if sent:
                    job["sent"] = True
                    logger.info(f"[TwitterRSS] 群[{rule.get('group_name')}] {today} {target_time} 日报已送达，不再补发")
                else:
                    logger.warning(f"[TwitterRSS] 群[{rule.get('group_name')}] 当日日报未送达，5 分钟后重试，跨日停止")
            except Exception as exc:
                if self._is_non_retryable_delivery_error(exc):
                    job["terminal_error"] = f"消息内容违规: {exc}"
                    job["retry_at"] = 0
                    logger.error(f"[TwitterRSS] 群[{rule.get('group_name')}] 当日日报因消息内容违规停止重试: {exc}")
                else:
                    logger.warning(f"[TwitterRSS] 群[{rule.get('group_name')}] 当日日报补发失败，5 分钟后重试，跨日停止: {exc}")
            if not job.get("sent") and not job.get("terminal_error"):
                job["retry_at"] = time.time() + 300
            await self._save_state()

    async def _digest_loop(self):
        await asyncio.sleep(15)
        while self._started:
            try:
                await self._digest_tick()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"[TwitterRSS] 每日新闻定时任务异常: {exc}")
            await asyncio.sleep(30)

    async def _cleanup_image_cache(self):
        def _clean():
            cutoff = time.time() - 36 * 3600
            for f in self.image_cache_dir.glob("*"):
                try:
                    if f.is_file() and f.stat().st_mtime < cutoff:
                        f.unlink(missing_ok=True)
                except Exception:
                    pass

        await asyncio.to_thread(_clean)

    @staticmethod
    def _has_admin_permission(event: AstrMessageEvent) -> bool:
        """
        检查发送者是否具备群聊管理员/群主权限或 AstrBot 机器人管理员权限：
        兼容 AstrBot 原生 event.is_admin()、event.role、message_obj.sender.role 以及 OneBot/QQ官方 raw_message 角色字段
        """
        try:
            if hasattr(event, "is_admin") and callable(event.is_admin) and event.is_admin():
                return True
        except Exception:
            pass

        role_str = str(getattr(event, "role", "") or "").lower()
        if role_str in ("admin", "owner", "administrator", "creator", "superuser"):
            return True

        msg_obj = getattr(event, "message_obj", None)
        if msg_obj is not None:
            sender = getattr(msg_obj, "sender", None)
            if sender is not None:
                s_role = str(getattr(sender, "role", "") or "").lower()
                if s_role in ("admin", "owner", "administrator", "creator"):
                    return True
            raw_msg = getattr(msg_obj, "raw_message", None)
            if isinstance(raw_msg, dict):
                raw_sender = raw_msg.get("sender")
                if isinstance(raw_sender, dict):
                    r_role = str(raw_sender.get("role") or "").lower()
                    if r_role in ("admin", "owner", "administrator", "creator"):
                        return True

        return False

    @filter.command_group("tw")
    def tw(self):
        """推特 RSS 分群独立订阅与标签过滤管理指令组"""
        pass

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def tw_direct_link(self, event: AstrMessageEvent):
        """Parse ``/tw <status URL>`` and render/send it using the current group rule."""
        url = self._extract_direct_tweet_url(event)
        if not url:
            return
        rule = self._find_or_create_group_rule(event, create_if_missing=False)
        if not rule:
            yield event.plain_result("当前群聊未绑定订阅配置，请先使用 /tw sub。")
            return
        try:
            tweet = await self._build_tweet_from_status_url(url)
            if not tweet:
                yield event.plain_result("⚠️ 无法解析该推文链接，请确认链接来自 X/Twitter 且推文可访问。")
                return
            prepared = await self._prepare_tweet_media(tweet)
            force_push = bool(self._get_setting("direct_link_force_push", True))
            if force_push:
                enriched = dict(prepared)
                translation = await self._translate_only_without_filter(enriched)
                if translation.get("translated_body") and enriched.get("orig_body"):
                    enriched["translated_body"] = translation["translated_body"]
                if translation.get("translated_tags"):
                    enriched["translated_tags"] = translation["translated_tags"]
                logger.info(
                    f"[TwitterRSS] /tw 链接 {enriched.get('id')} (@{enriched.get('username')}) "
                    "启用强制推送，跳过当前群聊筛选规则"
                )
            else:
                worth, enriched = await self.evaluate_tweet_for_group(prepared, rule)
                if not worth:
                    yield event.plain_result("ℹ️ 该推文未通过本群筛选规则，未发送。")
                    return
            sent = await self.push_tweet_to_umo(enriched, event.unified_msg_origin, group_rule=rule)
            if sent is False:
                yield event.plain_result("⚠️ 推文解析成功，但发送失败，请检查群聊主动消息权限。")
                return
            return
        except Exception as exc:
            logger.error(f"[TwitterRSS] /tw 链接处理失败 ({url}): {exc}")
            yield event.plain_result("⚠️ 处理推文链接失败，请稍后重试。")

    @tw.command("sub")
    async def tw_sub(self, event: AstrMessageEvent, group_name: str = ""):
        """绑定/初始化当前群聊的独立订阅配置"""
        rule = self._find_or_create_group_rule(event, create_if_missing=True)
        if group_name.strip():
            rule["group_name"] = group_name.strip()
            self._save_plugin_config()
        yield event.plain_result(
            f"✅ 已绑定并启用当前群聊的独立订阅配置！\n"
            f"• 群聊名称: {rule.get('group_name')}\n"
            f"• 会话 ID: {rule.get('target_umo')}\n"
            f"可发送 `/tw add <账号>` 添加本群订阅，或发送 `/tw list` 查看本群标签过滤规则。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @tw.command("unsub")
    async def tw_unsub(self, event: AstrMessageEvent):
        """移除当前群聊的独立订阅配置"""
        if not self._has_admin_permission(event):
            yield event.plain_result("⚠️ 权限不足：该指令仅限群聊管理员或机器人管理员使用。")
            return
        rule = self._find_or_create_group_rule(event, create_if_missing=False)
        if not rule:
            yield event.plain_result("当前群聊尚未绑定任何订阅配置。")
            return
        rules = self._get_group_rules()
        if rule in rules:
            rules.remove(rule)
            self.config["group_subscriptions"] = rules
            self._save_plugin_config()
        yield event.plain_result(f"🗑️ 已移除当前群聊 ({rule.get('group_name')}) 的推特订阅配置。")

    @tw.command("add")
    async def tw_add(self, event: AstrMessageEvent, account: str):
        """为当前群聊添加订阅的推特账号"""
        acct = account.strip().lstrip("@")
        if not acct:
            yield event.plain_result("请提供推特账号名（如 `/tw add rasra25`）。")
            return
        rule = self._find_or_create_group_rule(event, create_if_missing=True)
        accounts = self._get_rule_accounts(rule)
        if acct in accounts:
            yield event.plain_result(f"账号 @{acct} 已在当前群聊 ({rule.get('group_name')}) 的订阅列表中。")
            return
        accounts.append(acct)
        rule["twitter_accounts"] = accounts
        self._save_plugin_config()

        # 核验失败时保留订阅，在列表中显示状态
        await self._fetch_account_tweets(acct)
        if acct.lower() in self._not_found_accounts:
            yield event.plain_result(
                f"⚠️ 已添加订阅 @{acct}，但第三方接口提示账号疑似不存在或暂不可用。已保留订阅并在 /tw list 中标注，将继续检查。"
            )
            return

        yield event.plain_result(
            f"✅ 已为当前群聊【{rule.get('group_name')}】添加推特订阅: @{acct}\n"
            f"本群当前订阅数: {len(self._get_rule_accounts(rule))} 个"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @tw.command("del")
    async def tw_del(self, event: AstrMessageEvent, account: str):
        """从当前群聊移除订阅的推特账号"""
        if not self._has_admin_permission(event):
            yield event.plain_result("⚠️ 权限不足：该指令仅限群聊管理员或机器人管理员使用。")
            return
        acct = account.strip().lstrip("@")
        rule = self._find_or_create_group_rule(event, create_if_missing=False)
        if not rule:
            yield event.plain_result("当前群聊尚未创建订阅配置。")
            return
        accounts = self._get_rule_accounts(rule)
        if acct not in accounts:
            yield event.plain_result(f"当前群聊订阅列表中未找到账号: @{acct}")
            return
        accounts.remove(acct)
        rule["twitter_accounts"] = accounts
        self._save_plugin_config()
        yield event.plain_result(f"🗑️ 已从当前群聊【{rule.get('group_name')}】移除推特订阅: @{acct}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @tw.command("tag_add")
    async def tw_tag_add(self, event: AstrMessageEvent, tag: str):
        """为当前群聊订阅推特话题标签。"""
        if not self._has_admin_permission(event):
            yield event.plain_result("权限不足：仅管理员可修改订阅标签。")
            return
        normalized = self._get_rule_hashtags({"twitter_hashtags": [tag]})
        if not normalized:
            yield event.plain_result("请填写单个标签，如 /tw tag_add 原神；标签不能包含空格或搜索运算符。")
            return
        rule = self._find_or_create_group_rule(event, create_if_missing=True)
        rule["twitter_hashtags"] = self._get_rule_hashtags({"twitter_hashtags": self._get_rule_hashtags(rule) + normalized})
        self._save_plugin_config()
        yield event.plain_result(f"已订阅标签 #{normalized[0]}，将通过配置的搜索源或默认 Nitter 源抓取。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @tw.command("tag_del")
    async def tw_tag_del(self, event: AstrMessageEvent, tag: str):
        """移除当前群聊的标签订阅。"""
        if not self._has_admin_permission(event):
            yield event.plain_result("权限不足：仅管理员可修改订阅标签。")
            return
        rule = self._find_or_create_group_rule(event, create_if_missing=False)
        if not rule:
            yield event.plain_result("当前群聊尚未创建订阅配置。")
            return
        clean_tag = tag.strip().lstrip("#＃")
        normalized = clean_tag.casefold()
        existing_tags = self._get_rule_hashtags(rule)
        remaining = [value for value in existing_tags if value.casefold() != normalized]
        if len(remaining) == len(existing_tags):
            yield event.plain_result(f"当前群聊订阅列表中未找到标签: #{clean_tag}")
            return
        rule["twitter_hashtags"] = remaining
        overrides_map = rule.get("account_type_overrides")
        if isinstance(overrides_map, dict):
            overrides_map.pop(f"#{normalized}", None)
        self._save_plugin_config()
        yield event.plain_result(f"已移除标签订阅 #{clean_tag}。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @tw.command("must_add")
    async def tw_must_add(self, event: AstrMessageEvent, tag: str):
        """为当前群聊添加【必须包含】图片标签（全部命中才通过）"""
        if not self._has_admin_permission(event):
            yield event.plain_result("⚠️ 权限不足：该指令仅限群聊管理员或机器人管理员使用。")
            return
        t = tag.strip().lstrip("#＃")
        if not t:
            yield event.plain_result("请指定要添加的必须包含标签，例如 `/tw must_add 萝莉`。")
            return
        rule = self._find_or_create_group_rule(event, create_if_missing=True)
        tags = self._clean_str_list(rule.get("must_include_image_tags", []))
        if t not in tags:
            tags.append(t)
            rule["must_include_image_tags"] = tags
            self._save_plugin_config()
        yield event.plain_result(
            f"✅ 本群【{rule.get('group_name')}】已添加必须包含标签: #{t}\n"
            f"当前必须包含标签（全部命中才通过）: {', '.join(tags)}"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @tw.command("must_del")
    async def tw_must_del(self, event: AstrMessageEvent, tag: str):
        """从当前群聊移除【必须包含】图片标签"""
        if not self._has_admin_permission(event):
            yield event.plain_result("⚠️ 权限不足：该指令仅限群聊管理员或机器人管理员使用。")
            return
        t = tag.strip().lstrip("#＃")
        rule = self._find_or_create_group_rule(event, create_if_missing=True)
        tags = self._clean_str_list(rule.get("must_include_image_tags", []))
        if t in tags:
            tags.remove(t)
            rule["must_include_image_tags"] = tags
            self._save_plugin_config()
        yield event.plain_result(
            f"🗑️ 本群【{rule.get('group_name')}】已移除必须包含标签: #{t}\n"
            f"当前必须包含标签: {', '.join(tags) if tags else '不限'}"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @tw.command("any_add")
    async def tw_any_add(self, event: AstrMessageEvent, tag: str):
        """为当前群聊添加【其他任意】图片标签（命中任意一条即通过）"""
        if not self._has_admin_permission(event):
            yield event.plain_result("⚠️ 权限不足：该指令仅限群聊管理员或机器人管理员使用。")
            return
        t = tag.strip().lstrip("#＃")
        if not t:
            yield event.plain_result("请指定要添加的任意标签，例如 `/tw any_add 插画`。")
            return
        rule = self._find_or_create_group_rule(event, create_if_missing=True)
        tags = self._clean_str_list(rule.get("any_include_image_tags", []))
        if t not in tags:
            tags.append(t)
            rule["any_include_image_tags"] = tags
            self._save_plugin_config()
        yield event.plain_result(
            f"✅ 本群【{rule.get('group_name')}】已添加其他任意标签: #{t}\n"
            f"当前其他任意标签（匹配1条即通过）: {', '.join(tags)}"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @tw.command("any_del")
    async def tw_any_del(self, event: AstrMessageEvent, tag: str):
        """从当前群聊移除【其他任意】图片标签"""
        if not self._has_admin_permission(event):
            yield event.plain_result("⚠️ 权限不足：该指令仅限群聊管理员或机器人管理员使用。")
            return
        t = tag.strip().lstrip("#＃")
        rule = self._find_or_create_group_rule(event, create_if_missing=True)
        tags = self._clean_str_list(rule.get("any_include_image_tags", []))
        if t in tags:
            tags.remove(t)
            rule["any_include_image_tags"] = tags
            self._save_plugin_config()
        yield event.plain_result(
            f"🗑️ 本群【{rule.get('group_name')}】已移除其他任意标签: #{t}\n"
            f"当前其他任意标签: {', '.join(tags) if tags else '不限'}"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @tw.command("exc_add")
    async def tw_exc_add(self, event: AstrMessageEvent, tag: str):
        """为当前群聊添加【禁止包含】排除标签"""
        if not self._has_admin_permission(event):
            yield event.plain_result("⚠️ 权限不足：该指令仅限群聊管理员或机器人管理员使用。")
            return
        t = tag.strip().lstrip("#＃")
        if not t:
            yield event.plain_result("请指定要添加的排除标签，例如 `/tw exc_add NSFW`。")
            return
        rule = self._find_or_create_group_rule(event, create_if_missing=True)
        tags = self._clean_str_list(rule.get("exclude_image_tags", []))
        if t not in tags:
            tags.append(t)
            rule["exclude_image_tags"] = tags
            self._save_plugin_config()
        yield event.plain_result(
            f"✅ 本群【{rule.get('group_name')}】已添加排除标签: #{t}\n"
            f"当前排除标签: {', '.join(tags)}"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @tw.command("exc_del")
    async def tw_exc_del(self, event: AstrMessageEvent, tag: str):
        """从当前群聊移除【禁止包含】排除标签"""
        if not self._has_admin_permission(event):
            yield event.plain_result("⚠️ 权限不足：该指令仅限群聊管理员或机器人管理员使用。")
            return
        t = tag.strip().lstrip("#＃")
        rule = self._find_or_create_group_rule(event, create_if_missing=True)
        tags = self._clean_str_list(rule.get("exclude_image_tags", []))
        if t in tags:
            tags.remove(t)
            rule["exclude_image_tags"] = tags
            self._save_plugin_config()
        yield event.plain_result(
            f"🗑️ 本群【{rule.get('group_name')}】已移除排除标签: #{t}\n"
            f"当前排除标签: {', '.join(tags) if tags else '无'}"
        )

    def _format_account_with_overrides(self, account: str, rule: dict[str, Any]) -> str:
        clean_a = self._extract_clean_handle(account)
        pol = self._get_account_type_policy(clean_a, rule)
        srcs = pol.get("sources", {})
        modes = pol.get("modes", {})
        label_map = {"retweet": "转推", "quote_retweet": "引用转推", "reply": "回复", "text": "纯文字", "image": "图片"}
        mode_short = {"direct": "直推", "push": "开", "skip": "关"}
        custom_parts: list[str] = []
        for k, cn in label_map.items():
            if srcs.get(k) == "单独设置":
                custom_parts.append(f"{cn}:{mode_short.get(modes.get(k, ''), '开')}")
        if custom_parts:
            return f"🟠{clean_a}[{','.join(custom_parts)}]"
        return clean_a

    @tw.command("list")
    async def tw_list(self, event: AstrMessageEvent):
        """查看当前群聊的独立订阅、各账号独立类型开关与标签过滤配置"""
        rule = self._find_or_create_group_rule(event, create_if_missing=True)
        accounts = self._get_rule_accounts(rule)
        statuses = self.state.get("unavailable_accounts", {})
        formatted_accounts = [
            self._format_account_with_overrides(a, rule)
            + (" ⚠️ [疑似不存在或暂不可用]" if a.strip().lstrip("@").lower() in statuses else "")
            for a in accounts
        ]
        hashtags = self._get_rule_hashtags(rule)
        formatted_hashtags = [self._format_account_with_overrides(f"#{tag}", rule) for tag in hashtags]
        must_tags = self._clean_str_list(rule.get("must_include_image_tags", []))
        any_tags = self._clean_str_list(rule.get("any_include_image_tags", []))
        exc_tags = self._clean_str_list(rule.get("exclude_image_tags", []))
        test_count = max(1, int(self._get_setting("test_push_tweet_count", 3) or 3))
        all_rules = self._get_group_rules()
        g_defs = self._get_global_type_defaults(rule)

        msg = (
            f"📡 【当前群聊独立配置：{rule.get('group_name')}】\n"
            f"• 会话 ID: {rule.get('target_umo')}\n"
            f"• 本群订阅账号 ({len(accounts)}): {', '.join(formatted_accounts) if formatted_accounts else '暂无 (发送 /tw add <账号> 添加)'}\n"
            f"• 本群订阅标签 ({len(hashtags)}): {', '.join(formatted_hashtags) if formatted_hashtags else '暂无 (发送 /tw tag_add <标签> 添加)'}\n"
            f"• 全局默认推文类型开关: "
            f"转推={'推送' if g_defs['retweet'] else '跳过'} | "
            f"引用转推={'推送' if g_defs['quote_retweet'] else '跳过'} | "
            f"回复={'推送' if g_defs['reply'] else '跳过'} | "
            f"纯文字={'推送' if g_defs['text'] else '跳过'} | "
            f"图片={'推送' if g_defs['image'] else '跳过'}\n"
            f"  (发送 `/tw set <账号> <转推|引用转推|回复|纯文字|图片> <开启|关闭|默认>` 可为单个账号独立设置)\n"
            f"• 本群视觉标签过滤: {'开启' if rule.get('enable_vision_tag_filter', True) else '关闭'}\n"
            f"  - 必须包含标签 (全部命中): {', '.join(must_tags) if must_tags else '不限'}\n"
            f"  - 其他任意标签 (命中1条即可): {', '.join(any_tags) if any_tags else '不限'}\n"
            f"  - 禁止包含标签 (排除): {', '.join(exc_tags) if exc_tags else '无'}\n"
            f"• 本群文本价值判断: {'开启' if rule.get('enable_text_ai_filter', True) else '关闭'}\n"
            f"• 本群每日24h简报: {'开启' if rule.get('enable_daily_digest', True) else '关闭'} "
            f"(时间点: {self._get_setting('daily_digest_time', '08:30')})\n"
            f"• 随机测试: 本群 {test_count} 个订阅，各 1 条 | 全局已配置群聊总数: {len(all_rules)} 个"
        )
        yield event.plain_result(msg)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @tw.command("set")
    async def tw_set(
        self,
        event: AstrMessageEvent,
        account: str = "",
        tweet_type: str = "",
        state_str: str = "",
    ):
        """
        为单个订阅账号独立设置是否推送【转推 / 引用转推 / 回复 / 纯文字 / 图片】四类推文（未单独配置则跟随全局默认）：
        用法示例：
        - /tw set ProjMoonStudio             (查看该账号当前的四类推文推送设置)
        - /tw set ProjMoonStudio 转推 开启    (单独允许推送该账号的转推)
        - /tw set ProjMoonStudio 纯文字 关闭  (单独关闭该账号的纯文字推文，仅看带图推文)
        - /tw set ProjMoonStudio 回复 开启    (单独允许推送该账号的回复推文)
        - /tw set ProjMoonStudio 图片 开启    (单独开启该账号的图片推文推送)
        - /tw set ProjMoonStudio 全部 默认    (清除该账号的单独设置，恢复跟随全局默认设置)
        """
        if not self._has_admin_permission(event):
            yield event.plain_result("⚠️ 权限不足：该指令仅限群聊管理员或机器人管理员使用。")
            return

        acct = account.strip().lstrip("@")
        if acct.startswith(("#", "＃")):
            acct = "#" + acct.lstrip("#＃").strip()
            if acct == "#":
                acct = ""
        if not acct:
            yield event.plain_result(
                "请提供要查看或设置的推特账号名，例如：\n"
                "• 查看账号设置：`/tw set ProjMoonStudio`\n"
                "• 单独开启转推：`/tw set ProjMoonStudio 转推 开启`\n"
                "• 单独关闭纯文字：`/tw set ProjMoonStudio 纯文字 关闭`\n"
                "• 恢复全局默认：`/tw set ProjMoonStudio 全部 默认`"
            )
            return

        rule = self._find_or_create_group_rule(event, create_if_missing=True)
        umo = self._resolve_target_umo(rule.get("target_umo", "")) or event.unified_msg_origin

        type_alias_map = {
            "转贴": "retweet",
            "转推": "retweet",
            "转发": "retweet",
            "rt": "retweet",
            "retweet": "retweet",
            "引用转推": "quote_retweet",
            "quote": "quote_retweet",
            "回复": "reply",
            "评论": "reply",
            "reply": "reply",
            "纯文字": "text",
            "文字": "text",
            "文本": "text",
            "text": "text",
            "图片": "image",
            "带图": "image",
            "插画": "image",
            "image": "image",
            "img": "image",
            "全部": "all",
            "所有": "all",
            "all": "all",
            "reset": "all",
        }
        cn_label = {"retweet": "转推", "quote_retweet": "引用转推", "reply": "回复", "text": "纯文字", "image": "图片"}
        cfg_field_map = {
            "retweet": "push_retweet",
            "quote_retweet": "push_quote_retweet",
            "reply": "push_reply",
            "text": "push_text",
            "image": "push_image",
        }

        mode_desc = {
            "direct": "⚡ 直接推送 (免AI审核)",
            "push": "✅ 推送 (经AI筛选)",
            "skip": "🚫 不推送",
        }
        if not tweet_type.strip():
            pol = self._get_account_type_policy(acct, rule)
            srcs = pol.get("sources", {})
            modes = pol.get("modes", {})
            target_label = f"标签 {acct}" if acct.startswith("#") else f"账号 @{acct}"
            yield event.plain_result(
                f"⚙️ {target_label} 在本群【{rule.get('group_name')}】的推文类型推送策略：\n"
                f"• 转推 (retweet): {mode_desc.get(modes.get('retweet', 'skip'))} （{srcs['retweet']}）\n"
                f"• 引用转推: {mode_desc.get(modes.get('quote_retweet', 'skip'))} （{srcs['quote_retweet']}）\n"
                f"• 回复 (reply): {mode_desc.get(modes.get('reply', 'skip'))} （{srcs['reply']}）\n"
                f"• 纯文字 (text): {mode_desc.get(modes.get('text', 'push'))} （{srcs['text']}）\n"
                f"• 图片 (image): {mode_desc.get(modes.get('image', 'push'))} （{srcs['image']}）\n\n"
                f"💡 修改示例：`/tw set {acct} <转推|引用转推|回复|纯文字|图片|全部> <直接推送|推送|不推送|默认>`"
            )
            return

        t_key = type_alias_map.get(tweet_type.strip().lower())
        if not t_key:
            yield event.plain_result(
                f"⚠️ 未知的推文类型：{tweet_type}\n"
                f"支持的类型：`转推`、`引用转推`、`回复`、`纯文字`、`图片`、`全部`"
            )
            return

        if t_key == "all" and not state_str.strip():
            state_str = "默认"

        parsed_mode = self._parse_switch_mode(state_str)
        is_reset_default = state_str.strip().lower() in (
            "默认", "默认(跟随全局)", "跟随全局", "default", "inherit", "auto", "reset"
        )
        if parsed_mode is None and not is_reset_default:
            yield event.plain_result(
                f"⚠️ 请指定有效的开关状态（`直接推送` / `推送` / `不推送` / `默认`），例如：\n"
                f"`/tw set {acct} {tweet_type} 直接推送` 或 `/tw set {acct} {tweet_type} 不推送` 或 `/tw set {acct} {tweet_type} 默认`"
            )
            return

        target_keys = ["retweet", "quote_retweet", "reply", "text", "image"] if t_key == "all" else [t_key]

        # 1. 更新本群 rule["account_type_overrides"]（支持本群对多个不同订阅账号分别保存独立开关）
        overrides_map = rule.setdefault("account_type_overrides", {})
        acct_ov = overrides_map.setdefault(acct.lower(), {})
        for tk in target_keys:
            if is_reset_default:
                acct_ov.pop(tk, None)
            else:
                acct_ov[tk] = str(parsed_mode)
        if not acct_ov:
            overrides_map.pop(acct.lower(), None)

        # 2. 同步更新本群子类面板 rule["account_switches"][acct]，与 WebUI 群聊卡片内的单账号独立面板保持一致
        mode_to_ui = {"direct": "直接推送", "push": "推送", "skip": "不推送"}
        sw = self._account_switch_panels(rule.get("account_switches"))
        sw = {key: value for key, value in sw.items() if not key.startswith("ov_")}
        if not isinstance(sw, dict):
            sw = {}
        curr_ov = overrides_map.get(acct.lower(), {})
        sw[acct] = {
            k_cfg: mode_to_ui.get(curr_ov.get(k_short, ""), "默认")
            for k_short, k_cfg in cfg_field_map.items()
        }
        rule["account_switches"] = sw
        self._save_plugin_config()

        pol = self._get_account_type_policy(acct, rule)
        srcs = pol.get("sources", {})
        modes = pol.get("modes", {})
        target_label = f"标签 {acct}" if acct.startswith("#") else f"账号 @{acct}"
        yield event.plain_result(
            f"✅ 已更新{target_label} 在本群【{rule.get('group_name')}】的推文类型开关！\n"
            f"• 转推 (retweet): {mode_desc.get(modes.get('retweet', 'skip'))} （{srcs['retweet']}）\n"
            f"• 引用转推: {mode_desc.get(modes.get('quote_retweet', 'skip'))} （{srcs['quote_retweet']}）\n"
            f"• 回复 (reply): {mode_desc.get(modes.get('reply', 'skip'))} （{srcs['reply']}）\n"
            f"• 纯文字 (text): {mode_desc.get(modes.get('text', 'push'))} （{srcs['text']}）\n"
            f"• 图片 (image): {mode_desc.get(modes.get('image', 'push'))} （{srcs['image']}）"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @tw.command("check")
    async def tw_check(self, event: AstrMessageEvent):
        """立即手动检查当前群聊订阅账号的新推文并推送"""
        if not self._has_admin_permission(event):
            yield event.plain_result("⚠️ 权限不足：该指令仅限群聊管理员或机器人管理员使用。")
            return
        rule = self._find_or_create_group_rule(event, create_if_missing=False)
        if rule is None:
            yield event.plain_result("当前群聊未绑定订阅配置，请先使用 `/tw sub` 绑定本群。")
            return
        accounts = self._get_rule_accounts(rule)
        hashtags = self._get_rule_hashtags(rule)
        if not accounts and not hashtags:
            yield event.plain_result("当前群聊尚无订阅，请使用 /tw add <账号> 或 /tw tag_add <标签> 添加。")
            return
        yield event.plain_result(
            f"🔄 正在按本群【{rule.get('group_name')}】独立规则检查 {len(accounts)} 个账号、{len(hashtags)} 个标签的新推文，请稍候..."
        )
        stats = await self.check_all_accounts(manual=True, target_rule=rule)
        unavailable_list = stats.get("unavailable_accounts") or []
        unavailable_tip = (
            f"\n⚠️ 疑似不存在或暂不可用（已保留订阅）: {', '.join('@' + a for a in unavailable_list)}"
            if unavailable_list
            else ""
        )
        yield event.plain_result(
            f"✅ 本群检查完成！共拉取 {stats['fetched']} 条推文，发现 {stats['new']} 条新推文，通过本群规则筛选并推送 {stats['pushed']} 条。{unavailable_tip}"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @tw.command("test")
    async def tw_test(self, event: AstrMessageEvent, account: str = "", count: str = ""):
        """/tw test N 随机测试本群 N 个订阅；/tw test <账号> N 测试该账号 N 条推文。"""
        if not self._has_admin_permission(event):
            yield event.plain_result("⚠️ 权限不足：该指令仅限群聊管理员或机器人管理员使用。")
            return
        target_acct = account.strip()
        count_arg = count.strip()
        if not count_arg and re.fullmatch(r"[+-]?[0-9]+", target_acct):
            count_arg, target_acct = target_acct, ""
        try:
            limit = int(count_arg) if count_arg else int(self._get_setting("test_push_tweet_count", 3) or 3)
            if limit < 1:
                raise ValueError
        except (ValueError, TypeError):
            yield event.plain_result("⚠️ 条数必须为正整数。用法：`/tw test 3` 或 `/tw test <账号> 2`。")
            return
        target_acct = target_acct.strip()
        if target_acct.startswith(("#", "＃")):
            clean_tag = target_acct.lstrip("#＃").strip()
            if not clean_tag:
                yield event.plain_result("⚠️ 请提供有效的标签名称，例如 `/tw test #原神 2`。")
                return
            target_acct = "#" + clean_tag
        else:
            target_acct = target_acct.lstrip("@")
        rule = self._find_or_create_group_rule(event, create_if_missing=False)
        if rule is None:
            yield event.plain_result("当前群聊未绑定订阅配置，请先使用 `/tw sub` 绑定本群。")
            return
        if not target_acct and not (self._get_rule_accounts(rule) or self._get_rule_hashtags(rule)):
            yield event.plain_result("当前群聊没有订阅账号或标签。请先添加订阅，或使用 `/tw test <账号> 2` 测试指定账号。")
            return
        if self._lock.locked():
            yield event.plain_result("⏳ 已有检查或测试任务正在运行，本次测试已排队等待，尚未开始抓取...")
        stats = await self.test_push_for_group(group_rule=rule, limit=limit, target_account=target_acct)
        if stats["fetched"] == 0:
            empty_hashtags = stats.get("empty_hashtags", [])
            unavailable_hashtags = stats.get("unavailable_hashtags", [])
            if empty_hashtags and len(empty_hashtags) == stats.get("subscriptions"):
                yield event.plain_result(f"🔎 未找到包含完整标签 {'、'.join(empty_hashtags)} 的推文。")
                return
            if target_acct in unavailable_hashtags:
                yield event.plain_result(f"❌ 标签 {target_acct} 的搜索源均不可用，请检查标签搜索源或网络配置。")
                return
            unavailable = stats.get("unavailable_accounts", [])
            reason = (
                f"订阅不可用：{'、'.join(unavailable)}"
                if unavailable
                else "未获取到推文，请检查订阅源或网络配置"
            )
            yield event.plain_result(f"❌测试失败：{reason}")
            return
        if stats.get("failed", 0):
            yield event.plain_result(f"❌测试失败：{stats['failed']} 条推文处理失败")
            return
        if stats.get("pushed", 0) == 0:
            if stats.get("sampled", 0) == 0:
                reason = "没有符合本群推送类型规则的推文"
            else:
                reason = "推文均未通过本群筛选规则"
            yield event.plain_result(f"❌测试失败：{reason}")
            return
        yield event.plain_result("✅测试成功")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @tw.command("digest")
    async def tw_digest(self, event: AstrMessageEvent, date_arg: str = ""):
        """立即生成今日24小时要闻长图（并归档到本地），或传入日期（如 2026-10-14 / 昨天）调取指定日期的要闻"""
        if not self._has_admin_permission(event):
            yield event.plain_result("⚠️ 权限不足：该指令仅限群聊管理员或机器人管理员使用。")
            return
        rule = self._find_or_create_group_rule(event, create_if_missing=True)
        if date_arg.strip():
            async for res in self._handle_query_digest_by_date(event, rule, date_arg.strip()):
                yield res
            return

        yield event.plain_result(
            f"正在整理本群【{rule.get('group_name')}】过去 24 小时的推文并生成《今日要闻》长图，请稍候..."
        )
        ok, info = await self.run_daily_digest(target_rule=rule)
        if not ok:
            yield event.plain_result(f"⚠️ 无法生成每日新闻简报：{info}")

    @tw.command("news")
    async def tw_news(self, event: AstrMessageEvent, date_arg: str = ""):
        """调取本群指定日期的本地归档《今日要闻》长图（如 /tw news 2026-10-14 或 /tw news 昨天），不填日期则列出已归档日期"""
        rule = self._find_or_create_group_rule(event, create_if_missing=True)
        async for res in self._handle_query_digest_by_date(event, rule, date_arg.strip()):
            yield res

    @tw.command("history")
    async def tw_history(self, event: AstrMessageEvent, date_arg: str = ""):
        """调取本群指定日期的本地归档《今日要闻》长图（同 /tw news）"""
        rule = self._find_or_create_group_rule(event, create_if_missing=True)
        async for res in self._handle_query_digest_by_date(event, rule, date_arg.strip()):
            yield res

    async def _handle_query_digest_by_date(
        self, event: AstrMessageEvent, rule: dict[str, Any], date_arg: str
    ):
        umo = self._resolve_target_umo(rule.get("target_umo", "")) or event.unified_msg_origin
        group_bucket = self.digest_archive.get(umo, {})
        if not group_bucket:
            umo_tail = umo.split(":")[-1]
            for k_umo, b in self.digest_archive.items():
                if k_umo.endswith(umo_tail) and b:
                    group_bucket = b
                    break

        if not date_arg:
            if not group_bucket:
                yield event.plain_result(
                    f"📂 本群【{rule.get('group_name')}】本地暂无已归档的历史《今日要闻》。\n"
                    f"每日定时生成或发送 `/tw digest` 生成后会自动保存在本地。"
                )
                return
            sorted_dates = sorted(group_bucket.keys(), reverse=True)
            lines = [f"📅 本群【{rule.get('group_name')}】已保存在本地的《今日要闻》归档（共 {len(sorted_dates)} 期）："]
            for d_key in sorted_dates[:20]:
                rec = group_bucket[d_key]
                lines.append(f"• {d_key}（精选 {rec.get('item_count', 0)} 条，生成于 {rec.get('created_at', '')}）")
            lines.append("\n💡 发送 `/tw news <日期>`（如 `/tw news 2026-10-14`、`/tw news 10-14` 或 `/tw news 昨天`）即可调取对应日期的要闻长图。")
            yield event.plain_result("\n".join(lines))
            return

        target_date = self._parse_query_date(date_arg)
        if not target_date:
            yield event.plain_result(
                f"⚠️ 日期格式无法识别：{date_arg}\n"
                f"支持格式示例：`2026-10-14`、`10-14`、`20261014`、`今天`、`昨天`、`前天`。"
            )
            return

        ok, img_path = await self._get_or_rerender_archived_digest(umo, target_date)
        if not ok or not img_path:
            avail = sorted(group_bucket.keys(), reverse=True)[:10]
            avail_tip = f"\n本群当前可调取的归档日期：{', '.join(avail)}" if avail else "\n本群本地暂无任何归档记录。"
            yield event.plain_result(
                f"⚠️ 未找到本群在 【{target_date}】 的本地《今日要闻》归档记录。{avail_tip}"
            )
            return

        yield event.chain_result([self._make_image_comp(img_path)])

    @filter.permission_type(filter.PermissionType.ADMIN)
    @tw.command("clear")
    async def tw_clear(self, event: AstrMessageEvent, scope: str = "cache"):
        """
        清除本地缓存指令：
        - /tw clear : 清理本地推文缓存 (history_tweets.json) 与图片缓存 (img_cache/)，保留日报归档与已读记录
        - /tw clear archive : 清理本地保存的历史《今日要闻》日报归档
        - /tw clear all : 清理全部本地缓存（含推文缓存、图片缓存、历史日报归档与已读记录）
        """
        if not self._has_admin_permission(event):
            yield event.plain_result("⚠️ 权限不足：该指令仅限群聊管理员或机器人管理员使用。")
            return
        res = await self._clear_local_cache(scope=scope)
        sc = res["scope"]
        if sc in ("archive", "digest"):
            yield event.plain_result(
                f"🗑️ 已清除本地《今日要闻》历史归档！\n"
                f"• 移除归档期数: {res['cleared_archives']} 期\n"
                f"• 清理文件数: {res['removed_files']} 个（释放空间 {res['freed_mb']} MB）"
            )
        elif sc == "all":
            yield event.plain_result(
                f"🗑️ 已彻底清空插件全部本地缓存！\n"
                f"• 清除缓存推文: {res['cleared_tweets']} 条\n"
                f"• 清除日报归档: {res['cleared_archives']} 期\n"
                f"• 清理图片与归档文件: {res['removed_files']} 个（释放空间 {res['freed_mb']} MB）\n"
                f"• 已读状态记录 (seen_ids) 已重置"
            )
        else:
            yield event.plain_result(
                f"🗑️ 已清除本地推文与图片缓存！\n"
                f"• 清除本地缓存推文: {res['cleared_tweets']} 条\n"
                f"• 清理本地缓存图片: {res['removed_files']} 个（释放空间 {res['freed_mb']} MB）\n"
                f"💡 历史《今日要闻》日报归档与订阅配置已保留（如需连同历史日报归档一并清空，可发送 `/tw clear all` 或 `/tw clear archive`）。"
            )
