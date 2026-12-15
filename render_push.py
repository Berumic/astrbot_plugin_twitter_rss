"""RenderPushMixin."""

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


class RenderPushMixin:
    @staticmethod
    def _trim_rendered_image_sync(img_path: str, dark_mode: bool = False):
        """
        使用 Pillow 自动裁切截图四周可能存在的黑边 (#000000 / #0f172a) 或视口底部填充色 (#fefefe / #010101)，
        确保最终发出的推文卡片图片 100% 贴合卡片边缘、无任何多余外边。
        暗色主题下仅裁切哨兵底色，避免误裁暗色卡片主体。
        """
        try:
            from PIL import Image
        except ImportError:
            return

        p = pathlib.Path(img_path)
        if not p.exists() or not p.is_file():
            return

        try:
            with Image.open(p) as im:
                rgb = im.convert("RGB")
                w, h = rgb.size
                px = rgb.load()

                def is_border_pixel(r: int, g: int, b: int) -> bool:
                    # 识别 html 视口哨兵底色 (#fefefe 浅色 / #010101 暗色)
                    if r == 254 and g == 254 and b == 254:
                        return True
                    if dark_mode:
                        return r == 1 and g == 1 and b == 1
                    # 浅色主题下同时裁切深色黑边 (r,g,b < 45)
                    if r < 45 and g < 45 and b < 60:
                        return True
                    return False

                top = 0
                while top < h - 10 and all(is_border_pixel(*px[x, top]) for x in range(0, w, max(1, w // 20))):
                    top += 1

                bottom = h - 1
                while bottom > top + 10 and all(is_border_pixel(*px[x, bottom]) for x in range(0, w, max(1, w // 20))):
                    bottom -= 1

                left = 0
                while left < w - 10 and all(is_border_pixel(*px[left, y]) for y in range(top, bottom + 1, max(1, (bottom - top) // 20))):
                    left += 1

                right = w - 1
                while right > left + 10 and all(is_border_pixel(*px[right, y]) for y in range(top, bottom + 1, max(1, (bottom - top) // 20))):
                    right -= 1

                if top > 0 or left > 0 or bottom < h - 1 or right < w - 1:
                    cropped = rgb.crop((left, top, right + 1, bottom + 1))
                    cropped.save(p, format="PNG")
        except Exception as e:
            logger.debug(f"[TwitterRSS] 自动裁切图片边缘跳过: {e}")

    @staticmethod
    def _validate_rendered_image_sync(image_path: str) -> None:
        from PIL import Image
        try:
            with Image.open(image_path) as image:
                image.verify()
        except (OSError, ValueError, SyntaxError) as exc:
            raise ValueError("渲染服务未返回有效图片（可能返回了 Internal Server Error）") from exc

    @staticmethod
    def _render_font_css(_cache: dict[str, Any] = {}) -> str:
        """Embed licensed fallback fonts so remote renderers preserve Unicode styling (with mtime cache)."""
        font_dir = pathlib.Path(__file__).resolve().parent / "fonts"
        font_specs = (
            ("NotoSans-Regular.woff2", "Twitter Unicode", "U+00A0-036F"),
            ("NotoSansMath-Regular.woff2", "Twitter Math", "U+2000-2BFF,U+1D400-1D7FF"),
        )
        mtimes = tuple((font_dir / fname).stat().st_mtime for fname, _, _ in font_specs)
        if _cache.get("mtimes") == mtimes and isinstance(_cache.get("css"), str):
            return _cache["css"]
        faces = []
        for filename, family, codepoints in font_specs:
            encoded = base64.b64encode((font_dir / filename).read_bytes()).decode("ascii")
            faces.append(
                f'@font-face {{ font-family: "{family}"; '
                f'src: url("data:font/woff2;base64,{encoded}") format("woff2"); '
                f'font-weight: normal; font-style: normal; font-display: block; unicode-range: {codepoints}; }}'
            )
        faces.append('body { font-family: "Twitter Unicode", "Twitter Math", -apple-system, '
                     'BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", '
                     '"Microsoft YaHei", "Noto Sans CJK SC", sans-serif; }')
        css = "\n".join(faces)
        _cache["mtimes"] = mtimes
        _cache["css"] = css
        return css

    async def _render_html_to_image(
        self, template_str: str, render_data: dict[str, Any]
    ) -> str:
        options = {"full_page": True, "type": "png", "scale": "device"}
        font_css = await asyncio.to_thread(self._render_font_css)
        template_str = template_str.replace("</head>", f"<style>{font_css}</style></head>", 1)
        is_dark = bool(render_data.get("card_theme") == "dark")
        for attempt in range(2):
            try:
                try:
                    res = await self.html_render(
                        template_str, render_data, return_url=False, options=options
                    )
                except TypeError:
                    res = await self.html_render(template_str, render_data, options=options)
                if not res:
                    raise ValueError("渲染服务未返回图片路径")
                if str(res).startswith(("http://", "https://")):
                    local_p, _ = await self._download_image_cached(str(res))
                    if not local_p:
                        raise ValueError("渲染结果下载失败，无法验证图片")
                    res = local_p
                await asyncio.to_thread(self._validate_rendered_image_sync, str(res))
                if is_dark:
                    await asyncio.to_thread(self._trim_rendered_image_sync, str(res), True)
                else:
                    await asyncio.to_thread(self._trim_rendered_image_sync, str(res))
                return str(res)
            except Exception as exc:
                if attempt:
                    raise RuntimeError(f"推文/日报图片渲染失败，已停止归档和上传: {exc}") from exc
                logger.warning(f"[TwitterRSS] 图片渲染或校验失败，2 秒后重试: {exc}")
                await asyncio.sleep(2)

    @staticmethod
    def _is_non_retryable_delivery_error(exc: BaseException) -> bool:
        """识别平台内容审核拒绝；这类错误重试不会改变结果。"""
        parts: list[str] = []
        current: BaseException | None = exc
        seen: set[int] = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            parts.append(str(current))
            current = current.__cause__ or current.__context__
        text = " ".join(parts).casefold()
        return any(marker in text for marker in (
            "消息内容违规", "内容违规", "内容不合规", "内容审核不通过",
            "message content violation", "content violation",
        ))

    @staticmethod
    def _is_unsupported_rich_media_error(exc: BaseException) -> bool:
        """Return true for terminal platform media-format rejections.

        QQ Official rejects some video/image codecs as rich media. Retrying the
        same file cannot change that result, so the tweet should fall back to
        its already-rendered card and be marked delivered.
        """
        parts: list[str] = []
        current: BaseException | None = exc
        seen: set[int] = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            parts.append(str(current))
            current = current.__cause__ or current.__context__
        text = " ".join(parts).casefold()
        return any(marker in text for marker in (
            "富媒体文件格式不支持",
            "媒体文件格式不支持",
            "富媒体格式不支持",
            "unsupported media format",
            "media format not supported",
            "rich media format not supported",
        ))

    @staticmethod
    def _make_image_comp(path_or_url: str) -> Comp.Image:
        if path_or_url.startswith(("http://", "https://")):
            return Comp.Image.fromURL(path_or_url)
        return Comp.Image.fromFileSystem(path_or_url)

    @staticmethod
    def _make_video_comp(path_or_url: str) -> Comp.Video:
        if path_or_url.startswith(("http://", "https://")):
            return Comp.Video.fromURL(path_or_url)
        return Comp.Video.fromFileSystem(path_or_url)

    async def _send_to_umo(self, umo: str, message_chain: MessageChain) -> bool:
        """Send proactively and fail loudly when the platform declines the session."""
        # QQ Official requires a remembered scene before background proactive sends.
        # Incoming messages populate this automatically; scheduled/background pushes do not.
        try:
            parts = str(umo).split(":", 2)
            if len(parts) == 3 and parts[1] == "GroupMessage":
                platform_manager = getattr(self.context, "platform_manager", None)
                for platform in getattr(platform_manager, "platform_insts", []) or []:
                    try:
                        if platform.meta().id != parts[0]:
                            continue
                        remember_scene = getattr(platform, "remember_session_scene", None)
                        if callable(remember_scene):
                            remember_scene(parts[2], "group")
                        if hasattr(platform, "_allow_group_proactive_send"):
                            platform._allow_group_proactive_send = True
                        break
                    except Exception as exc:
                        logger.debug(f"[TwitterRSS] 初始化主动群聊会话状态跳过: {exc}")
        except Exception as exc:
            logger.debug(f"[TwitterRSS] 解析主动推送会话状态跳过: {exc}")
        result = await self.context.send_message(umo, message_chain)
        if result is False:
            raise RuntimeError(f"平台未找到会话，消息未发送: {umo}")
        return True

    def _should_send_original_images(self, group_rule: dict[str, Any] | None) -> bool:
        """Resolve group override for sending original media after the rendered card."""
        value = group_rule.get("send_original_images") if isinstance(group_rule, dict) else None
        if isinstance(value, bool):
            return value
        normalized = str(value or "").strip().lower()
        if normalized in ("开启", "开", "是", "true", "on", "yes", "1", "推送"):
            return True
        if normalized in ("关闭", "关", "否", "false", "off", "no", "0", "不推送"):
            return False
        return bool(self._get_setting("send_original_images", True))

    @staticmethod
    def _extract_direct_tweet_url(event: AstrMessageEvent) -> str:
        """Extract a bare X/Twitter status URL passed to ``/tw``."""
        candidates = []
        for attr in ("message_str", "get_message_str"):
            raw = getattr(event, attr, "")
            if callable(raw):
                try:
                    raw = raw()
                except Exception:
                    raw = ""
            if raw:
                candidates.append(str(raw).strip())
        for text in candidates:
            match = re.match(r"^/?tw(?:\+\s*|\s+)(https?://\S+)\s*$", text, flags=re.I)
            if match:
                return match.group(1).rstrip("。！？,.，")
        return ""

    async def _build_tweet_from_status_url(self, url: str) -> dict[str, Any] | None:
        match = _STATUS_URL_RE.search(url)
        if not match:
            return None
        username, status_id = match.group(1), match.group(2)
        detail = await self._fetch_single_status_cached(username, status_id)
        if not detail:
            return None
        return {
            "id": status_id,
            "username": detail.get("username") or username,
            "author_name": detail.get("author_name") or username,
            "avatar_url": detail.get("avatar_url", ""),
            "title": str(detail.get("text") or "")[:60],
            "text": detail.get("text", ""),
            "link": f"https://x.com/{username}/status/{status_id}",
            "external_links": detail.get("external_links", []),
            "images": detail.get("images", []),
            "video_urls": detail.get("video_urls", []),
            "has_video": bool(detail.get("has_video")),
            "is_retweet": False,
            "is_quote": bool(detail.get("is_quote")),
            "quote_username": detail.get("quote_username", ""),
            "quote_status_id": detail.get("quote_status_id", ""),
            "quote_data": detail.get("quote_data"),
            "is_reply": False,
        }

    async def push_tweet_to_umo(self, enriched_tweet: dict[str, Any], target_umo: str, group_rule: dict[str, Any] | None = None):
        """将通过筛选的推文渲染为无黑边推文卡片，并按【渲染推文图片 + 原图单独发送】推送到指定群聊"""
        umo = self._resolve_target_umo(target_umo)
        if not umo:
            return False

        author_name = enriched_tweet.get("author_name") or enriched_tweet.get("username", "X")
        orig_body = enriched_tweet.get("orig_body", "")
        orig_tags = enriched_tweet.get("orig_tags", [])
        # 如果没有正文，则严格省略正文翻译；标签保留蓝色字体
        translated_body = enriched_tweet.get("translated_body", "") if orig_body else ""
        translated_tags = enriched_tweet.get("translated_tags", [])

        # A rich-media rejection can happen after the rendered card was already sent.
        # Keep a durable terminal marker so the next polling cycle never re-sends that card.
        terminal_map = self.state.setdefault("terminal_media_fallbacks", {})
        if not isinstance(terminal_map, dict):
            terminal_map = {}
            self.state["terminal_media_fallbacks"] = terminal_map
        terminal_key = f"{umo}::{enriched_tweet.get('id') or enriched_tweet.get('link') or ''}"
        if isinstance(terminal_map, dict) and terminal_key in terminal_map:
            logger.info(f"[TwitterRSS] 群聊 {umo} 推文 {enriched_tweet.get('id')} 已完成富媒体降级，跳过重复卡片")
            return True

        raw_videos = enriched_tweet.get("local_videos", [])
        has_video = bool(raw_videos or enriched_tweet.get("has_video") or enriched_tweet.get("video_urls"))
        raw_theme = str(self._get_setting("tweet_card_theme", "浅色经典") or "浅色经典").strip().lower()
        card_theme = "dark" if raw_theme in ("dark", "暗夜黑", "深色", "夜间") else "light"
        render_payload = {
            "card_theme": card_theme,
            "is_retweet": bool(enriched_tweet.get("is_retweet", False)),
            "retweeter_username": enriched_tweet.get("retweeter_username", ""),
            "retweeter_name": enriched_tweet.get("retweeter_name", ""),
            "retweeter_avatar_src": enriched_tweet.get("retweeter_avatar_src", ""),
            "author_name": author_name,
            "author_initial": author_name[:1].upper(),
            "username": enriched_tweet.get("username", ""),
            "avatar_src": enriched_tweet.get("avatar_src", ""),
            "is_verified": bool(enriched_tweet.get("is_verified", False)),
            "has_video": has_video,
            "subscription_hashtag": str(enriched_tweet.get("subscription_hashtag") or "").lstrip("#＃"),
            "orig_body": orig_body,
            "orig_tags": orig_tags,
            "translated_body": translated_body,
            "translated_tags": translated_tags,
            "quote_info": enriched_tweet.get("quote_info"),
            "display_images": enriched_tweet.get("display_images", []),
            "pub_date": enriched_tweet.get("pub_date", ""),
        }

        logger.info(
            f"[TwitterRSS] 正在为群聊 {umo} 渲染推文卡片: @{enriched_tweet.get('username')} ({enriched_tweet.get('id')})"
        )
        if self._get_setting("enable_japanese_furigana", True):
            try:
                render_payload = await asyncio.to_thread(
                    annotate_original, render_payload,
                    self._get_setting("japanese_furigana_style", "平假名"),
                )
            except Exception as exc:
                logger.warning(f"[TwitterRSS] 日语注音失败，保留原文渲染: {exc}")
        _loader = globals().get("_load_html_template")
        card_tmpl = _loader("tweet_card.html") if callable(_loader) else TWEET_CARD_TMPL
        rendered_card_path = await self._render_html_to_image(card_tmpl, render_payload)
        # Video thumbnails stay in the card; image tweets retain original-image delivery.
        raw_images = (
            enriched_tweet.get("local_images", [])
            if not has_video and self._should_send_original_images(group_rule or enriched_tweet.get("_group_rule"))
            else []
        )
        external_links = self._tweet_external_links(enriched_tweet) if self._get_setting("include_external_links", True) else []
        link_components = [Comp.Plain("\n站外链接：\n" + "\n".join(external_links))] if external_links else []
        send_mode = str(self._get_setting("push_send_mode", "separate_messages") or "separate_messages")

        # 合并转发判断：当开启 enable_merge_forward_over_3 且（原图数 > 3 或 渲染卡+原图总数 > 3）时，使用合并转发
        enable_merge_forward = bool(self._get_setting("enable_merge_forward_over_3", True))
        merge_threshold = max(1, int(self._get_setting("merge_forward_image_threshold", 3) or 3))
        total_img_count = 1 + len(raw_images) + len(raw_videos)
        use_merge_forward = enable_merge_forward and (
            len(raw_images) > merge_threshold or total_img_count > merge_threshold
        )

        # 分条发送时记录已经成功发送的部分，失败重试只补发未完成部分。
        progress_map = self.state.setdefault("delivery_progress", {})
        progress_key = terminal_key
        progress = progress_map.setdefault(progress_key, {"card": False, "images": [], "videos": []})
        if not isinstance(progress, dict):
            progress = {"card": False, "images": [], "videos": []}
            progress_map[progress_key] = progress
        sent_image_indexes = {int(i) for i in (progress.get("images") or []) if str(i).isdigit()}
        sent_video_indexes = {int(i) for i in (progress.get("videos") or []) if str(i).isdigit()}

        terminal_media_fallback = False

        async def mark_terminal_media_fallback():
            terminal_map[terminal_key] = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
            # Best effort: the in-memory marker still protects this process if the
            # state file is temporarily busy, and a later cycle can persist it.
            try:
                await self._save_state()
            except Exception as save_exc:
                logger.debug(f"[TwitterRSS] 保存富媒体降级标记跳过: {save_exc}")

        async def finish_delivery():
            progress_map.pop(progress_key, None)
            await self._save_state()

        try:
            if use_merge_forward:
                sender_name = f"{author_name} (@{enriched_tweet.get('username', 'X')})"
                bot_uin = str(self._get_setting("merge_forward_uin", "10000") or "10000").strip()
                if not bot_uin.isdigit():
                    bot_uin = "10000"

                # 判断是否为 QQ 官方机器人会话（umo 含 qq_official 或群号为 32 位十六进制 OpenID）
                umo_tail = umo.split(":")[-1]
                is_qq_official = (
                    "qq_official" in umo.lower()
                    or "qqofficial" in umo.lower()
                    or bool(re.match(r"^[0-9A-Fa-f]{32}$", umo_tail))
                )

                # 若是 OneBot v11 (aiocqhttp) 等支持 Comp.Node 的平台，构造合并转发节点
                if not is_qq_official and hasattr(Comp, "Node"):
                    try:
                        node_list = [
                            Comp.Node(
                                uin=int(bot_uin),
                                name=sender_name,
                                content=[self._make_image_comp(rendered_card_path)] + link_components,
                            )
                        ]
                        for raw_img in raw_images:
                            node_list.append(
                                Comp.Node(
                                    uin=int(bot_uin),
                                    name=sender_name,
                                    content=[self._make_image_comp(raw_img)],
                                )
                            )
                        for raw_video in raw_videos:
                            node_list.append(
                                Comp.Node(
                                    uin=int(bot_uin), name=sender_name,
                                    content=[self._make_video_comp(raw_video)],
                                )
                            )
                        forward_comp = (
                            Comp.Nodes(node_list)
                            if hasattr(Comp, "Nodes")
                            else node_list
                        )
                        chain_items = (
                            [forward_comp]
                            if not isinstance(forward_comp, list)
                            else forward_comp
                        )
                        await self._send_to_umo(umo, MessageChain(chain_items))
                        await finish_delivery()
                        return
                    except Exception as fwd_err:
                        logger.warning(
                            f"[TwitterRSS] 合并转发 (Comp.Nodes) 发送失败，自动回退为单条合并消息链发送: {fwd_err}"
                        )

                # 若当前平台为 qq_official（腾讯官方接口不支持伪造合并转发节点）或合并转发异常，自动回退为单条消息链合并发送
                chain_comps = [self._make_image_comp(rendered_card_path)]
                chain_comps.extend(self._make_video_comp(v) for v in raw_videos)
                for raw_img in raw_images:
                    chain_comps.append(self._make_image_comp(raw_img))
                chain_comps.extend(link_components)
                try:
                    await self._send_to_umo(umo, MessageChain(chain_comps))
                except Exception as media_exc:
                    if not self._is_unsupported_rich_media_error(media_exc):
                        raise
                    terminal_media_fallback = True
                    logger.warning(
                        f"[TwitterRSS] 群聊 {umo} 富媒体格式不支持，降级仅发送推文卡片: {media_exc}"
                    )
                    await self._send_to_umo(
                        umo, MessageChain([self._make_image_comp(rendered_card_path)] + link_components)
                    )
                    await mark_terminal_media_fallback()
                await finish_delivery()
                return

            if send_mode == "single_chain":
                chain_comps = [self._make_image_comp(rendered_card_path)]
                chain_comps.extend(self._make_video_comp(v) for v in raw_videos)
                for raw_img in raw_images:
                    chain_comps.append(self._make_image_comp(raw_img))
                chain_comps.extend(link_components)
                try:
                    await self._send_to_umo(umo, MessageChain(chain_comps))
                except Exception as media_exc:
                    if not self._is_unsupported_rich_media_error(media_exc):
                        raise
                    terminal_media_fallback = True
                    logger.warning(
                        f"[TwitterRSS] 群聊 {umo} 富媒体格式不支持，降级仅发送推文卡片: {media_exc}"
                    )
                    await self._send_to_umo(
                        umo, MessageChain([self._make_image_comp(rendered_card_path)] + link_components)
                    )
                    await mark_terminal_media_fallback()
                await finish_delivery()
            else:
                if not progress.get("card"):
                    await self._send_to_umo(
                        umo, MessageChain([self._make_image_comp(rendered_card_path)] + link_components)
                    )
                    progress["card"] = True
                    await self._save_state()
                for video_index, raw_video in enumerate(raw_videos):
                    if video_index in sent_video_indexes:
                        continue
                    await asyncio.sleep(0.6)
                    try:
                        await self._send_to_umo(umo, MessageChain([self._make_video_comp(raw_video)]))
                    except Exception as media_exc:
                        if not self._is_unsupported_rich_media_error(media_exc):
                            raise
                        terminal_media_fallback = True
                        logger.warning(
                            f"[TwitterRSS] 群聊 {umo} 视频富媒体格式不支持，已跳过该视频并保留卡片: {media_exc}"
                        )
                        await mark_terminal_media_fallback()
                    sent_video_indexes.add(video_index)
                    progress["videos"] = sorted(sent_video_indexes)
                    await self._save_state()
                for image_index, raw_img in enumerate(raw_images):
                    if image_index in sent_image_indexes:
                        continue
                    await asyncio.sleep(0.6)
                    try:
                        await self._send_to_umo(
                            umo, MessageChain([self._make_image_comp(raw_img)])
                        )
                    except Exception as media_exc:
                        if not self._is_unsupported_rich_media_error(media_exc):
                            raise
                        terminal_media_fallback = True
                        logger.warning(
                            f"[TwitterRSS] 群聊 {umo} 图片富媒体格式不支持，已跳过该图片并保留卡片: {media_exc}"
                        )
                        await mark_terminal_media_fallback()
                    sent_image_indexes.add(image_index)
                    progress["images"] = sorted(sent_image_indexes)
                    await self._save_state()
                await finish_delivery()
            logger.info(
                f"[TwitterRSS] 已向群聊 {umo} 推送推文 @{enriched_tweet.get('username')} ({enriched_tweet.get('id')})，附带视频 {len(raw_videos)} 个、原图 {len(raw_images)} 张"
            )
        except Exception as e:
            logger.error(f"[TwitterRSS] 向群聊会话 {umo} 推送推文失败: {e}")
            if terminal_media_fallback:
                # The card was already delivered and the platform rejected only
                # the rich-media part. Treat this as terminal so the scanner
                # records the tweet as seen instead of replaying the card.
                try:
                    progress_map.pop(progress_key, None)
                    await self._save_state()
                except Exception as cleanup_exc:
                    logger.debug(f"[TwitterRSS] 清理富媒体失败进度跳过: {cleanup_exc}")
                return True
            if self._is_non_retryable_delivery_error(e):
                raise RuntimeError(f"消息内容违规，已停止该推文重试: {e}") from e
            return False

    def _migrate_group_read_state(self, rule: dict[str, Any], umo: str) -> None:
        """Keep read history when a subscription configuration changes destination."""
        seen_map = self.state.setdefault("seen_ids", {})
        init_keys = self.state.setdefault("initialized_keys", [])
        floors = self.state.setdefault("initial_seen_floors", {})
        targets = self.state.setdefault("group_read_targets", {})
        rule_key = str(rule.get("__template_key") or umo)
        previous = targets.get(rule_key)
        if previous is None:
            # Older versions did not remember which session owned a rule. Only
            # recover an unambiguous, strongly matching inactive destination.
            active = {self._resolve_target_umo(r.get("target_umo", "")) for r in self._get_group_rules()}
            subscriptions = {a.casefold() for a in self._get_rule_accounts(rule)}
            subscriptions.update(f"#{t}".casefold() for t in self._get_rule_hashtags(rule))
            by_target: dict[str, set[str]] = {}
            for state_key in set(seen_map) | set(init_keys):
                old_umo, separator, account = state_key.rpartition("::")
                if separator and old_umo not in active and old_umo != umo and ":GroupMessage:" in old_umo:
                    by_target.setdefault(old_umo, set()).add(account.casefold())
            matches = []
            for old_umo, accounts in by_target.items():
                overlap = subscriptions & accounts
                score = len(overlap) / len(subscriptions | accounts) if overlap else 0
                if score >= 0.6:
                    matches.append((score, old_umo))
            matches.sort(reverse=True)
            if matches and (len(matches) == 1 or matches[0][0] > matches[1][0]):
                previous = matches[0][1]
        if previous and previous != umo:
            prefix = f"{previous}::"
            moved = 0
            for old_key in set(seen_map) | set(init_keys):
                if not old_key.startswith(prefix):
                    continue
                new_key = f"{umo}::{old_key[len(prefix):].casefold()}"
                ids = [self._tweet_identity(x) for x in seen_map.get(old_key, [])]
                current = [self._tweet_identity(x) for x in seen_map.get(new_key, [])]
                seen_map[new_key] = list(dict.fromkeys(ids + current))[-300:]
                if old_key in init_keys:
                    if new_key not in init_keys:
                        init_keys.append(new_key)
                    # Older entries outside the retained read history must not
                    # be replayed. Use the oldest known ID, preserving newer
                    # failed deliveries that still need retrying.
                    floor = floors.get(old_key) or min((int(x) for x in ids if x.isdigit()), default=0)
                    floors[new_key] = max(int(floors.get(new_key, 0)), int(floor))
                moved += 1
            logger.info(f"[TwitterRSS] 群[{rule.get('group_name')}] 会话变更，继承 {moved} 个订阅的已读记录: {previous} -> {umo}")
        targets[rule_key] = umo

    async def check_all_accounts(
        self, manual: bool = False, target_rule: dict[str, Any] | None = None
    ) -> dict[str, int]:
        """Fetch each subscription once, then fan out to independent group consumers."""
        if manual and target_rule is None:
            raise ValueError("手动检查必须指定当前群聊规则，禁止回退到全局扫描")
        async with self._lock:
            rules = [target_rule] if target_rule is not None else self._get_group_rules()
            scope = f"群[{target_rule.get('group_name') or target_rule.get('target_umo')}]" if target_rule is not None else "全部群聊"
            operation = "手动检查" if manual else "后台扫描"
            stats = {"fetched": 0, "new": 0, "pushed": 0}
            if not rules:
                return stats
            fetch_limit = max(1, min(12, int(self._get_setting("fetch_concurrency", 4) or 4)))
            process_limit = max(1, min(8, int(self._get_setting("processing_concurrency", 3) or 3)))
            fetch_slots = asyncio.Semaphore(fetch_limit)
            process_slots = asyncio.Semaphore(process_limit)
            media_slots = asyncio.Semaphore(process_limit)
            seen_map = self.state.setdefault("seen_ids", {})
            init_keys = self.state.setdefault("initialized_keys", [])
            initial_floors = self.state.setdefault("initial_seen_floors", {})
            first_run_mark_seen = bool(self._get_setting("first_run_mark_seen", True))
            history = {self._tweet_identity(t): t for t in self.history_tweets}
            prepared_tasks: dict[str, asyncio.Task] = {}
            subscribers: dict[str, list[asyncio.Queue]] = {}
            sources: dict[str, tuple[str, bool]] = {}
            group_seen: dict[str, set[str]] = {}
            group_locks: dict[str, asyncio.Lock] = {}
            consumers = []
            queues = []

            async def prepare_shared(tweet):
                # Keep source-specific hashtag metadata out of the shared media result.
                async with media_slots:
                    base = copy.deepcopy(tweet)
                    base.pop("subscription_hashtag", None)
                    base.pop("subscription_hashtags", None)
                    return await self._prepare_tweet_media(base)

            async def process_source(rule, umo, key, account, is_hashtag, tweets):
                if not tweets:
                    if not is_hashtag and account.strip().lstrip("@").lower() in self._not_found_accounts:
                        stats.setdefault("unavailable_accounts", []).append(account)
                    return
                state_key = f"{umo}::{key}"
                # Migrate older case-sensitive account keys without replaying history.
                for old_key in list(seen_map):
                    if old_key.startswith(f"{umo}::") and old_key[len(umo) + 2:].casefold() == key and old_key != state_key:
                        seen_map[state_key] = list(dict.fromkeys(seen_map.get(state_key, []) + seen_map.pop(old_key)))
                        if old_key in init_keys:
                            init_keys.remove(old_key)
                            if state_key not in init_keys:
                                init_keys.append(state_key)
                read_order = dict.fromkeys(self._tweet_identity(x) for x in seen_map.get(state_key, []))
                seen = group_seen[umo]
                first = state_key not in init_keys
                candidates = []
                for tweet in tweets:
                    identity = self._tweet_identity(tweet)
                    prior = history.get(identity)
                    if prior is not None and is_hashtag:
                        prior["subscription_hashtags"] = list(dict.fromkeys(
                            prior.get("subscription_hashtags", [])
                            + ([prior["subscription_hashtag"]] if prior.get("subscription_hashtag") else [])
                            + [account[1:]]
                        ))
                    if identity in read_order:
                        continue
                    floor = int(initial_floors.get(state_key, 0))
                    if floor and identity.isdigit() and int(identity) <= floor:
                        read_order[identity] = None
                        continue
                    if identity in seen or self._should_skip_tweet(tweet, rule):
                        read_order[identity] = None
                        continue
                    if prior is None:
                        prior = copy.deepcopy(tweet)
                        history[identity] = prior
                        self.history_tweets.append(prior)
                    candidates.append(tweet)
                if first and first_run_mark_seen and not manual:
                    mark_only, candidates = candidates, []
                    logger.info(f"[TwitterRSS] 群[{rule.get('group_name')}] 订阅 {account} 首次初始化，标记 {len(mark_only)} 条历史已读")
                elif first:
                    mark_only, candidates = candidates[:-2], candidates[-2:]
                else:
                    mark_only = []
                for tweet in mark_only:
                    read_order[self._tweet_identity(tweet)] = None
                    seen.add(self._tweet_identity(tweet))
                baseline_tweets = tweets if first_run_mark_seen and not manual else mark_only
                if first and baseline_tweets:
                    # RSS/JSON sources expose different history depths. Freeze
                    # the initial baseline so a later deeper feed stays read.
                    initial_floors[state_key] = max(
                        (int(self._tweet_identity(t)) for t in baseline_tweets if self._tweet_identity(t).isdigit()),
                        default=0,
                    )
                # Initialization applies to this subscription, not each process restart.
                if first:
                    init_keys.append(state_key)
                seen_map[state_key] = list(read_order)[-300:]
                for tweet in candidates:
                    identity = self._tweet_identity(tweet)
                    if identity in seen:
                        read_order[identity] = None
                        continue
                    stats["new"] += 1
                    try:
                        media_key = (identity, tweet.get("username"), bool(tweet.get("is_retweet")), tweet.get("rt_status_id"))
                        if media_key not in prepared_tasks:
                            prepared_tasks[media_key] = asyncio.create_task(prepare_shared(tweet))
                        prepared = copy.deepcopy(await prepared_tasks[media_key])
                        for field in ("subscription_hashtag", "subscription_hashtags"):
                            if field in tweet:
                                prepared[field] = copy.deepcopy(tweet[field])
                        async with process_slots:
                            worth, enriched = await self.evaluate_tweet_for_group(prepared, rule)
                            if worth:
                                sent = await self.push_tweet_to_umo(enriched, umo, group_rule=rule)
                                if sent is False:
                                    raise RuntimeError("推送失败")
                                stats["pushed"] += 1
                        history[identity]["ai_summary"] = enriched.get("translated_body", "")
                        read_order[identity] = None
                        seen.add(identity)
                        seen_map[state_key] = list(read_order)[-300:]
                        # Persist completed deliveries while other groups are still processing.
                        await self._save_state()
                        terminal_map = self.state.get("terminal_media_fallbacks")
                        if isinstance(terminal_map, dict):
                            terminal_map.pop(f"{umo}::{identity}", None)
                    except Exception as exc:
                        if self._is_non_retryable_delivery_error(exc):
                            read_order[identity] = None
                            seen.add(identity)
                            progress_map = self.state.get("delivery_progress")
                            if isinstance(progress_map, dict):
                                progress_map.pop(
                                    f"{umo}::{tweet.get('id') or tweet.get('link') or ''}",
                                    None,
                                )
                            logger.error(
                                f"[TwitterRSS] 群[{rule.get('group_name')}] 推文 {identity} "
                                f"因消息内容违规跳过，后续不再自动重试: {exc}"
                            )
                        else:
                            logger.error(f"[TwitterRSS] 群[{rule.get('group_name')}] 处理推文 {identity} 失败，将在下轮重试: {exc}")
                seen_map[state_key] = list(read_order)[-300:]

            async def consume(rule, umo, queue):
                while True:
                    item = await queue.get()
                    if item is None:
                        return
                    key, account, is_hashtag, tweets = item
                    try:
                        async with group_locks[umo]:
                            await process_source(rule, umo, key, account, is_hashtag, tweets)
                    except Exception as exc:
                        logger.error(f"[TwitterRSS] 群[{rule.get('group_name')}] 处理订阅 {account} 失败: {exc}")

            for rule in rules:
                umo = self._resolve_target_umo(rule.get("target_umo", ""))
                if not umo:
                    continue
                self._migrate_group_read_state(rule, umo)
                queue = asyncio.Queue()
                queues.append(queue)
                group_locks.setdefault(umo, asyncio.Lock())
                group_seen.setdefault(umo, {
                    self._tweet_identity(tweet_id)
                    for key, ids in seen_map.items() if key.startswith(f"{umo}::")
                    for tweet_id in ids
                })
                subscriptions = [(a, False) for a in self._get_rule_accounts(rule)] + [(f"#{t}", True) for t in self._get_rule_hashtags(rule)]
                for account, is_hashtag in subscriptions:
                    key = account if account.startswith(("http://", "https://")) else account.casefold()
                    sources.setdefault(key, (account, is_hashtag))
                    subscribers.setdefault(key, []).append(queue)
                consumers.append(asyncio.create_task(consume(rule, umo, queue)))

            async def produce(key, account, is_hashtag):
                tweets = []
                try:
                    async with fetch_slots:
                        tweets = await self._fetch_hashtag_tweets(account[1:]) if is_hashtag else await self._fetch_account_tweets(account)
                    stats["fetched"] += len(tweets)
                except Exception as exc:
                    logger.warning(f"[TwitterRSS] 抓取订阅 {account} 失败: {exc}")
                for queue in subscribers[key]:
                    queue.put_nowait((key, account, is_hashtag, tweets))

            await self._save_state()
            producers = [asyncio.create_task(produce(key, *source)) for key, source in sources.items()]
            logger.info(f"[TwitterRSS] {operation} {scope} 开始：{len(sources)} 个唯一订阅，抓取并发 {fetch_limit}，处理并发 {process_limit}")
            try:
                await asyncio.gather(*producers)
                for queue in queues:
                    queue.put_nowait(None)
                await asyncio.gather(*consumers, return_exceptions=True)
            finally:
                tasks = producers + consumers + list(prepared_tasks.values())
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await self._save_state()
                await self._save_history()
            logger.info(f"[TwitterRSS] {operation} {scope} 完成：累计拉取 {stats['fetched']} 条，发现新推文 {stats['new']} 条，筛选通过并推送 {stats['pushed']} 条。")
            return stats

    async def test_push_for_group(
        self,
        group_rule: dict[str, Any],
        limit: int = 3,
        target_account: str = "",
    ) -> dict[str, Any]:
        """Test N random local subscriptions once each, or N tweets from an explicit account."""
        if limit < 1:
            raise ValueError("测试条数必须为正整数")
        async with self._lock:
            umo = self._resolve_target_umo(group_rule.get("target_umo", ""))
            if target_account.strip():
                requested = target_account.strip()
                is_hashtag = requested.startswith(("#", "＃"))
                source_name = requested.lstrip("#＃").strip() if is_hashtag else requested.lstrip("@")
                sources = [(f"#{source_name}" if is_hashtag else source_name, is_hashtag)] if source_name else []
            else:
                sources = [(a, False) for a in self._get_rule_accounts(group_rule)]
                sources += [(f"#{tag}", True) for tag in self._get_rule_hashtags(group_rule)]
            stats = {"accounts": 0, "subscriptions": 0, "fetched": 0, "sampled": 0,
                     "evaluated": 0, "pushed": 0, "filtered": 0, "failed": 0,
                     "unavailable_accounts": [], "empty_hashtags": [], "unavailable_hashtags": []}
            if not sources or not umo:
                return stats
            if not target_account.strip():
                sources = random.sample(sources, min(limit, len(sources)))
            concurrency = max(1, min(12, int(self._get_setting("fetch_concurrency", 4) or 4)))
            selected = []
            selected_ids = set()
            logger.info(
                f"[TwitterRSS] 随机测试 群[{group_rule.get('group_name') or umo}]："
                f"仅抓取选中的 {len(sources)} 个订阅：{', '.join(account for account, _ in sources)}"
            )

            async def fetch_source(account, is_hashtag):
                stats["subscriptions"] += 1
                if not is_hashtag:
                    stats["accounts"] += 1
                try:
                    tweets = await self._fetch_hashtag_tweets(account[1:]) if is_hashtag else await self._fetch_account_tweets(account)
                except Exception as exc:
                    logger.warning(f"[TwitterRSS] 测试抓取 {account} 失败: {exc}")
                    if is_hashtag:
                        stats["unavailable_hashtags"].append(account)
                    return account, []
                stats["fetched"] += len(tweets)
                if not tweets:
                    if is_hashtag:
                        stats["empty_hashtags"].append(account)
                    elif account.strip().lstrip("@").lower() in self._not_found_accounts:
                        stats["unavailable_accounts"].append(account)
                return account, tweets

            for offset in range(0, len(sources), concurrency):
                batch = sources[offset:offset + concurrency]
                tasks = [asyncio.create_task(fetch_source(*source)) for source in batch]
                try:
                    results = await asyncio.gather(*tasks)
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                for account, tweets in results:
                    pool = {}
                    for tweet in tweets:
                        identity = self._tweet_identity(tweet)
                        if identity not in selected_ids and identity not in pool and not self._should_skip_tweet(tweet, group_rule):
                            pool[identity] = (account, tweet)
                    count = limit if target_account.strip() else 1
                    for entry in random.sample(list(pool.values()), min(count, len(pool))):
                        selected.append(entry)
                        selected_ids.add(self._tweet_identity(entry[1]))

            stats["sampled"] = len(selected)
            seen_map = self.state.setdefault("seen_ids", {})
            history = {self._tweet_identity(tweet): tweet for tweet in self.history_tweets}
            try:
                for account, tweet in selected:
                    stats["evaluated"] += 1
                    try:
                        prepared = await self._prepare_tweet_media(copy.deepcopy(tweet))
                        worth, enriched = await self.evaluate_tweet_for_group(prepared, group_rule)
                        if worth:
                            if await self.push_tweet_to_umo(enriched, umo, group_rule) is False:
                                raise RuntimeError("推送失败")
                            stats["pushed"] += 1
                        else:
                            stats["filtered"] += 1
                        identity = self._tweet_identity(tweet)
                        if identity not in history:
                            history[identity] = copy.deepcopy(tweet)
                            self.history_tweets.append(history[identity])
                        history[identity]["ai_summary"] = enriched.get("translated_body", "")
                        key = account if account.startswith(("http://", "https://")) else account.casefold()
                        state_key = f"{umo}::{key}"
                        seen_map[state_key] = list(dict.fromkeys(seen_map.get(state_key, []) + [tweet["id"]]))[-300:]
                        await self._save_state()
                        terminal_map = self.state.get("terminal_media_fallbacks")
                        if isinstance(terminal_map, dict):
                            terminal_map.pop(f"{umo}::{self._tweet_identity(tweet)}", None)
                    except Exception as exc:
                        stats["failed"] += 1
                        logger.error(f"[TwitterRSS] 测试处理推文 {tweet.get('id')} 失败: {exc}")
            finally:
                await self._save_state()
                await self._save_history()
            return stats

    async def run_daily_digest(
        self, target_rule: dict[str, Any] | None = None,
        scheduled_at: datetime.datetime | None = None,
    ) -> tuple[bool, str]:
        """按群聊各自订阅的账号汇总过去 24 小时推文，渲染马卡龙色系《今日要闻》长图并推送"""
        rules = (
            [target_rule]
            if target_rule is not None
            else [
                r
                for r in self._get_group_rules()
                if r.get("enable_daily_digest", True) and r.get("target_umo")
            ]
        )
        if not rules:
            return False, "未找到已启用每日简报的群聊配置。"

        edition_time = scheduled_at or datetime.datetime.now()
        if scheduled_at and datetime.datetime.now().date() != scheduled_at.date():
            return False, "日报已跨日过期，不再补发。"
        window_end = edition_time.timestamp()
        cutoff = window_end - 24 * 3600
        if not any(t.get("timestamp", 0) >= cutoff for t in self.history_tweets):
            await self.check_all_accounts(manual=False)

        max_items = max(3, int(self._get_setting("daily_digest_max_items", 8) or 8))
        digest_prompt_cfg = str(
            self._get_setting("daily_digest_prompt", "")
            or "请从过去24小时的推文中精选重要动态，整理为今日要闻简讯。"
        ).strip()
        text_provider_id = str(self._get_setting("text_provider_id", "") or "").strip()

        pushed_any = False
        last_img_path = ""
        render_failed = False

        for rule in rules:
            umo = self._resolve_target_umo(rule.get("target_umo", ""))
            if not umo:
                continue

            recent_tweets = [
                t
                for t in self.history_tweets
                if cutoff <= t.get("timestamp", 0) <= window_end
                and self._matches_rule_subscription(t, rule)
            ]
            if not recent_tweets:
                continue

            # 将过去24小时的全部推文（最多取最近100条，不再只截断40条）交给 AI 自主筛选
            pool_limit = max(100, max_items * 4)
            recent_slice = recent_tweets[-pool_limit:]

            candidates_lines: list[str] = []
            for idx, t in enumerate(recent_slice):
                text_snippet = (t.get("text") or "").replace("\n", " ").strip()[:240]
                if not text_snippet:
                    text_snippet = "（无文字配文，仅发布了插画图片）" if t.get("images") else "（无文字内容）"
                trans_hint = (t.get("ai_summary") or "").replace("\n", " ").strip()[:120]
                has_img_tag = "含插画配图" if t.get("images") else "纯文字"
                line = f"[{idx}] @{t.get('username')} ({t.get('author_name')}, {t.get('pub_date')}, {has_img_tag}): {text_snippet}"
                if trans_hint:
                    line += f" | 参考译文: {trans_hint}"
                candidates_lines.append(line)

            system_prompt = (
                "你是一位干练、克制的新闻简报主编。请根据过去24小时的推文素材，自主判断并筛选出真正具备新闻/资讯/作品发布价值的《今日要闻》条目，严格输出 JSON 格式。"
            )
            prompt = (
                f"【编辑要求】\n{digest_prompt_cfg}\n"
                f"【条数上限与自主精选规则】\n"
                f"- 本期要闻的条数上限为 **{max_items} 条**（最多不超过 {max_items} 条）。\n"
                f"- 请由你自主评估下方每一条候选推文是否算作值得报道的“要闻”（例如：新作/新曲发布、角色设计公开、活动/演出预告、联动周边发售、众筹/企划进展、重要动态更新等算作要闻；单纯早安晚安寒暄、无实质内容的闲聊水帖不算要闻）。\n"
                f"- **宁缺毋滥、实事求是**：在不超过 {max_items} 条上限的前提下，你认为有几条真正算新闻，就输出几条（例如若只有 5 条算新闻就只输出 5 条；若有 14 条算新闻就输出 14 条，不要为了凑满上限而塞入水帖，也不要固定停在 8 条）。\n\n"
                "【撰写铁律（必须严格执行）】\n"
                "1. 新闻简讯口吻：title（8~18字）与 summary（20~50字，1~2句话）均采用客观、洗练的新闻报道口吻，直接陈述作者发布了什么主题的插画、设计或动态，有话则长、无话则短。\n"
                "2. 人名尽量保留原文不翻译：在 title 和 summary 中提及画师、歌手、VTuber、创作者昵称或角色名（尤其是日文假名/汉字/英文名，如 ちょこ、ななひら、桃寝ちのい、名取さな、somunia、中村さんそ 等）时，请直接保留原名，严禁将其强行音译或意译为生硬中文（例如不要把 ななひら 译成“奈奈平”，不要把 名取さな 译成“名取纱那”，不要把 桃寝ちのい 简写或改译）！\n"
                "3. 严禁出现废话或提及未知信息：绝对禁止输出“无法判断…”、“未进一步说明…”、“未透露…”、“素材未包含…”、“暂不清楚…”、“未提及…”、“无法核验…”等任何关于信息缺失的表述！只陈述推文已有的明确信息。\n"
                "4. 严禁使用任何 Emoji 表情符号。\n\n"
                f"【过去24小时推文素材列表（共 {len(recent_slice)} 条）】\n" + "\n".join(candidates_lines) + "\n\n"
                "请严格返回如下 JSON 格式：\n"
                "{\n"
                '  "items": [\n'
                "    {\n"
                '      "tweet_index": 0,\n'
                '      "category": "分类标签（2~6字，如 角色设计 / 插画作品 / 联动企划）",\n'
                '      "title": "简明新闻标题（8~18字，不含Emoji）",\n'
                '      "summary": "客观精炼的新闻简讯正文（20~50字，只陈述已有事实，严禁写无法判断或未说明等废话）"\n'
                "    }\n"
                "  ]\n"
                "}"
            )

            try:
                raw_resp = await self._call_llm(
                    prompt=prompt,
                    system_prompt=system_prompt,
                    provider_id=text_provider_id,
                )
                digest_json = self._extract_json_dict(raw_resp)
            except Exception as e:
                logger.error(f"[TwitterRSS] 生成每日24小时要闻简报调用模型失败: {e}")
                digest_json = {}

            raw_items = digest_json.get("items") or []

            # 随机洗牌马卡龙色系调色板，保证每次日报主题与各卡片配色清新柔和且富有变化
            shuffled_palettes = list(MACARON_PALETTES)
            random.shuffle(shuffled_palettes)
            theme_palette = random.choice(shuffled_palettes)

            rendered_items: list[dict[str, Any]] = []
            used_indices: set[int] = set()

            for i, entry in enumerate(raw_items[:max_items]):
                idx = entry.get("tweet_index", -1)
                if not isinstance(idx, int) or idx < 0 or idx >= len(recent_slice) or idx in used_indices:
                    continue
                used_indices.add(idx)
                src_tweet = recent_slice[idx]

                thumb_src = ""
                item_palette = shuffled_palettes[len(rendered_items) % len(shuffled_palettes)]
                if src_tweet.get("images"):
                    local_img_path, b64_uri = await self._download_image_cached(src_tweet["images"][0])
                    thumb_src = b64_uri or src_tweet["images"][0]
                    if local_img_path:
                        item_palette = await asyncio.to_thread(
                            _extract_macaron_palette_from_image_sync,
                            local_img_path,
                            item_palette,
                        )

                clean_cat = _clean_digest_text(str(entry.get("category") or "资讯速递"), is_summary=False)
                clean_title = _clean_digest_text(
                    str(entry.get("title") or src_tweet.get("title") or f"@{src_tweet.get('username')} 发布新动态"),
                    is_summary=False,
                )
                clean_summary = _clean_digest_text(
                    str(entry.get("summary") or src_tweet.get("ai_summary") or src_tweet.get("text") or "发布了最新作品动态。"),
                    is_summary=True,
                )

                rendered_items.append(
                    {
                        "category": clean_cat or "资讯速递",
                        "username": src_tweet.get("username", ""),
                        "author_name": _clean_digest_text(src_tweet.get("author_name", ""), is_summary=False),
                        "pub_date": src_tweet.get("pub_date", ""),
                        "title": clean_title,
                        "summary": clean_summary,
                        "thumb_src": thumb_src,
                        "raw_image_url": src_tweet["images"][0] if src_tweet.get("images") else "",
                        "palette": item_palette,
                    }
                )

            if not rendered_items:
                for i, src_tweet in enumerate(reversed(recent_slice[-max_items:])):
                    thumb_src = ""
                    item_palette = shuffled_palettes[i % len(shuffled_palettes)]
                    if src_tweet.get("images"):
                        local_img_path, b64_uri = await self._download_image_cached(src_tweet["images"][0])
                        thumb_src = b64_uri or src_tweet["images"][0]
                        if local_img_path:
                            item_palette = await asyncio.to_thread(
                                _extract_macaron_palette_from_image_sync,
                                local_img_path,
                                item_palette,
                            )
                    fallback_text = _clean_digest_text(
                        src_tweet.get("ai_summary") or src_tweet.get("text") or "发布了全新插画作品动态。",
                        is_summary=True,
                    )
                    rendered_items.append(
                        {
                            "category": "动态速递",
                            "username": src_tweet.get("username", ""),
                            "author_name": _clean_digest_text(src_tweet.get("author_name", ""), is_summary=False),
                            "pub_date": src_tweet.get("pub_date", ""),
                            "title": f"@{src_tweet.get('username')} 发布最新动态",
                            "summary": fallback_text,
                            "thumb_src": thumb_src,
                            "raw_image_url": src_tweet["images"][0] if src_tweet.get("images") else "",
                            "palette": item_palette,
                        }
                    )

            # 综合下方所有新闻词条的颜色进行色相环聚类与向量合成，取出最契合整期所有词条的全局主题配色
            lead_palette, mid_palette, end_palette = _compute_harmonious_digest_theme(
                rendered_items, theme_palette
            )

            now = edition_time
            render_data = {
                "date_str": now.strftime("%Y.%m.%d"),
                "scheduled_at": scheduled_at.isoformat() if scheduled_at else None,
                "total_count": len(recent_tweets),
                "group_name": str(rule.get("group_name") or ""),
                "generated_at": now.strftime("%H:%M"),
                "account_count": len(self._get_rule_accounts(rule)) + len(self._get_rule_hashtags(rule)),
                "theme": lead_palette,
                "theme_mid": mid_palette,
                "theme_end": end_palette,
                "items": rendered_items,
            }

            # Persist the edition before rendering so retries reuse the same selected items.
            if scheduled_at:
                await self._archive_daily_digest(
                    umo=umo, group_name=str(rule.get("group_name") or umo),
                    date_key=now.strftime("%Y-%m-%d"), digest_img_path="", render_data=render_data,
                )
            try:
                _loader = globals().get("_load_html_template")
                digest_tmpl = _loader("daily_digest.html") if callable(_loader) else DAILY_DIGEST_TMPL
                digest_img_path = await self._render_html_to_image(digest_tmpl, render_data)
            except Exception as exc:
                render_failed = True
                logger.error(f"[TwitterRSS] 群[{rule.get('group_name')}] 日报渲染失败，跳过本群，继续其他群: {exc}")
                continue
            date_key = now.strftime("%Y-%m-%d")
            archived_path = await self._archive_daily_digest(
                umo=umo,
                group_name=str(rule.get("group_name") or umo),
                date_key=date_key,
                digest_img_path=digest_img_path,
                render_data=render_data,
            )
            send_img_path = archived_path if pathlib.Path(archived_path).exists() else digest_img_path
            try:
                if scheduled_at and datetime.datetime.now().date() != scheduled_at.date():
                    return False, "日报已跨日过期，不再补发。"
                result = await self._send_to_umo(
                    umo, MessageChain([self._make_image_comp(send_img_path)])
                )
                if result is False:
                    raise RuntimeError("日报发送失败")
                pushed_any = True
                last_img_path = send_img_path
            except Exception as e:
                logger.error(f"[TwitterRSS] 向会话 {umo} 推送24小时要闻长图失败: {e}")

        if not pushed_any:
            if render_failed:
                return False, "日报图片渲染失败，重试后仍未获得有效图片；请检查渲染服务后重试。"
            return False, "本群过去 24 小时内暂无收录的推文内容。"
        return True, last_img_path
