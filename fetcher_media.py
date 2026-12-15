"""FetcherMediaMixin."""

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


class FetcherMediaMixin:
    @staticmethod
    def _build_hashtag_search_url(tag: str, template: str) -> str:
        parsed = urlsplit(template)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or not any(
            "{query}" in part for part in (parsed.path, parsed.query)
        ):
            raise ValueError("标签搜索源须为包含 {query} 的 HTTP(S) 地址")
        return template.replace("{query}", quote("#" + tag, safe=""))

    def _get_hashtag_search_urls(self, tag: str) -> list[str]:
        templates = self._get_setting("hashtag_search_urls", [])
        if not isinstance(templates, list):
            logger.warning("[TwitterRSS] hashtag_search_urls 必须为列表，已使用内置搜索源")
            templates = []
        urls = []
        for index, template in enumerate(templates or DEFAULT_HASHTAG_SEARCH_URLS, start=1):
            if not isinstance(template, str) or not template.strip():
                continue
            try:
                url = self._build_hashtag_search_url(tag, template.strip())
            except ValueError:
                logger.debug(f"[TwitterRSS] 标签搜索列表第 {index} 项地址无效，已跳过")
                continue
            if url not in urls:
                urls.append(url)
        return urls

    @staticmethod
    def _resolve_nitter_media_url(url: str, base_origin: str = "") -> str:
        """Decode Nitter /pic/ proxy URLs back to direct pbs.twimg.com URLs."""
        raw = html.unescape(str(url or "")).strip()
        if not raw or raw.startswith("data:"):
            return raw
        if base_origin and raw.startswith("/"):
            raw = urljoin(base_origin + "/", raw)
        parsed = urlsplit(raw)
        path = parsed.path or ""
        if not path.startswith("/pic/"):
            return raw
        rest = path[len("/pic/"):].lstrip("/")
        if rest.startswith("orig/"):
            rest = rest[len("orig/"):].lstrip("/")
        decoded = ""
        if rest.startswith("enc/"):
            token = rest[len("enc/"):].split("?", 1)[0].strip("/")
            if token:
                pad = "=" * (-len(token) % 4)
                for decoder in (base64.urlsafe_b64decode, base64.b64decode):
                    try:
                        decoded = decoder(token + pad).decode("utf-8", errors="strict").lstrip("/")
                        break
                    except Exception:
                        continue
        else:
            decoded = unquote(rest).lstrip("/")
        if not decoded:
            return raw
        if decoded.startswith(("http://", "https://")):
            return decoded
        if decoded.startswith("pbs.twimg.com/"):
            return f"https://{decoded}"
        twimg_prefixes = (
            "media/",
            "ext_tw_video_thumb/",
            "tweet_video_thumb/",
            "amplify_video_thumb/",
            "card_img/",
            "profile_images/",
            "profile_banners/",
        )
        if decoded.startswith(twimg_prefixes):
            return f"https://pbs.twimg.com/{decoded}"
        return raw

    def _parse_hashtag_feed(self, body: str, tag: str) -> list[dict[str, Any]]:
        root = ET.fromstring(str(body or "").lstrip("\ufeff").strip())
        if root.tag != "rss" or root.find("channel") is None:
            raise ValueError("标签搜索接口必须返回 RSS 2.0，不能是 HTML 或 JSON")
        items = root.findall("./channel/item")
        tweets = []
        parsed_item_seen = False
        for item in items:
            link = (item.findtext("link") or item.findtext("guid") or "").strip()
            match = re.search(r"/([A-Za-z0-9_]{1,15})/status(?:es)?/(\d+)", urlsplit(link).path)
            if not match:
                logger.debug(f"[TwitterRSS] 标签 #{tag} 搜索结果缺少作者与推文链接，已跳过一条")
                continue
            username, status_id = match.groups()
            link_el = item.find("link")
            if link_el is None:
                link_el = ET.SubElement(item, "link")
            link_el.text = f"https://x.com/{username}/status/{status_id}"
            # Nitter search feeds include 'RT by @retweeter:' titles while the
            # item link and creator identify the original author.
            title = item.find("title")
            if title is not None and title.text:
                title.text = re.sub(
                    r"^RT by @[A-Za-z0-9_]+:\s*", f"RT @{username}: ", title.text
                )
            origin = urlsplit(link)
            base_origin = f"{origin.scheme}://{origin.netloc}" if origin.scheme and origin.netloc else ""
            for field in ("description", "{http://purl.org/rss/1.0/modules/content/}encoded"):
                content = item.find(field)
                if content is not None and content.text:
                    if base_origin:
                        content.text = re.sub(
                            re.escape(base_origin) + r"/([A-Za-z0-9_]{1,15})/status(?:es)?/(\d+)",
                            r"https://x.com/\1/status/\2", content.text,
                        )
                    content.text = re.sub(
                        r'(<(?:img|video|source)\b[^>]*?\b(?:src|poster)=["\'])([^"\']+)(["\'])',
                        lambda m: f"{m.group(1)}{self._resolve_nitter_media_url(m.group(2), base_origin)}{m.group(3)}",
                        content.text,
                        flags=re.I,
                    )
            for child in item.iter():
                if child.tag.lower().endswith(("enclosure", "content", "thumbnail")) and child.attrib.get("url"):
                    child.attrib["url"] = self._resolve_nitter_media_url(child.attrib["url"], base_origin)
            # Parse each item under its actual author; a search feed mixes authors.
            rss = ET.Element("rss", version="2.0")
            channel = ET.SubElement(rss, "channel")
            creator = item.findtext("{http://purl.org/dc/elements/1.1/}creator") or item.findtext("author") or username
            ET.SubElement(channel, "title").text = creator
            channel.append(copy.deepcopy(item))
            parsed = self._parse_rss_xml(ET.tostring(rss, encoding="unicode"), username)
            if parsed:
                parsed_item_seen = True
            for tweet in parsed:
                tweet["id"] = status_id
                if not self._tweet_contains_hashtag(tweet, tag):
                    logger.debug(
                        f"[TwitterRSS] 标签 #{tag} 搜索结果未包含完整标签，已跳过 @{username}/{status_id}"
                    )
                    continue
                tweet["subscription_hashtag"] = tag
                tweets.append(tweet)
        if items and not parsed_item_seen:
            raise ValueError("搜索结果没有可识别的推文链接，无法确认作者")
        return sorted(tweets, key=lambda tweet: tweet["timestamp"])

    def _parse_yahoo_hashtag_search(self, body: str, tag: str) -> list[dict[str, Any]]:
        # Read the data embedded in the public search page without running its scripts.
        match = re.search(r'<script\b[^>]*\bid="__NEXT_DATA__"[^>]*>(.*?)</script>', body, re.S)
        if match is None:
            raise ValueError("Yahoo! JAPAN 搜索页面缺少结果数据")
        try:
            page = json.loads(match[1])["props"]["pageProps"]["pageData"]
            error = page["searchError"]["errorType"]
            if page["status"] != 200 or error not in ("", "zeromatch"):
                raise ValueError("Yahoo! JAPAN 搜索暂不可用")
            if page["query"] != f"#{tag}":
                raise ValueError("Yahoo! JAPAN 返回了其他查询的结果")
            if error == "zeromatch":
                return []
            entries = page["timeline"]["entry"]
        except (KeyError, TypeError) as exc:
            raise ValueError("Yahoo! JAPAN 搜索结果结构已变化") from exc
        if not isinstance(entries, list):
            raise ValueError("Yahoo! JAPAN 搜索结果不是推文列表")

        rss = ET.Element("rss", version="2.0")
        channel = ET.SubElement(rss, "channel")
        replies = set()
        videos = set()
        seen_ids = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            username = str(entry.get("screenName") or "")
            status_id = str(entry.get("id") or "")
            text = entry.get("displayTextBody") or entry.get("displayText")
            timestamp = entry.get("createdAt")
            if not (
                re.fullmatch(r"[A-Za-z0-9_]{1,15}", username)
                and re.fullmatch(r"[0-9]{1,20}", status_id)
                and isinstance(text, str)
                and isinstance(timestamp, int) and 0 < timestamp < 253402300799
            ):
                continue
            if status_id in seen_ids:
                continue
            seen_ids.add(status_id)
            item = ET.SubElement(channel, "item")
            ET.SubElement(item, "link").text = f"https://x.com/{username}/status/{status_id}"
            ET.SubElement(item, "author").text = str(entry.get("name") or username)
            ET.SubElement(item, "pubDate").text = email.utils.formatdate(timestamp, usegmt=True)
            # Treat the index's text as plain text. Reuse the RSS parser for
            # post classification and media so results follow the same rules.
            ET.SubElement(item, "description").text = html.escape(text).replace("\n", "<br>")
            if entry.get("inReplyTo"):
                replies.add(status_id)
            for media in entry.get("media") or []:
                if not isinstance(media, dict) or not isinstance(media.get("item"), dict):
                    continue
                details = media["item"]
                kind = media.get("type")
                image_url = details.get("thumbnailImageUrl") or (
                    details.get("mediaUrl") if kind == "image" else media.get("metaImageUrl")
                )
                if isinstance(image_url, str):
                    image = urlsplit(image_url)
                    if image.scheme == "https" and image.hostname in ("rts-pctr.c.yimg.jp", "pbs.twimg.com"):
                        ET.SubElement(item, "enclosure", url=image_url, type="image/jpeg")
                if kind in ("video", "gif", "animated_gif"):
                    videos.add(status_id)

        if entries and not seen_ids:
            raise ValueError("Yahoo! JAPAN 搜索结果没有可识别的推文")
        tweets = self._parse_hashtag_feed(ET.tostring(rss, encoding="unicode"), tag)
        for tweet in tweets:
            if tweet["id"] in replies:
                tweet["is_reply"] = True
            if tweet["id"] in videos:
                tweet["has_video"] = True
        return tweets

    async def _fetch_hashtag_tweets(self, tag: str) -> list[dict[str, Any]]:
        urls = self._get_hashtag_search_urls(tag)
        empty_result_seen = False
        failures = []
        for index, url in enumerate(urls):
            host = urlsplit(url).hostname or "未知主机"
            is_yahoo = host == "search.yahoo.co.jp" and urlsplit(url).path == "/realtime/search"
            try:
                resp = await self._fetch_feed_response(url)
                # Nitter uses this specific error page for searches with no RSS
                # results. A generic 404 can still mean the endpoint is broken.
                if is_yahoo:
                    resp.raise_for_status()
                    tweets = await asyncio.to_thread(self._parse_yahoo_hashtag_search, resp.text, tag)
                elif (
                    resp.status_code == 404
                    and urlsplit(url).path == "/search/rss"
                    and resp.url.path == "/search/rss"
                    and re.search(r'<div class="error-panel">\s*<span>\s*Search not found\s*</span>', resp.text)
                ):
                    tweets = []
                else:
                    resp.raise_for_status()
                    tweets = await asyncio.to_thread(self._parse_hashtag_feed, resp.text, tag)
                if not tweets:
                    empty_result_seen = True
                    next_step = "，尝试其他源" if index + 1 < len(urls) else ""
                    logger.info(f"[TwitterRSS] 标签 #{tag} 搜索源 {host} 无精确匹配{next_step}")
                    continue
                logger.info(f"[TwitterRSS] 标签 #{tag} 搜索成功: {len(tweets)} 条推文，源 {host}（候选 {index + 1}/{len(urls)}）")
                return tweets
            except Exception as exc:
                if isinstance(exc, (ValueError, ET.ParseError)):
                    self._cool_down_feed(url, 60, "invalid search response")
                if isinstance(exc, httpx.HTTPStatusError):
                    reason = f"HTTP {exc.response.status_code}"
                elif isinstance(exc, ET.ParseError):
                    reason = "响应不是有效 XML"
                elif isinstance(exc, ValueError):
                    reason = str(exc)
                elif isinstance(exc, RuntimeError) and "冷却中" in str(exc):
                    reason = "源站冷却中"
                else:
                    reason = type(exc).__name__
                failures.append(f"{host}：{reason}")
                logger.debug(f"[TwitterRSS] 标签 #{tag} 搜索源 {host} 失败: {reason}")
        if not empty_result_seen:
            detail = "；".join(failures) or "没有有效的搜索源配置"
            raise RuntimeError(f"标签 #{tag} 所有搜索源均失败（{len(urls)} 个候选）: {detail}")
        return []

    @staticmethod
    def _format_template_url(template: str, username: str) -> str:
        if "{username}" in template:
            return template.replace("{username}", username)
        return f"{template.rstrip('/')}/{username}"

    def _build_rss_url(self, account_or_url: str) -> str:
        if account_or_url.startswith(("http://", "https://")):
            return account_or_url
        base = str(
            self._get_setting("rss_base_url", "https://fxtwitter.com/{username}/feed.xml")
            or "https://fxtwitter.com/{username}/feed.xml"
        ).strip()
        if "rsshub.app/twitter/" in base:
            base = "https://fxtwitter.com/{username}/feed.xml"
        return self._format_template_url(base, account_or_url)

    def _get_candidate_urls(self, account_or_url: str) -> list[str]:
        if account_or_url.startswith(("http://", "https://")):
            m = re.search(r"twitter/user/([A-Za-z0-9_]+)", account_or_url)
            if m and "rsshub.app" in account_or_url:
                uname = m.group(1)
                return [self._format_template_url(t, uname) for t in FALLBACK_SOURCE_TEMPLATES]
            return [account_or_url]

        username = account_or_url.strip().lstrip("@")
        primary = self._build_rss_url(username)
        candidates = [primary]

        if self._get_setting("enable_multi_source_fallback", True):
            for tmpl in FALLBACK_SOURCE_TEMPLATES:
                u = self._format_template_url(tmpl, username)
                if u not in candidates:
                    candidates.append(u)
        return candidates

    async def _check_user_not_found_on_twitter(
        self, account: str, explicit_404_hits: int
    ) -> bool:
        """
        向权威接口 (api.fxtwitter.com/{username}) 核验该推特 ID 是否确实不存在 (404 Not Found)。
        避免把单一公共 RSSHub 节点故障误判为账号不存在。
        """
        acct_clean = account.strip().lstrip("@")
        if not acct_clean:
            return True
        if not acct_clean.startswith(("http://", "https://")):
            if not re.match(r"^[A-Za-z0-9_]{1,15}$", acct_clean):
                return True
            username = acct_clean
        else:
            username = acct_clean.rstrip("/").split("/")[-1].lstrip("@")

        if not self.http_client or self.http_client.is_closed:
            await self._init_http_client()

        try:
            check_url = f"https://api.fxtwitter.com/{username}"
            resp = await self._fetch_feed_response(check_url)
            if resp.status_code == 404:
                return True
            if resp.status_code == 200:
                data = resp.json()
                code_val = data.get("code")
                msg_val = str(data.get("message") or "").lower()
                if code_val == 404 or "not found" in msg_val or "suspended" in msg_val:
                    return True
                if data.get("user"):
                    return False
        except Exception:
            pass

        return explicit_404_hits >= 2

    async def _set_account_unavailable(self, account: str, unavailable: bool):
        """Persist a suspected missing account without changing subscriptions."""
        key = account.strip().lstrip("@").lower()
        statuses = self.state.setdefault("unavailable_accounts", {})
        if unavailable:
            self._not_found_accounts.add(key)
            if key in statuses:
                return
            statuses[key] = "疑似不存在或暂不可用"
        else:
            self._not_found_accounts.discard(key)
            if key not in statuses:
                return
            statuses.pop(key)
        await self._save_state()
        self._sync_subscribed_accounts_to_schema()

    async def _fetch_account_tweets(self, account: str) -> list[dict[str, Any]]:
        if not self.http_client or self.http_client.is_closed:
            await self._init_http_client()

        acct_key = account.strip().lstrip("@").lower()
        self._not_found_accounts.discard(acct_key)

        acct_clean = account.strip().lstrip("@")
        if not acct_clean.startswith(("http://", "https://")) and not re.match(
            r"^[A-Za-z0-9_]{1,15}$", acct_clean
        ):
            await self._set_account_unavailable(account, True)
            logger.warning(f"[TwitterRSS] 账号 ID 格式无效 ({account})，标记为疑似不存在或暂不可用，保留订阅。")
            return []

        candidate_urls = self._prioritize_feed_urls(self._get_candidate_urls(account))
        errors: list[str] = []
        explicit_404_hits = 0

        for url in candidate_urls:
            try:
                resp = await self._fetch_feed_response(url)
                final_url = str(resp.url)
                if "google.com/404" in final_url or "x.com/i/flow/login" in final_url:
                    errors.append(f"{url} -> 重定向至无效页面 ({final_url})")
                    continue

                if resp.status_code == 404:
                    if any(
                        d in url
                        for d in ("fxtwitter.com", "fixupx.com", "api.fxtwitter.com")
                    ):
                        explicit_404_hits += 1
                    errors.append(f"{url} -> HTTP 404 Not Found")
                    continue

                resp.raise_for_status()
                body_text = resp.text.strip()
                if not body_text:
                    errors.append(f"{url} -> 返回内容为空")
                    continue

                content_type = resp.headers.get("content-type", "").lower()
                if (
                    "json" in content_type
                    or body_text.startswith("{")
                    or body_text.startswith("[")
                ):
                    try:
                        jdata = json.loads(body_text)
                        if isinstance(jdata, dict) and (
                            jdata.get("code") == 404
                            or "not found" in str(jdata.get("message") or "").lower()
                        ):
                            explicit_404_hits += 1
                            errors.append(f"{url} -> User not found (404)")
                            continue
                    except Exception:
                        pass
                    tweets = await asyncio.to_thread(
                        self._parse_fxtwitter_json, body_text, account
                    )
                else:
                    tweets = await asyncio.to_thread(
                        self._parse_rss_xml, body_text, account
                    )

                if tweets:
                    await self._set_account_unavailable(account, False)
                    logger.info(
                        f"[TwitterRSS] 账号 @{acct_clean} 抓取成功: 从 {url} 解析到 {len(tweets)} 条推文"
                    )
                    return tweets
                errors.append(f"{url} -> 解析到 0 条推文")
                if "<html" in body_text.lower() or "<!doctype html" in body_text.lower():
                    self._cool_down_feed(url, 60)
            except httpx.TimeoutException as e:
                errors.append(f"{url} -> 请求超时 ({type(e).__name__})")
            except Exception as e:
                if isinstance(e, (ValueError, ET.ParseError)):
                    self._cool_down_feed(url)
                err_detail = str(e).strip() or repr(e)
                errors.append(f"{url} -> {type(e).__name__}: {err_detail}")

        if explicit_404_hits and await self._check_user_not_found_on_twitter(account, explicit_404_hits):
            await self._set_account_unavailable(account, True)
            logger.warning(f"[TwitterRSS] 第三方接口提示账号 @{account} 疑似不存在或暂不可用，已标注并保留订阅。")
            return []

        logger.warning(
            f"[TwitterRSS] 账号 {account} 所有订阅源均获取失败：\n"
            + "\n".join(f"  - {err}" for err in errors[:4])
        )
        return []

    async def _fetch_user_profile_cached(self, username: str) -> dict[str, str]:
        """
        从权威接口 https://api.fxtwitter.com/{username} 获取该画师本人的真实头像与昵称，
        彻底解决 RSS <channel><image> 因最新一条是转推而错误变成被转发对象头像的问题。
        """
        uname = username.strip().lstrip("@")
        if not uname or uname.startswith(("http://", "https://")):
            return {}
        key = uname.lower()
        if key in self._user_profile_cache:
            return self._user_profile_cache[key]

        if not self.http_client or self.http_client.is_closed:
            await self._init_http_client()

        try:
            resp = await self._http_get_with_recovery(
                f"https://api.fxtwitter.com/{uname}"
            )
            if resp.status_code == 200:
                data = resp.json()
                user_obj = data.get("user")
                if isinstance(user_obj, dict):
                    prof = {
                        "username": str(user_obj.get("screen_name") or uname).strip(),
                        "author_name": str(user_obj.get("name") or uname).strip(),
                        "avatar_url": str(
                            user_obj.get("avatar_url")
                            or user_obj.get("profile_image_url_https")
                            or ""
                        ).strip(),
                    }
                    if prof["avatar_url"]:
                        self._user_profile_cache[key] = prof
                        return prof
        except Exception as e:
            logger.debug(f"[TwitterRSS] 获取用户 @{uname} 个人资料跳过: {e}")

        return {}

    @staticmethod
    def _extract_media_from_fx_dict(media: Any) -> tuple[list[str], list[str], bool]:
        """
        从 FxTwitter 的 media 字典或列表中提取:
        - images: 图片与视频/GIF封面快照 (.jpg/.png) URL 列表（对 video/gif 优先取 thumbnail_url 快照！）
        - video_urls: 原始视频 (.mp4) URL 列表
        - has_video: 是否包含视频或动图视频流
        """
        images: list[str] = []
        video_urls: list[str] = []
        has_video = False

        def _add_img(u: Any):
            s = str(u or "").strip()
            if s and not s.lower().endswith((".mp4", ".m3u8", ".webm")) and "video.twimg.com" not in s.lower():
                if s not in images:
                    images.append(s)

        def _add_vid(u: Any):
            nonlocal has_video
            s = str(u or "").strip()
            if s:
                has_video = True
                if s not in video_urls:
                    video_urls.append(s)

        if isinstance(media, dict):
            for p in media.get("photos") or []:
                if isinstance(p, dict):
                    _add_img(p.get("url") or p.get("media_url_https"))
            for v in media.get("videos") or []:
                if isinstance(v, dict):
                    has_video = True
                    _add_img(
                        v.get("thumbnail_url")
                        or v.get("poster")
                        or v.get("preview_image_url")
                    )
                    _add_vid(v.get("url"))
            for m in media.get("all") or []:
                if not isinstance(m, dict):
                    continue
                mtype = str(m.get("type") or "").lower()
                if mtype in ("photo", "image"):
                    _add_img(m.get("url") or m.get("thumbnail_url"))
                elif mtype in ("video", "gif", "animated_gif"):
                    has_video = True
                    # 关键：对视频和动图必须优先取 thumbnail_url 快照图片，绝不能把 .mp4 url 当成图片！
                    _add_img(
                        m.get("thumbnail_url")
                        or m.get("poster")
                        or m.get("preview_image_url")
                    )
                    _add_vid(m.get("url"))
        elif isinstance(media, list):
            for m in media:
                if isinstance(m, dict):
                    mtype = str(m.get("type") or "").lower()
                    if mtype in ("video", "gif", "animated_gif") or str(m.get("url") or "").lower().endswith(".mp4"):
                        has_video = True
                        _add_img(
                            m.get("thumbnail_url")
                            or m.get("poster")
                            or m.get("preview_image_url")
                            or m.get("media_url_https")
                        )
                        _add_vid(m.get("url"))
                    else:
                        _add_img(m.get("url") or m.get("media_url_https") or m.get("thumbnail_url"))
                elif isinstance(m, str):
                    if m.lower().endswith((".mp4", ".m3u8")) or "video.twimg.com" in m.lower():
                        _add_vid(m)
                    else:
                        _add_img(m)

        return images, video_urls, has_video

    async def _fetch_single_status_cached(
        self, target_user: str, status_id: str
    ) -> dict[str, Any]:
        """
        根据转推或引用推文的 (username, status_id) 从 api.fxtwitter.com 获取原推真实作者、头像、正文与配图
        """
        skey = f"{target_user.lower()}::{status_id}"
        if skey in self._status_detail_cache:
            return self._status_detail_cache[skey]

        if not self.http_client or self.http_client.is_closed:
            await self._init_http_client()

        try:
            url = f"https://api.fxtwitter.com/{target_user}/status/{status_id}"
            resp = await self._http_get_with_recovery(url)
            if resp.status_code == 200:
                data = resp.json()
                tw = data.get("tweet") or data.get("status")
                if isinstance(tw, dict):
                    author = tw.get("author") or tw.get("user") or {}
                    q_uname = str(author.get("screen_name") or target_user).strip().lstrip("@")
                    q_name = str(author.get("name") or q_uname).strip()
                    q_avatar = str(
                        author.get("avatar_url")
                        or author.get("profile_image_url_https")
                        or ""
                    ).strip()
                    q_text = str(tw.get("text") or tw.get("full_text") or "").strip()
                    q_imgs, q_vids, q_has_vid = self._extract_media_from_fx_dict(tw.get("media"))
                    res = {
                        "username": q_uname,
                        "author_name": q_name,
                        "avatar_url": q_avatar,
                        "text": q_text,
                        "external_links": self._tweet_external_links(tw),
                        "images": q_imgs,
                        "video_urls": q_vids,
                        "has_video": q_has_vid,
                    }
                    quote_obj = tw.get("quote") or tw.get("quoted_status")
                    res.update(self._analyze_retweet_and_quote(
                        q_text, "", f"https://x.com/{q_uname}/status/{status_id}",
                        q_uname, q_uname, explicit_quote=quote_obj,
                    ))
                    res["text"] = res.pop("clean_text")
                    self._status_detail_cache[skey] = res
                    return res
        except Exception as e:
            logger.debug(f"[TwitterRSS] 获取引用/原推详情 {target_user}/{status_id} 失败: {e}")

        return {}

    @classmethod
    def _analyze_retweet_and_quote(
        cls,
        raw_text: str,
        title: str,
        link: str,
        creator_handle: str,
        subscribed_username: str,
        explicit_is_rt: bool = False,
        explicit_quote: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        精准识别【纯转发 (is_retweet)】与【引用转发 (is_quote)】：
        1. 若正文去掉 https://x.com/xxx/status/yyy 链接后为空（如截图中仅有一条原推链接的转推），
           或 <link>/<dc:creator> 指向其他账号，或以 RT @ 开头 -> 判定为纯转发 (is_retweet=True)，并提取原推作者与 status_id。
        2. 若本人有配文 且 包含其他推文状态链接或 quote 对象 -> 判定为引用转发 (is_quote=True)，剔除正文中的裸链接。
        """
        sub_lower = subscribed_username.strip().lstrip("@").lower()
        text = (raw_text or "").strip()
        title_str = (title or "").strip()

        # 清理旧式「引用：https://x.com/...」包装，提取其中的状态链接
        url_matches = list(_STATUS_URL_RE.finditer(text))
        link_match = _STATUS_URL_RE.search(link or "")

        link_user = link_match.group(1) if link_match else ""
        link_sid = link_match.group(2) if link_match else ""

        creator_clean = re.sub(r"^@", "", (creator_handle or "").strip())
        # 提取括号内的 @handle（若有，如 "xxx (@handle)"）
        m_handle = re.search(r"\(@([A-Za-z0-9_]+)\)", creator_clean)
        if m_handle:
            creator_clean = m_handle.group(1)

        # 移除正文中的所有推文状态链接及空的引用括号
        text_no_urls = _STATUS_URL_RE.sub("", text)
        text_no_urls = re.sub(r"「引用[：:]\s*」", "", text_no_urls)
        # 移除 RT @xxx: 前缀以便检查是否有本人正文
        rt_prefix_match = re.match(
            r"^(?:RT|R\s+to|Retweet)\s+@?([A-Za-z0-9_]+)[：:\s]*",
            text_no_urls,
            flags=re.I,
        )
        title_rt_match = re.match(
            r"^(?:RT|R\s+to|Retweet)\s+@?([A-Za-z0-9_]+)",
            title_str,
            flags=re.I,
        )
        text_no_urls = text_no_urls.strip()

        is_retweet = bool(explicit_is_rt or rt_prefix_match or title_rt_match)
        rt_user = ""
        rt_sid = ""

        if rt_prefix_match:
            rt_user = rt_prefix_match.group(1)
        elif title_rt_match:
            rt_user = title_rt_match.group(1)

        # 检查 <link> 是否指向其他人的推文
        if link_user and sub_lower and link_user.lower() != sub_lower:
            is_retweet = True
            rt_user = link_user
            rt_sid = link_sid

        # 检查正文是否仅由一条推文链接构成（即 FxTwitter 把纯转推/无配文引用解析成了裸链接！）
        if not is_retweet and not explicit_quote and url_matches and not text_no_urls:
            first_u, first_sid = url_matches[0].group(1), url_matches[0].group(2)
            is_retweet = True
            rt_user = first_u
            rt_sid = first_sid

        if is_retweet:
            if not rt_user and url_matches:
                rt_user, rt_sid = url_matches[0].group(1), url_matches[0].group(2)
            elif not rt_sid and url_matches:
                rt_sid = url_matches[0].group(2)
            elif not rt_sid and link_sid:
                rt_sid = link_sid
            cleaned_main_text = re.sub(
                r"^(?:RT|R\s+to|Retweet)\s+@?[A-Za-z0-9_]+[：:\s]*",
                "",
                text_no_urls,
                flags=re.I,
            ).strip()
            return {
                "is_retweet": True,
                "is_quote": False,
                "clean_text": cleaned_main_text,
                "rt_username": rt_user,
                "rt_status_id": rt_sid,
                "quote_username": "",
                "quote_status_id": "",
                "quote_data": None,
            }

        # 检查是否为带配文的引用转发 (Quote Tweet)
        is_quote = False
        q_user = ""
        q_sid = ""
        q_data = explicit_quote if isinstance(explicit_quote, dict) else None

        if q_data:
            is_quote = True
            q_author = q_data.get("author") or q_data.get("user") or {}
            q_user = str(q_author.get("screen_name") or "").strip().lstrip("@")
            q_sid = str(q_data.get("id") or q_data.get("id_str") or "").strip()
        elif url_matches and text_no_urls:
            for um in url_matches:
                u_name, u_sid = um.group(1), um.group(2)
                if not link_sid or u_sid != link_sid:
                    is_quote = True
                    q_user = u_name
                    q_sid = u_sid
                    break

        return {
            "is_retweet": False,
            "is_quote": is_quote,
            "clean_text": text_no_urls if (is_quote or url_matches) else text,
            "rt_username": "",
            "rt_status_id": "",
            "quote_username": q_user,
            "quote_status_id": q_sid,
            "quote_data": q_data,
        }

    @staticmethod
    def _extract_external_links(text: str = "", raw_html: str = "") -> list[str]:
        anchors = re.findall(r'''\bhref\s*=\s*["'](https?://[^"']+)["']''', raw_html, flags=re.I)
        candidates = re.findall(r'''https?://[^\s<>"'，。！？；、【】「」『』]+''', html.unescape(str(text or "")), flags=re.I)
        excluded = {"x.com", "twitter.com", "t.co", "twimg.com", "fxtwitter.com", "fixupx.com", "vxtwitter.com", "fixvx.com", "twitfix.com", "xcancel.com"}
        links = []
        for raw in candidates + anchors:
            url = html.unescape(raw).rstrip(".,;:!?，。！？；：）】")
            while url.endswith(")") and url.count(")") > url.count("("):
                url = url[:-1]
            try:
                parts = urlsplit(url)
                host = (parts.hostname or "").lower().rstrip(".")
                if parts.scheme.lower() not in {"http", "https"} or not host:
                    continue
            except ValueError:
                continue
            if any(host == domain or host.endswith(f".{domain}") for domain in excluded) or host.startswith("nitter."):
                continue
            if url not in links:
                links.append(url)
        return links

    @classmethod
    def _tweet_external_links(cls, tweet: dict[str, Any]) -> list[str]:
        """Collect original content/expanded entity links, never model-generated translations or media URLs."""
        links = []
        def add(value):
            if isinstance(value, str):
                for url in cls._extract_external_links(value):
                    if url not in links:
                        links.append(url)
            elif isinstance(value, list):
                for item in value:
                    add(item)
            elif isinstance(value, dict):
                expanded = value.get("unwound_url") or value.get("expanded_url") or value.get("url")
                if expanded:
                    add(expanded)
                for key in ("text", "urls", "facets", "features", "replacement", "uri"):
                    if key in value:
                        add(value[key])
        for field in ("external_links", "text", "full_text", "orig_body", "raw_text", "entities"):
            add(tweet.get(field))
        for field in ("quote_data", "quote_info", "quote", "retweeted_status"):
            nested = tweet.get(field)
            if isinstance(nested, dict):
                add(cls._tweet_external_links(nested))
        return links

    def _parse_fxtwitter_json(self, json_text: str, account: str) -> list[dict[str, Any]]:
        try:
            data = json.loads(json_text)
        except Exception:
            return []

        raw_list: list[Any] = []
        if isinstance(data, list):
            raw_list = data
        elif isinstance(data, dict):
            for key in ("results", "statuses", "tweets", "timeline", "data"):
                val = data.get(key)
                if isinstance(val, list):
                    raw_list = val
                    break
            if not raw_list and isinstance(data.get("status"), dict):
                raw_list = [data["status"]]
            elif not raw_list and isinstance(data.get("tweet"), dict):
                raw_list = [data["tweet"]]

        tweets: list[dict[str, Any]] = []
        username_fallback = (
            account.rstrip("/").split("/")[-1].lstrip("@")
            if account.startswith(("http://", "https://"))
            else account.strip().lstrip("@")
        )

        for item in raw_list:
            if not isinstance(item, dict):
                continue
            st = item.get("status") if isinstance(item.get("status"), dict) else item
            st = st.get("tweet") if isinstance(st.get("tweet"), dict) else st

            rt_obj = st.get("retweeted_status") or item.get("retweeted_status")
            explicit_is_rt = isinstance(rt_obj, dict)

            tid = str(st.get("id") or st.get("id_str") or st.get("url") or "").strip()
            raw_text = str(
                st.get("text")
                or st.get("full_text")
                or (st.get("raw_text", {}) if isinstance(st.get("raw_text"), dict) else {}).get("text")
                or ""
            ).strip()

            author = st.get("author") or st.get("user") or {}
            if not isinstance(author, dict):
                author = {}
            item_username = str(
                author.get("screen_name")
                or author.get("handle")
                or username_fallback
            ).strip().lstrip("@")
            item_author_name = str(author.get("name") or item_username).strip()
            item_avatar_url = str(
                author.get("avatar_url")
                or author.get("profile_image_url_https")
                or ""
            ).strip()

            link = str(
                st.get("url")
                or (f"https://x.com/{item_username}/status/{tid}" if tid else "")
            ).strip()

            images, video_urls, has_video = self._extract_media_from_fx_dict(st.get("media"))
            for u in st.get("mediaURLs") or []:
                if isinstance(u, str):
                    u_clean = u.strip()
                    if u_clean.lower().endswith((".mp4", ".m3u8")) or "video.twimg.com" in u_clean.lower():
                        has_video = True
                        if u_clean not in video_urls:
                            video_urls.append(u_clean)
                    elif u_clean not in images:
                        images.append(u_clean)

            quote_obj = st.get("quote") if isinstance(st.get("quote"), dict) else None
            rt_analysis = self._analyze_retweet_and_quote(
                raw_text=raw_text,
                title=raw_text[:60],
                link=link,
                creator_handle=item_username,
                subscribed_username=username_fallback,
                explicit_is_rt=explicit_is_rt,
                explicit_quote=quote_obj,
            )

            created_ts = st.get("created_timestamp")
            if isinstance(created_ts, (int, float)) and created_ts > 0:
                ts = float(created_ts)
                dt = datetime.datetime.fromtimestamp(ts)
                pub_str = dt.strftime("%Y-%m-%d %H:%M")
            else:
                ts, pub_str = self._parse_pub_date(str(st.get("created_at") or ""))

            if not tid:
                tid = link or hashlib.md5(f"{username_fallback}:{raw_text[:80]}".encode()).hexdigest()

            # 只有当 item_username 确实是订阅账号本人时，才采用其 avatar_url，防止转推污染本人头像
            is_self_author = item_username.lower() == username_fallback.lower()
            safe_avatar = item_avatar_url if is_self_author else ""
            safe_author_name = item_author_name if is_self_author else username_fallback

            tweets.append(
                {
                    "id": tid,
                    "username": username_fallback,
                    "author_name": safe_author_name,
                    "avatar_url": safe_avatar,
                    "title": rt_analysis["clean_text"][:60],
                    "text": rt_analysis["clean_text"],
                    "external_links": self._tweet_external_links(st),
                    "images": images,
                    "video_urls": video_urls,
                    "has_video": has_video,
                    "link": link,
                    "timestamp": ts,
                    "pub_date": pub_str,
                    "is_retweet": rt_analysis["is_retweet"],
                    "is_quote": rt_analysis["is_quote"],
                    "rt_username": rt_analysis["rt_username"],
                    "rt_status_id": rt_analysis["rt_status_id"],
                    "quote_username": rt_analysis["quote_username"],
                    "quote_status_id": rt_analysis["quote_status_id"],
                    "quote_data": rt_analysis["quote_data"],
                }
            )

        tweets.sort(key=lambda x: x["timestamp"])
        return tweets

    def _parse_rss_xml(self, xml_text: str, account: str) -> list[dict[str, Any]]:
        try:
            root = ET.fromstring(xml_text.strip())
        except ET.ParseError:
            return []

        username_fallback = (
            account.rstrip("/").split("/")[-1].lstrip("@")
            if account.startswith(("http://", "https://"))
            else account.strip().lstrip("@")
        )
        channel_title = username_fallback
        channel = root.find("channel")
        if channel is not None:
            ct = channel.findtext("title")
            if ct:
                cleaned_ct = re.sub(r"^(?:Twitter|X)\s*@?\s*", "", ct, flags=re.I).strip()
                channel_title = re.sub(r"\s*\(@[A-Za-z0-9_]+\)\s*$", "", cleaned_ct).strip() or username_fallback

        items_els = root.findall(".//item")
        is_atom = False
        if not items_els:
            items_els = root.findall(".//{http://www.w3.org/2005/Atom}entry") or root.findall(".//entry")
            is_atom = True

        tweets: list[dict[str, Any]] = []
        for el in items_els:
            if is_atom:
                title = self._find_atom_text(el, "title")
                guid = self._find_atom_text(el, "id")
                link = ""
                for lk in el.findall("{http://www.w3.org/2005/Atom}link") + el.findall("link"):
                    href = lk.attrib.get("href", "")
                    if href:
                        link = href
                        break
                raw_html = (
                    self._find_atom_text(el, "content")
                    or self._find_atom_text(el, "summary")
                    or title
                )
                pub_raw = (
                    self._find_atom_text(el, "published")
                    or self._find_atom_text(el, "updated")
                )
                creator_raw = self._find_atom_text(el, "author/name") or ""
            else:
                title = (el.findtext("title") or "").strip()
                link = (el.findtext("link") or "").strip()
                guid = (el.findtext("guid") or link or title).strip()
                content_encoded = el.findtext("{http://purl.org/rss/1.0/modules/content/}encoded")
                description = el.findtext("description")
                raw_html = (content_encoded or description or title).strip()
                pub_raw = (
                    el.findtext("pubDate")
                    or el.findtext("{http://purl.org/dc/elements/1.1/}date")
                    or ""
                ).strip()
                creator_raw = (
                    el.findtext("{http://purl.org/dc/elements/1.1/}creator")
                    or el.findtext("author")
                    or ""
                ).strip()

            # 提取 HTML 中可能内嵌的其它推文链接（例如 <a href="https://x.com/ienu0ienu/status/...">）
            embedded_status_urls: list[str] = []
            for m_href in re.finditer(r"""href=["'](https?://[^"']+/status/\d+[^"']*)["']""", raw_html, flags=re.I):
                u_href = html.unescape(m_href.group(1)).strip()
                if u_href not in embedded_status_urls:
                    embedded_status_urls.append(u_href)

            # Preserve RSS quote content before stripping HTML. Detail APIs may be unavailable.
            rss_quote = None
            main_html = raw_html
            for block in re.finditer(r"<blockquote\b[^>]*>(.*?)</blockquote\s*>", raw_html, flags=re.I | re.S):
                quote_match = _STATUS_URL_RE.search(html.unescape(block.group(1)))
                if quote_match and quote_match.group(2) != link.rsplit("/", 1)[-1]:
                    q_user, q_sid = quote_match.group(1), quote_match.group(2)
                    q_images, q_videos, _ = self._extract_images_and_videos(ET.Element("item"), block.group(1))
                    rss_quote = {
                        "id": q_sid,
                        "author": {"screen_name": q_user, "name": q_user},
                        "text": self._clean_html_to_text(block.group(1)),
                        "media": {"photos": [{"url": u} for u in q_images],
                                  "videos": [{"url": u} for u in q_videos]},
                        "external_links": self._extract_external_links("", block.group(1)),
                    }
                    main_html = raw_html[:block.start()] + raw_html[block.end():]
                    break
            images, video_urls, has_video = self._extract_images_and_videos(el, main_html)
            clean_text = self._clean_html_to_text(main_html)
            if not clean_text and title:
                clean_text = self._clean_html_to_text(title)

            for eu in embedded_status_urls:
                if eu not in clean_text and self._tweet_identity(eu) != self._tweet_identity(link):
                    clean_text = f"{clean_text}\n{eu}".strip()

            rt_analysis = self._analyze_retweet_and_quote(
                raw_text=clean_text,
                title=title,
                link=link,
                creator_handle=creator_raw,
                subscribed_username=username_fallback,
                explicit_quote=rss_quote,
            )

            ts, pub_str = self._parse_pub_date(pub_raw)
            username = username_fallback
            tweet_id = guid or link or hashlib.md5(f"{username}:{clean_text[:80]}".encode()).hexdigest()

            # 注意：绝不使用 FxTwitter RSS 的 <channel><image><url>，因为当第一条是转推时它会变成被转发人的头像！
            # 订阅者本人的真实头像与名称统一在 _prepare_tweet_media 中通过 _fetch_user_profile_cached(username) 获取。
            tweets.append(
                {
                    "id": tweet_id,
                    "username": username,
                    "author_name": channel_title or username,
                    "avatar_url": "",
                    "title": title,
                    "text": rt_analysis["clean_text"],
                    "external_links": self._extract_external_links(clean_text, raw_html),
                    "images": images,
                    "video_urls": video_urls,
                    "has_video": has_video,
                    "link": link,
                    "timestamp": ts,
                    "pub_date": pub_str,
                    "is_retweet": rt_analysis["is_retweet"],
                    "is_quote": rt_analysis["is_quote"],
                    "rt_username": rt_analysis["rt_username"],
                    "rt_status_id": rt_analysis["rt_status_id"],
                    "quote_username": rt_analysis["quote_username"],
                    "quote_status_id": rt_analysis["quote_status_id"],
                    "quote_data": rt_analysis["quote_data"],
                }
            )

        tweets.sort(key=lambda x: x["timestamp"])
        return tweets

    @staticmethod
    def _find_atom_text(el: ET.Element, tag_path: str) -> str:
        ns = "{http://www.w3.org/2005/Atom}"
        parts = tag_path.split("/")
        ns_path = "/".join(f"{ns}{p}" for p in parts)
        val = el.findtext(ns_path) or el.findtext(tag_path)
        return (val or "").strip()

    @classmethod
    def _extract_images_and_videos(
        cls, item_el: ET.Element, raw_html: str
    ) -> tuple[list[str], list[str], bool]:
        """
        从 RSS XML 条目中同时提取:
        - image_urls: 静态图片及 <video poster="..."> 视频封面快照 URL
        - video_urls: .mp4 视频流 URL
        - has_video: 是否包含视频
        """
        img_urls: list[str] = []
        vid_urls: list[str] = []
        has_video = False

        # 1. 提取 <img src="...">
        for match in re.finditer(r'<img[^>]+src=["\']([^"\']+)["\']', raw_html, flags=re.I):
            u = html.unescape(match.group(1)).strip()
            if u and not u.startswith("data:") and "emoji" not in u.lower():
                if u.lower().endswith((".mp4", ".m3u8")) or "video.twimg.com" in u.lower():
                    has_video = True
                    vid_urls.append(u)
                else:
                    img_urls.append(u)

        # 2. 提取 <video poster="..."> 视频封面快照与 <video src="..."> / <source src="...">
        for match in re.finditer(r'<video[^>]+poster=["\']([^"\']+)["\']', raw_html, flags=re.I):
            has_video = True
            poster_u = html.unescape(match.group(1)).strip()
            if poster_u and not poster_u.startswith("data:"):
                img_urls.append(poster_u)

        for match in re.finditer(r'<(?:video|source)[^>]+src=["\']([^"\']+)["\']', raw_html, flags=re.I):
            has_video = True
            v_u = html.unescape(match.group(1)).strip()
            if v_u:
                vid_urls.append(v_u)

        # Nitter may expose only a status link labelled Video plus a /media/
        # cover image. This is still a video, even without a <video> element.
        item_id = cls._tweet_identity(item_el.findtext("link") or "")
        for anchor in re.finditer(r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a\s*>", raw_html, flags=re.I | re.S):
            href, contents = html.unescape(anchor.group(1)), anchor.group(2)
            if (re.search(r"/status/\d+", href)
                    and (not item_id or cls._tweet_identity(href) == item_id)
                    and re.search(r"<img\b", contents, flags=re.I)
                    and cls._clean_html_to_text(contents).casefold() == "video"):
                has_video = True

        # 3. 扫描 raw_html 中可能内嵌的推特视频缩略图域名 (ext_tw_video_thumb / tweet_video_thumb / amplify_video_thumb)
        for match in re.finditer(
            r'https?://pbs\.twimg\.com/(?:ext_tw_video_thumb|tweet_video_thumb|amplify_video_thumb)/[^\s"\'<>]+',
            raw_html,
            flags=re.I,
        ):
            has_video = True
            thumb_u = html.unescape(match.group(0)).strip()
            if thumb_u:
                img_urls.append(thumb_u)

        # 4. 检查 XML 节点 (<enclosure>, <media:content>, <media:thumbnail>)
        for child in item_el.iter():
            tag_lower = child.tag.lower()
            if tag_lower.endswith(("enclosure", "content", "thumbnail")):
                u = html.unescape(child.attrib.get("url", "").strip())
                mtype = child.attrib.get("type", "").lower()
                medium = child.attrib.get("medium", "").lower()
                if not u:
                    continue
                if (
                    "video" in mtype
                    or medium == "video"
                    or u.lower().endswith((".mp4", ".m3u8", ".webm"))
                    or "video.twimg.com" in u.lower()
                ):
                    has_video = True
                    vid_urls.append(u)
                elif (
                    "image" in mtype
                    or medium == "image"
                    or tag_lower.endswith("thumbnail")
                    or any(
                        ext in u.lower()
                        for ext in (
                            ".jpg",
                            ".jpeg",
                            ".png",
                            ".webp",
                            "format=jpg",
                            "format=png",
                            "pbs.twimg.com/",
                        )
                    )
                ):
                    img_urls.append(u)

        dedup_imgs = list(dict.fromkeys(img_urls))
        dedup_vids = list(dict.fromkeys(vid_urls))
        return dedup_imgs, dedup_vids, has_video

    @classmethod
    def _extract_images(cls, item_el: ET.Element, raw_html: str) -> list[str]:
        imgs, _, _ = cls._extract_images_and_videos(item_el, raw_html)
        return imgs

    @staticmethod
    def _clean_html_to_text(raw_html: str) -> str:
        if not raw_html:
            return ""
        raw_html = re.sub(
            r"(<a\b[^>]*>\s*)(?:<br\s*/?>\s*)?Video\s*(?:<br\s*/?>\s*)?(?=<img\b)",
            r"\1", raw_html, flags=re.I,
        )
        text = re.sub(r"<br\s*/?>", "\n", raw_html, flags=re.I)
        text = re.sub(r"</p\s*>", "\n\n", text, flags=re.I)
        text = re.sub(r"</?blockquote[^>]*>", "\n", text, flags=re.I)
        text = re.sub(r"<[^>]+>", "", text)
        text = html.unescape(text)
        lines = [line.strip() for line in text.splitlines()]
        cleaned = "\n".join(lines)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
        return cleaned

    @staticmethod
    def _parse_pub_date(pub_raw: str) -> tuple[float, str]:
        now_ts = time.time()
        if not pub_raw:
            dt = datetime.datetime.fromtimestamp(now_ts)
            return now_ts, dt.strftime("%Y-%m-%d %H:%M")
        try:
            dt = email.utils.parsedate_to_datetime(pub_raw)
            if dt.tzinfo is not None:
                dt = dt.astimezone()
            return dt.timestamp(), dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            pass
        try:
            iso_str = pub_raw.replace("Z", "+00:00")
            dt = datetime.datetime.fromisoformat(iso_str)
            if dt.tzinfo is not None:
                dt = dt.astimezone()
            return dt.timestamp(), dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            dt = datetime.datetime.fromtimestamp(now_ts)
            return now_ts, dt.strftime("%Y-%m-%d %H:%M")

    @staticmethod
    def _split_tweet_body_and_tags(raw_text: str) -> tuple[str, list[str]]:
        """
        将推文拆分为 (正文文本 orig_body, 蓝色标签列表 orig_tags)。
        若推文只有标签没有正文，则 orig_body 为空字符串 ""。
        """
        if not raw_text:
            return "", []

        tags: list[str] = []
        tag_pattern = re.compile(r"(?:^|(?<=\s))[#＃]([^\s#＃]+)")
        for m in tag_pattern.finditer(raw_text):
            tag_val = f"#{m.group(1).strip()}"
            if tag_val not in tags:
                tags.append(tag_val)

        body_without_tags = tag_pattern.sub("", raw_text)
        lines = [line.strip() for line in body_without_tags.splitlines()]
        body_cleaned = "\n".join(line for line in lines if line)
        body_cleaned = re.sub(r"\n{3,}", "\n\n", body_cleaned).strip()
        return body_cleaned, tags

    @staticmethod
    def _prefer_original_image_url(url: str) -> str:
        """仅将 Twitter /media/ 图片升级为原图规格；头像及代理地址保持不变。"""
        value = str(url or "").strip()
        if not value:
            return value
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower()
        if host != "pbs.twimg.com" or not parsed.path.startswith("/media/"):
            return value
        query = parse_qs(parsed.query, keep_blank_values=True)
        # Twitter 媒体规格参数；保留 format 等其它参数。
        query["name"] = ["orig"]
        query.pop("w", None)
        query.pop("h", None)
        encoded = urlencode(query, doseq=True)
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, encoded, parsed.fragment))

    @staticmethod
    def _save_original_image_bytes_sync(raw_bytes: bytes, out_stem: pathlib.Path) -> tuple[pathlib.Path, str] | None:
        """校验并尽量原样保存 JPEG/PNG/GIF，避免不必要的二次压缩。"""
        if not raw_bytes or len(raw_bytes) < 64:
            return None
        try:
            from PIL import Image
            with Image.open(io.BytesIO(raw_bytes)) as im:
                fmt = (im.format or "").upper()
                if fmt not in ("JPEG", "PNG", "GIF"):
                    return None
                if max(im.size) > 8192:
                    return None
                suffix = {"JPEG": ".jpg", "PNG": ".png", "GIF": ".gif"}[fmt]
                out_path = out_stem.with_suffix(suffix)
                out_path.write_bytes(raw_bytes)
                mime = {"JPEG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif"}[fmt]
                return out_path, f"data:{mime};base64,{base64.b64encode(raw_bytes).decode('ascii')}"
        except Exception:
            return None

    @staticmethod
    def _normalize_image_bytes_sync(raw_bytes: bytes, out_stem: pathlib.Path) -> tuple[pathlib.Path, str] | None:
        """
        使用 Pillow 校验并将任何 WebP / 16-bit / CMYK / 非标图片统一转换为 QQ 官方接口 (qq_official) 100% 支持的标准 8-bit RGB JPEG 或 PNG，
        彻底解决 QQOfficial upload_group_and_c2c_image 报错「ServerError: 富媒体文件格式不支持」的问题。
        """
        if not raw_bytes or len(raw_bytes) < 64:
            return None
        try:
            from PIL import Image
            with Image.open(io.BytesIO(raw_bytes)) as im:
                fmt = (im.format or "").upper()
                # 若是动图 GIF 且帧数 > 1，保留标准 GIF
                if fmt == "GIF" and getattr(im, "is_animated", False):
                    out_path = out_stem.with_suffix(".gif")
                    out_path.write_bytes(raw_bytes)
                    b64 = base64.b64encode(raw_bytes).decode("ascii")
                    return out_path, f"data:image/gif;base64,{b64}"

                # 仅对需要转码的格式限制尺寸；可直接发送的 JPEG/PNG/GIF 已在下载入口保留原图。
                max_side = 8192
                w, h = im.size
                if w > max_side or h > max_side:
                    scale = max_side / float(max(w, h))
                    im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)

                # 统一转换为标准 8-bit RGB JPEG（若含透明通道则转为白底 RGB JPEG 或标准 RGBA PNG）
                if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                    rgba = im.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.split()[3])
                    rgb_im = bg
                else:
                    rgb_im = im.convert("RGB")

                buf = io.BytesIO()
                rgb_im.save(buf, format="JPEG", quality=92, optimize=True)
                jpg_bytes = buf.getvalue()
                out_path = out_stem.with_suffix(".jpg")
                out_path.write_bytes(jpg_bytes)
                b64 = base64.b64encode(jpg_bytes).decode("ascii")
                return out_path, f"data:image/jpeg;base64,{b64}"
        except Exception:
            return None

    @staticmethod
    def _extract_frame_from_mp4_bytes_sync(
        mp4_bytes: bytes, out_stem: pathlib.Path
    ) -> tuple[pathlib.Path, str] | None:
        """
        当仅有 .mp4 视频流而无现成封面 URL 时，使用本地 ffmpeg 或 OpenCV (cv2) 从视频流前部提取高清快照帧，
        并统一转换为标准 8-bit RGB JPEG。
        """
        if not mp4_bytes or len(mp4_bytes) < 512:
            return None
        tmp_mp4 = out_stem.with_suffix(".tmp.mp4")
        tmp_jpg = out_stem.with_suffix(".frame.jpg")
        try:
            tmp_mp4.write_bytes(mp4_bytes)
            frame_bytes: bytes | None = None

            # 方式 A: 若系统安装了 ffmpeg，优先用 ffmpeg 截取第 0.5 秒或首帧
            ffmpeg_bin = shutil.which("ffmpeg")
            if ffmpeg_bin:
                import subprocess
                for seek_t in ("00:00:00.500", "00:00:00.000"):
                    subprocess.run(
                        [
                            ffmpeg_bin,
                            "-y",
                            "-ss",
                            seek_t,
                            "-i",
                            str(tmp_mp4),
                            "-frames:v",
                            "1",
                            "-q:v",
                            "2",
                            str(tmp_jpg),
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=8,
                    )
                    if tmp_jpg.exists() and tmp_jpg.stat().st_size > 128:
                        frame_bytes = tmp_jpg.read_bytes()
                        break

            # 方式 B: 若环境装有 opencv-python (cv2)，使用 VideoCapture 抽帧
            if not frame_bytes:
                try:
                    import cv2  # type: ignore
                    cap = cv2.VideoCapture(str(tmp_mp4))
                    ok, frame = cap.read()
                    cap.release()
                    if ok and frame is not None:
                        ok_enc, buf = cv2.imencode(".jpg", frame)
                        if ok_enc:
                            frame_bytes = bytes(buf)
                except Exception:
                    pass

            if frame_bytes:
                return TwitterRssPlugin._normalize_image_bytes_sync(frame_bytes, out_stem)
        except Exception:
            pass
        finally:
            tmp_mp4.unlink(missing_ok=True)
            tmp_jpg.unlink(missing_ok=True)
        return None

    async def _download_video_snapshot_cached(
        self, video_url: str
    ) -> tuple[str | None, str | None]:
        """从 .mp4 视频 URL 抓取前 3MB 数据并提取视频帧快照图片"""
        if not video_url:
            return None, None
        if not self.http_client or self.http_client.is_closed:
            await self._init_http_client()

        url_hash = hashlib.md5(f"vid_snap::{video_url}".encode("utf-8")).hexdigest()
        out_stem = self.image_cache_dir / url_hash
        existing = [
            p
            for p in self.image_cache_dir.glob(f"{url_hash}.*")
            if p.suffix.lower() in (".jpg", ".jpeg", ".png")
        ]
        if existing:
            local_path = existing[0]
            data_uri = await asyncio.to_thread(self._file_to_data_uri, local_path)
            return str(local_path), data_uri

        try:
            # 仅请求前 3MB 字节即可包含 MP4 moov + 首帧关键帧，避免下载整个大视频
            resp = await self._http_get_with_recovery(
                video_url, headers={"Range": "bytes=0-3145728"}
            )
            if resp.status_code not in (200, 206):
                return None, None
            norm_res = await asyncio.to_thread(
                self._extract_frame_from_mp4_bytes_sync, resp.content, out_stem
            )
            if norm_res:
                return str(norm_res[0]), norm_res[1]
        except Exception as e:
            logger.debug(f"[TwitterRSS] 视频流抽帧回退跳过 ({video_url}): {e}")
        return None, None

    async def _download_video_cached(self, video_url: str) -> str | None:
        """Stream complete video files; transient failures remain retryable."""
        if not video_url:
            return None
        if not hasattr(self, "_video_download_slots"):
            self._video_download_slots = asyncio.Semaphore(2)
            self._video_download_locks = {}
        url_hash = hashlib.md5(f"video::{video_url}".encode("utf-8")).hexdigest()
        lock = self._video_download_locks.setdefault(url_hash, asyncio.Lock())
        async with lock, self._video_download_slots:
            out_path = self.image_cache_dir / f"{url_hash}.mp4"
            max_bytes = max(1, int(self._get_setting("max_video_download_mb", 256) or 256)) * 1024 * 1024
            if out_path.exists() and 1024 < out_path.stat().st_size <= max_bytes:
                return str(out_path)
            temporary = out_path.with_suffix(".part")
            proxy = self._normalize_proxy_url(self._get_setting("http_proxy", ""))
            try:
                async with httpx.AsyncClient(proxy=proxy, follow_redirects=True,
                                             timeout=httpx.Timeout(60, connect=15)) as client:
                    async with asyncio.timeout(300):
                        async with client.stream("GET", video_url, headers={
                            "User-Agent": "Mozilla/5.0", "Referer": "https://x.com/",
                            "Accept-Encoding": "identity",
                        }) as response:
                            response.raise_for_status()
                            if response.status_code != 200:
                                raise RuntimeError(f"视频响应不完整: HTTP {response.status_code}")
                            expected = int(response.headers.get("content-length") or 0)
                            if expected > max_bytes:
                                logger.warning(f"[TwitterRSS] 视频超过下载上限 {max_bytes // (1024 * 1024)} MB，保留封面: {video_url}")
                                return None
                            size = 0
                            with temporary.open("wb") as output:
                                async for chunk in response.aiter_bytes(256 * 1024):
                                    size += len(chunk)
                                    if size > max_bytes:
                                        logger.warning(f"[TwitterRSS] 视频超过下载上限，保留封面: {video_url}")
                                        return None
                                    await asyncio.to_thread(output.write, chunk)
                            if size <= 1024 or (expected and size != expected):
                                raise RuntimeError(f"视频下载不完整: {size}/{expected} bytes")
                            with temporary.open("rb") as downloaded:
                                header = downloaded.read(32)
                            if b"ftyp" not in header:
                                raise RuntimeError("视频响应不是有效 MP4 文件")
                            temporary.replace(out_path)
                            logger.info(f"[TwitterRSS] 完整视频下载成功: {size / (1024 * 1024):.1f} MB")
                            return str(out_path)
            except Exception as exc:
                logger.warning(f"[TwitterRSS] 下载推文视频失败，将在下轮重试 ({video_url}): {type(exc).__name__}: {exc}")
                raise RuntimeError(f"视频下载失败，保留待处理状态: {type(exc).__name__}: {exc}") from exc
            finally:
                temporary.unlink(missing_ok=True)

    async def _download_image_cached(self, url: str) -> tuple[str | None, str | None]:
        if not url:
            return None, None
        if not self.http_client or self.http_client.is_closed:
            await self._init_http_client()

        # Twitter 原图优先；Nitter/RSSHub 等代理地址保持原样。
        fetch_url = self._prefer_original_image_url(url)
        # 原图常见为 WebP 时改为 JPG，便于 QQ 官方接口兼容。
        fetch_url = re.sub(r"([?&]format=)webp\b", r"\1jpg", fetch_url, flags=re.I)
        url_hash = hashlib.md5(fetch_url.encode("utf-8")).hexdigest()
        out_stem = self.image_cache_dir / url_hash

        existing = [
            p for p in self.image_cache_dir.glob(f"{url_hash}.*")
            if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".gif")
        ]
        if existing:
            local_path = existing[0]
            data_uri = await asyncio.to_thread(self._file_to_data_uri, local_path)
            return str(local_path), data_uri

        # 若旧缓存中存在 .webp 文件，自动转换升级为 .jpg 并删除旧 .webp
        old_webp = self.image_cache_dir / f"{url_hash}.webp"
        if old_webp.exists():
            try:
                raw_b = await asyncio.to_thread(old_webp.read_bytes)
                norm_res = await asyncio.to_thread(self._normalize_image_bytes_sync, raw_b, out_stem)
                old_webp.unlink(missing_ok=True)
                if norm_res:
                    return str(norm_res[0]), norm_res[1]
            except Exception:
                pass

        try:
            resp = await self._http_get_with_recovery(fetch_url)
            resp.raise_for_status()
            content_bytes = resp.content
            norm_res = await asyncio.to_thread(
                self._save_original_image_bytes_sync, content_bytes, out_stem
            )
            if not norm_res:
                norm_res = await asyncio.to_thread(
                    self._normalize_image_bytes_sync, content_bytes, out_stem
                )
            if not norm_res:
                logger.warning(f"[TwitterRSS] 忽略不支持或损坏的媒体文件 ({url})")
                return None, None
            return str(norm_res[0]), norm_res[1]
        except Exception as e:
            logger.warning(f"[TwitterRSS] 下载推文图片失败 ({url}): {type(e).__name__}: {e}")
            return None, None

    @staticmethod
    def _file_to_data_uri(path: pathlib.Path) -> str:
        mime, _ = mimetypes.guess_type(str(path))
        mime = mime or "image/jpeg"
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{b64}"

    @staticmethod
    def _parse_switch_mode(val: Any) -> str | None:
        """
        解析四态开关配置：
        - '直接推送' / 'direct' -> 'direct' (不经AI判断内容直接推送)
        - '推送' / True -> 'push' (允许推送，经过群AI筛选)
        - '不推送' / False -> 'skip' (直接跳过不推送)
        - '默认' / None / '' -> None (跟随全局默认设置)
        """
        if val is None:
            return None
        if isinstance(val, bool):
            return "push" if val else "skip"
        s = str(val).strip().lower()
        if not s or s in ("默认", "默认(跟随全局)", "跟随全局", "default", "inherit", "auto", "reset"):
            return None
        if s in ("直接推送", "直推", "免审", "免ai", "直接", "direct", "force", "bypass"):
            return "direct"
        if s in ("推送", "开启", "开", "是", "允许", "true", "on", "yes", "1", "push"):
            return "push"
        if s in ("不推送", "跳过", "关闭", "关", "否", "禁止", "false", "off", "no", "0", "skip"):
            return "skip"
        return None

    @classmethod
    def _parse_tri_state(cls, val: Any) -> bool | None:
        mode = cls._parse_switch_mode(val)
        if mode is None:
            return None
        return mode in ("push", "direct")

    def _get_global_type_defaults(self, group_rule: dict[str, Any] | None = None) -> dict[str, bool]:
        """
        获取全局默认的 4 类推文推送开关：
        - retweet (转推): 默认由 default_push_retweet 或 (not skip_retweets) 决定
        - reply (回复): 默认由 default_push_reply 或 (not skip_replies) 决定
        - text (纯文字): 默认由 default_push_text 决定（默认 True）
        - image (图片): 默认由 default_push_image 决定（默认 True）
        """
        if self._get_setting("default_push_retweet") is not None:
            def_rt = bool(self._get_setting("default_push_retweet", False))
        else:
            skip_rt = bool(
                group_rule.get("skip_retweets", self._get_setting("skip_retweets", True))
                if isinstance(group_rule, dict) and "skip_retweets" in group_rule
                else self._get_setting("skip_retweets", True)
            )
            def_rt = not skip_rt

        def_qrt = not bool(self._get_setting("skip_quote_retweets", True))

        if self._get_setting("default_push_reply") is not None:
            def_rep = bool(self._get_setting("default_push_reply", False))
        else:
            def_rep = not bool(self._get_setting("skip_replies", True))

        def_text = bool(self._get_setting("default_push_text", True))
        def_image = bool(self._get_setting("default_push_image", True))

        return {
            "retweet": def_rt,
            "quote_retweet": def_qrt,
            "reply": def_rep,
            "text": def_text,
            "image": def_image,
        }

    def _get_account_type_policy(
        self, account: str, group_rule: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """
        获取指定订阅账号在当前群聊下的 5 类推文（转推/引用转推/回复/纯文字/图片）推送策略：
        - policy[k]: bool (是否允许进入推送流程)
        - policy['modes'][k]: 'push' | 'direct' | 'skip' ('direct' 表示不经过 AI 判断内容直接推送)
        - policy['sources'][k]: '单独设置' | '全局默认'
        """
        defaults = self._get_global_type_defaults(group_rule)
        modes: dict[str, str] = {
            k: ("push" if defaults[k] else "skip")
            for k in ("retweet", "quote_retweet", "reply", "text", "image")
        }
        sources: dict[str, str] = {
            "retweet": "全局默认",
            "quote_retweet": "全局默认",
            "reply": "全局默认",
            "text": "全局默认",
            "image": "全局默认",
        }

        acct_clean = self._extract_clean_handle(account)
        acct_lower = acct_clean.lower()
        if acct_lower and isinstance(group_rule, dict):
            key_map = {
                "retweet": "push_retweet",
                "quote_retweet": "push_quote_retweet",
                "reply": "push_reply",
                "text": "push_text",
                "image": "push_image",
            }
            # 1. 先读取本群持久化的多账号独立开关字典 account_type_overrides
            overrides_map = group_rule.get("account_type_overrides")
            if isinstance(overrides_map, dict):
                acct_ov = overrides_map.get(acct_lower)
                if isinstance(acct_ov, dict):
                    for k_short in ("retweet", "quote_retweet", "reply", "text", "image"):
                        pm = self._parse_switch_mode(acct_ov.get(k_short))
                        if pm is not None:
                            modes[k_short] = pm
                            sources[k_short] = "单独设置"

            # 2. 读取本群配置卡片内的子类 account_switches (支持每个账号独立子面板 sw[acct] 及旧式顶层字段)
            sw = self._account_switch_panels(group_rule.get("account_switches"))
            if isinstance(sw, dict):
                sw_acct = self._extract_clean_handle(sw.get("account")).lower()
                if sw_acct == acct_lower:
                    for k_short, k_cfg in key_map.items():
                        pm = self._parse_switch_mode(sw.get(k_cfg))
                        if pm is not None:
                            modes[k_short] = pm
                            sources[k_short] = "单独设置"
                for sub_k, sub_v in sw.items():
                    if isinstance(sub_v, dict) and self._extract_clean_handle(sub_k).lower() == acct_lower:
                        for k_short, k_cfg in key_map.items():
                            pm = self._parse_switch_mode(sub_v.get(k_cfg))
                            if pm is not None:
                                modes[k_short] = pm
                                sources[k_short] = "单独设置"

        return {
            "retweet": modes["retweet"] != "skip",
            "quote_retweet": modes["quote_retweet"] != "skip",
            "reply": modes["reply"] != "skip",
            "text": modes["text"] != "skip",
            "image": modes["image"] != "skip",
            "modes": modes,
            "sources": sources,
        }

    def _is_direct_push_tweet(
        self, tweet: dict[str, Any], group_rule: dict[str, Any] | None = None
    ) -> bool:
        """判断该推文是否命中了当前账号的【直接推送（不经 AI 判断内容直接推送）】选项"""
        acct = str(
            (f"#{tweet['subscription_hashtag']}" if tweet.get("subscription_hashtag") else "")
            or tweet.get("retweeter_username")
            or tweet.get("username")
            or ""
        ).strip()
        policy = self._get_account_type_policy(acct, group_rule)
        modes = policy.get("modes", {})

        text = str(tweet.get("text") or "").strip()
        is_quote = bool(tweet.get("is_quote"))
        is_rt = bool(
            tweet.get("is_retweet")
            or re.match(r"^(?:RT|R\s+to|Retweet)\s+@", text, flags=re.I)
        )
        is_rep = bool(
            tweet.get("is_reply")
            or re.match(r"^(?:Re\s+@|@)", text, flags=re.I)
        )
        has_images = (
            bool(tweet.get("images"))
            or bool(tweet.get("local_images"))
            or bool(tweet.get("has_video"))
            or bool(tweet.get("video_urls"))
        )
        if not has_images and isinstance(tweet.get("quote_info"), dict):
            has_images = bool(tweet["quote_info"].get("display_images"))

        if is_quote and modes.get("quote_retweet") == "direct":
            return True
        if is_rt and modes.get("retweet") == "direct":
            return True
        if is_rep and modes.get("reply") == "direct":
            return True
        if has_images and modes.get("image") == "direct":
            return True
        if not has_images and modes.get("text") == "direct":
            return True
        return False

    def _should_skip_tweet(
        self,
        tweet: dict[str, Any],
        group_rule: dict[str, Any] | None = None,
        media_prepared: bool = False,
    ) -> bool:
        """
        根据订阅账号的独立四类推文开关（未单独配置则跟随全局默认）判断是否跳过该推文：
        支持控制：转贴 (retweet)、回复 (reply)、纯文字 (text)、图片 (image)
        """
        acct = str(
            (f"#{tweet['subscription_hashtag']}" if tweet.get("subscription_hashtag") else "")
            or tweet.get("retweeter_username")
            or tweet.get("username")
            or ""
        ).strip().lstrip("@")
        policy = self._get_account_type_policy(acct, group_rule)

        text = str(tweet.get("text") or "").strip()
        is_quote = bool(tweet.get("is_quote"))
        is_rt = bool(
            tweet.get("is_retweet")
            or re.match(r"^(?:RT|R\s+to|Retweet)\s+@", text, flags=re.I)
        )
        is_rep = bool(
            tweet.get("is_reply")
            or re.match(r"^(?:Re\s+@|@)", text, flags=re.I)
        )

        # 1. 引用转推与转推开关分别判断
        if is_quote and not policy["quote_retweet"]:
            return True
        if is_rt and not policy["retweet"]:
            return True

        # 2. 回复 (Reply) 开关判断
        if is_rep and not policy["reply"]:
            return True

        # 3. 图片 (Image) 与 纯文字 (Text) 开关判断
        has_images = (
            bool(tweet.get("images"))
            or bool(tweet.get("local_images"))
            or bool(tweet.get("has_video"))
            or bool(tweet.get("video_urls"))
        )
        if not has_images and isinstance(tweet.get("quote_info"), dict):
            has_images = bool(tweet["quote_info"].get("display_images"))
        if not has_images and isinstance(tweet.get("quote_data"), dict):
            qd_media = tweet["quote_data"].get("media")
            if isinstance(qd_media, dict) and (qd_media.get("photos") or qd_media.get("all")):
                has_images = True

        # 若是尚未拉取原推详情的转推（且该账号允许推送转推），留到 _prepare_tweet_media 展开原推后再判断是否有图
        if is_rt and not media_prepared and not has_images and tweet.get("rt_status_id"):
            return False

        if has_images:
            if not policy["image"]:
                return True
        else:
            if not policy["text"]:
                return True

        return False

    async def _fetch_video_details_from_feed(self, username: str, status_id: str) -> dict[str, Any]:
        """Recover a missing video URL from an exact status in an alternate RSS."""
        for host in ("fxtwitter.com", "fixupx.com"):
            url = f"https://{host}/{username}/feed.xml"
            try:
                response = await self._fetch_feed_response(url)
                response.raise_for_status()
                tweets = await asyncio.to_thread(self._parse_rss_xml, response.text, username)
                for candidate in tweets:
                    if self._tweet_identity(candidate) == status_id and candidate.get("video_urls"):
                        logger.info(f"[TwitterRSS] 已从 {host} 补全视频推文 {status_id} 的视频地址")
                        return candidate
            except Exception as exc:
                logger.debug(f"[TwitterRSS] 视频推文 {status_id} 的 RSS 补全失败 ({host}): {exc}")
        return {}

    async def _prepare_tweet_media(self, tweet: dict[str, Any]) -> dict[str, Any]:
        """
        预下载推文真实头像、配图并拆分正文与标签，同时处理：
        1. 通过 _fetch_user_profile_cached 获取订阅画师本人的真实头像与昵称（绝不混用转推对象头像）
        2. 若为未跳过的转推 (is_retweet)，拉取被转推原帖信息并组装转推横幅数据
        3. 若为引用转发 (is_quote)，拉取被引用原帖信息并组装嵌套引用卡片 (quote_info)
        """
        if "_media_prepared" in tweet:
            return tweet

        prepared = dict(tweet)
        sub_username = str(prepared.get("username") or "").strip().lstrip("@")

        # 1. 权威获取订阅画师本人的真实头像与昵称
        sub_prof = await self._fetch_user_profile_cached(sub_username)
        if sub_prof.get("author_name"):
            prepared["author_name"] = sub_prof["author_name"]
        if sub_prof.get("avatar_url"):
            prepared["avatar_url"] = sub_prof["avatar_url"]

        sub_avatar_src = ""
        if prepared.get("avatar_url"):
            _, sub_b64 = await self._download_image_cached(prepared["avatar_url"])
            sub_avatar_src = sub_b64 or prepared["avatar_url"]

        # 2. 若是转推 (is_retweet=True，且用户关闭了 skip_retweets 选择渲染转推)
        if prepared.get("is_retweet"):
            prepared["retweeter_username"] = sub_username
            prepared["retweeter_name"] = prepared.get("author_name") or sub_username
            prepared["retweeter_avatar_src"] = sub_avatar_src

            rt_user = str(prepared.get("rt_username") or "").strip().lstrip("@")
            rt_sid = str(prepared.get("rt_status_id") or "").strip()
            if rt_user and rt_sid:
                rt_detail = await self._fetch_single_status_cached(rt_user, rt_sid)
                if rt_detail:
                    prepared["external_links"] = list(dict.fromkeys(
                        prepared.get("external_links", []) + self._tweet_external_links(rt_detail)
                    ))
                    prepared["username"] = rt_detail["username"]
                    prepared["author_name"] = rt_detail["author_name"]
                    prepared["avatar_url"] = rt_detail["avatar_url"]
                    if rt_detail.get("text"):
                        prepared["text"] = rt_detail["text"]
                    if rt_detail.get("images"):
                        prepared["images"] = rt_detail["images"]
                    if rt_detail.get("video_urls"):
                        prepared["video_urls"] = rt_detail["video_urls"]
                        prepared["has_video"] = True
            elif rt_user:
                rt_prof = await self._fetch_user_profile_cached(rt_user)
                prepared["username"] = rt_user
                prepared["author_name"] = rt_prof.get("author_name") or rt_user
                prepared["avatar_url"] = rt_prof.get("avatar_url") or ""

        # 3. 下载当前主展示作者的头像
        avatar_data_uri = sub_avatar_src
        if prepared.get("username", "").lower() != sub_username.lower():
            avatar_data_uri = ""
            if prepared.get("avatar_url"):
                _, b64_rt = await self._download_image_cached(prepared["avatar_url"])
                avatar_data_uri = b64_rt or prepared["avatar_url"]

        # 4. 若是引用推文 (is_quote=True)，组装嵌套引用框 quote_info
        quote_info: dict[str, Any] | None = None
        if prepared.get("is_quote"):
            q_user = str(prepared.get("quote_username") or "").strip().lstrip("@")
            q_sid = str(prepared.get("quote_status_id") or "").strip()
            q_detail: dict[str, Any] = {}
            if q_user and q_sid:
                q_detail = await self._fetch_single_status_cached(q_user, q_sid)
            if not q_detail and isinstance(prepared.get("quote_data"), dict):
                qd = prepared["quote_data"]
                qa = qd.get("author") or qd.get("user") or {}
                q_imgs: list[str] = []
                if qd.get("media"):
                    q_imgs, _, _ = self._extract_media_from_fx_dict(qd.get("media"))
                q_detail = {
                    "username": str(qa.get("screen_name") or q_user or "x").strip(),
                    "author_name": str(qa.get("name") or qa.get("screen_name") or q_user or "X").strip(),
                    "avatar_url": str(qa.get("avatar_url") or qa.get("profile_image_url_https") or "").strip(),
                    "text": str(qd.get("text") or qd.get("full_text") or "").strip(),
                    "images": q_imgs,
                    "external_links": self._tweet_external_links(qd),
                }
            if not q_detail:
                raise RuntimeError(f"引用推文 {q_user}/{q_sid} 详情获取失败，保留到下一轮重试")
            if q_detail:
                q_body, q_tags = self._split_tweet_body_and_tags(q_detail.get("text", ""))
                q_avatar_src = ""
                if q_detail.get("avatar_url"):
                    _, qb64 = await self._download_image_cached(q_detail["avatar_url"])
                    q_avatar_src = qb64 or q_detail["avatar_url"]
                q_disp_imgs: list[str] = []
                for q_img_url in q_detail.get("images", []):
                    _, q_img_b64 = await self._download_image_cached(q_img_url)
                    q_disp_imgs.append(q_img_b64 or q_img_url)
                q_aname = q_detail.get("author_name") or q_detail.get("username") or "X"
                quote_info = {
                    "username": q_detail.get("username", ""),
                    "author_name": q_aname,
                    "author_initial": q_aname[:1].upper(),
                    "avatar_src": q_avatar_src,
                    "orig_body": q_body,
                    "external_links": self._tweet_external_links(q_detail),
                    "orig_tags": q_tags,
                    "display_images": q_disp_imgs,
                }

        orig_body, orig_tags = self._split_tweet_body_and_tags(prepared.get("text", ""))

        # 5. 若推文包含视频 (has_video / video_urls)，或 RSS 仅给出了视频而缺少快照图片 URL：
        #    优先通过 api.fxtwitter.com 单帖详情接口拉取官方高清视频封面快照 (thumbnail_url)！
        if (prepared.get("has_video") or prepared.get("video_urls")) and (
            not prepared.get("images") or not prepared.get("video_urls")
        ):
            sid = ""
            m_link = _STATUS_URL_RE.search(str(prepared.get("link") or ""))
            if m_link:
                sid = m_link.group(2)
            elif str(prepared.get("id") or "").isdigit():
                sid = str(prepared["id"])
            target_u = str(prepared.get("username") or sub_username).strip().lstrip("@")
            if target_u and sid:
                st_detail = await self._fetch_single_status_cached(target_u, sid)
                if not st_detail.get("video_urls"):
                    feed_detail = await self._fetch_video_details_from_feed(target_u, sid)
                    if feed_detail:
                        st_detail = feed_detail
                if st_detail.get("video_urls"):
                    prepared["video_urls"] = list(st_detail["video_urls"])
                    prepared["has_video"] = True
                if st_detail.get("images"):
                    prepared["images"] = list(st_detail["images"])
                    prepared["has_video"] = True
                    logger.info(
                        f"[TwitterRSS] 已为视频推文 {sid} (@{target_u}) 获取官方视频快照封面: {prepared['images'][0]}"
                    )

        local_image_paths: list[str] = []
        local_video_paths: list[str] = []
        display_image_srcs: list[str] = []
        for img_url in prepared.get("images", []):
            if str(img_url).lower().endswith((".mp4", ".m3u8")) or "video.twimg.com" in str(img_url).lower():
                local_path, data_uri = await self._download_video_snapshot_cached(img_url)
            else:
                local_path, data_uri = await self._download_image_cached(img_url)
            if local_path:
                local_image_paths.append(local_path)
            if data_uri:
                display_image_srcs.append(data_uri)

        # 若仍无快照且有 .mp4 视频链接，尝试本地抽帧提取视频快照
        if not local_image_paths and prepared.get("video_urls"):
            for v_url in prepared.get("video_urls", [])[:2]:
                local_path, data_uri = await self._download_video_snapshot_cached(v_url)
                if local_path:
                    local_image_paths.append(local_path)
                if data_uri:
                    display_image_srcs.append(data_uri)

        if prepared.get("has_video") and not prepared.get("video_urls"):
            raise RuntimeError("视频推文缺少视频直链，保留待处理状态，下轮重试")
        # 视频封面用于卡片与视觉筛选，完整视频单独缓存后以 Video 组件发送。
        for video_url in prepared.get("video_urls", [])[:4]:
            video_path = await self._download_video_cached(video_url)
            if video_path and video_path not in local_video_paths:
                local_video_paths.append(video_path)

        # 若引用推文自身带图而外层推文无图，也将引用推文的图片纳入原图发送与视觉评估列表
        if not local_image_paths and quote_info and q_detail.get("images"):
            for img_url in q_detail["images"]:
                local_path, _ = await self._download_image_cached(img_url)
                if local_path:
                    local_image_paths.append(local_path)

        prepared["orig_body"] = orig_body
        prepared["orig_tags"] = orig_tags
        prepared["avatar_src"] = avatar_data_uri
        prepared["local_images"] = local_image_paths
        prepared["local_videos"] = local_video_paths
        prepared["display_images"] = display_image_srcs
        prepared["quote_info"] = quote_info
        prepared["translated_body"] = ""
        prepared["translated_tags"] = []
        prepared["_media_prepared"] = True
        return prepared
