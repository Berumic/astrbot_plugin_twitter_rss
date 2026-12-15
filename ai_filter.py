"""AiFilterMixin."""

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


class AiFilterMixin:
    async def _call_llm(
        self,
        prompt: str,
        system_prompt: str = "",
        provider_id: str = "",
        image_urls: list[str] | None = None,
    ) -> str:
        """按照用户在配置面板中手动选择的提供商调用 AstrBot 大模型 / 视觉模型"""
        prov = None
        if provider_id:
            try:
                prov = self.context.get_provider_by_id(provider_id)
            except Exception as e:
                logger.warning(f"[TwitterRSS] 获取手动选择的模型提供商 {provider_id} 失败: {e}")

        if prov is None:
            try:
                prov = self.context.get_using_provider()
            except Exception:
                all_provs = self.context.get_all_providers()
                if all_provs:
                    prov = all_provs[0]

        if prov is not None and hasattr(prov, "text_chat"):
            kwargs: dict[str, Any] = {
                "prompt": prompt,
                "system_prompt": system_prompt,
            }
            if image_urls:
                kwargs["image_urls"] = image_urls
            resp = await prov.text_chat(**kwargs)
            return (resp.completion_text or "").strip()

        if hasattr(self.context, "llm_generate"):
            target_id = provider_id
            if not target_id and prov is not None and hasattr(prov, "meta"):
                target_id = prov.meta().id
            resp = await self.context.llm_generate(
                chat_provider_id=target_id,
                prompt=f"{system_prompt}\n\n{prompt}" if system_prompt else prompt,
            )
            return (resp.completion_text or "").strip()

        raise RuntimeError("未找到可用的 AstrBot 大语言模型提供商，请在 WebUI 中配置并选择模型提供商。")

    @staticmethod
    def _extract_json_dict(raw_text: str) -> dict[str, Any]:
        if not raw_text:
            return {}
        cleaned = re.sub(r"^```(?:json)?\s*", "", raw_text.strip(), flags=re.I)
        cleaned = re.sub(r"\s*```$", "", cleaned)
        try:
            return json.loads(cleaned)
        except Exception:
            pass
        match = re.search(r"\{[\s\S]*\}", raw_text)
        if match:
            try:
                return json.loads(match.group(0))
            except Exception:
                pass
        return {}

    @staticmethod
    def _normalize_translated_tags(raw_tags: Any) -> list[str]:
        if isinstance(raw_tags, str):
            parts = re.findall(r"[#＃][^\s#＃]+", raw_tags) or raw_tags.split()
        elif isinstance(raw_tags, list):
            parts = [str(x).strip() for x in raw_tags if str(x).strip()]
        else:
            parts = []

        normalized: list[str] = []
        for p in parts:
            clean_p = p.strip().lstrip("#＃")
            if clean_p:
                tag_str = f"#{clean_p}"
                if tag_str not in normalized:
                    normalized.append(tag_str)
        return normalized

    async def _evaluate_vision_for_group(
        self, prepared_tweet: dict[str, Any], group_rule: dict[str, Any]
    ) -> dict[str, Any]:
        """
        根据指定群聊的独立标签规则调用视觉模型：
        - must_include_image_tags：必须全部命中
        - any_include_image_tags：只需匹配到任意一条即通过
        - exclude_image_tags：命中任意一条即拦截
        同时返回推文的正文直译 (translated_body) 与标签翻译 (translated_tags)。
        """
        must_tags = self._clean_str_list(group_rule.get("must_include_image_tags", []))
        any_tags = self._clean_str_list(group_rule.get("any_include_image_tags", []))
        exclude_tags = self._clean_str_list(group_rule.get("exclude_image_tags", []))

        vision_provider_id = str(
            self._get_setting("vision_provider_id", "")
            or self._get_setting("text_provider_id", "")
            or ""
        ).strip()

        orig_body = prepared_tweet.get("orig_body", "")
        orig_tags = prepared_tweet.get("orig_tags", [])
        local_imgs = prepared_tweet.get("local_images", [])

        system_prompt = self._get_ai_prompt("vision_system_prompt")
        prompt = (
            f"1. 要求检查的【必须包含标签】列表: {json.dumps(must_tags, ensure_ascii=False)}\n"
            f"2. 要求检查的【其他任意标签】列表: {json.dumps(any_tags, ensure_ascii=False)}\n"
            f"3. 要求检查的【禁止包含(排除)标签】列表: {json.dumps(exclude_tags, ensure_ascii=False)}\n"
            f"4. 原推文正文 (不含标签): {json.dumps(orig_body, ensure_ascii=False)}\n"
            f"5. 原推文标签列表: {json.dumps(orig_tags, ensure_ascii=False)}\n\n"
            f"{self._get_ai_prompt('vision_filter_instructions')}\n\n"
            '请严格按以下 JSON 格式返回：\n'
            '{\n'
            '  "matched_must_tags": [],\n'
            '  "matched_any_tags": [],\n'
            '  "matched_exclude_tags": [],\n'
            '  "translated_body": "",\n'
            '  "translated_tags": []\n'
            '}'
        )

        try:
            raw_resp = await self._call_llm(
                prompt=prompt,
                system_prompt=system_prompt,
                provider_id=vision_provider_id,
                image_urls=local_imgs[:4],
            )
            data = self._extract_json_dict(raw_resp)
        except Exception as e:
            logger.error(f"[TwitterRSS] 调用视觉模型识别图片标签失败: {e}")
            return {
                "passed": False,
                "translated_body": "",
                "translated_tags": [],
                "reason": f"视觉模型调用失败: {e}",
            }

        matched_must = self._clean_str_list(data.get("matched_must_tags"))
        matched_any = self._clean_str_list(data.get("matched_any_tags"))
        matched_exc = self._clean_str_list(data.get("matched_exclude_tags"))
        hit_must = [t for t in must_tags if t.lower() in {m.lower() for m in matched_must}]
        hit_any = [t for t in any_tags if t.lower() in {m.lower() for m in matched_any}]
        hit_exc = [t for t in exclude_tags if t.lower() in {m.lower() for m in matched_exc}]
        missing_must = [t for t in must_tags if t not in hit_must]

        # 如果原推文没有正文，强制省略正文翻译
        translated_body = (
            str(data.get("translated_body") or "").strip() if orig_body else ""
        )
        translated_tags = self._normalize_translated_tags(data.get("translated_tags"))

        # Report all failed conditions together so partial matches remain visible.
        reasons = []
        if hit_exc:
            reasons.append(f"图片包含排除标签: {', '.join(hit_exc)}")
        if missing_must:
            reasons.append(f"图片未命中必须包含标签: {', '.join(missing_must)}")
        if any_tags and not hit_any:
            reasons.append(f"图片未匹配到任何一条任意标签 ({', '.join(any_tags)})")

        return {
            "passed": not reasons,
            "translated_body": translated_body,
            "translated_tags": translated_tags,
            "reason": "；".join(reasons) if reasons else "通过视觉标签过滤",
            "matched_must_tags": hit_must,
            "matched_any_tags": hit_any,
            "matched_exclude_tags": hit_exc,
            "missing_must_tags": missing_must,
        }

    async def _evaluate_text_for_group(
        self, prepared_tweet: dict[str, Any], group_rule: dict[str, Any]
    ) -> dict[str, Any]:
        """根据指定群聊的文本筛选标准评估推文并翻译正文与标签"""
        text_provider_id = str(self._get_setting("text_provider_id", "") or "").strip()
        custom_criteria = str(
            group_rule.get("text_filter_prompt")
            or "请判断该推文是否具有推送价值。"
        ).strip()

        orig_body = prepared_tweet.get("orig_body", "")
        orig_tags = prepared_tweet.get("orig_tags", [])

        system_prompt = self._get_ai_prompt("text_system_prompt")
        prompt = (
            f"【本群筛选标准】\n{custom_criteria}\n\n"
            f"【待评估推文】\n"
            f"作者: {prepared_tweet['author_name']} (@{prepared_tweet['username']})\n"
            f"原推文正文 (不含标签): {json.dumps(orig_body, ensure_ascii=False)}\n"
            f"原推文标签列表: {json.dumps(orig_tags, ensure_ascii=False)}\n\n"
            f"{self._get_ai_prompt('text_filter_instructions')}\n\n"
            '请严格返回如下 JSON 格式：\n'
            '{\n'
            '  "worth_pushing": true,\n'
            '  "translated_body": "若原推文正文非空，直接输出正文的纯中文译文（人名保留原文，严禁添加疑似/解释说明）；若原推文正文为空，必须输出空字符串 """,\n'
            '  "translated_tags": ["#标签译文1(人名保留原文)", "#标签译文2"],\n'
            '  "reason": "简短原因"\n'
            '}'
        )

        try:
            raw_resp = await self._call_llm(
                prompt=prompt,
                system_prompt=system_prompt,
                provider_id=text_provider_id,
            )
            data = self._extract_json_dict(raw_resp)
            worth = bool(data.get("worth_pushing", True))
            translated_body = (
                str(data.get("translated_body") or "").strip() if orig_body else ""
            )
            translated_tags = self._normalize_translated_tags(data.get("translated_tags"))
            return {
                "worth_pushing": worth,
                "translated_body": translated_body,
                "translated_tags": translated_tags,
                "reason": str(data.get("reason") or "").strip(),
            }
        except Exception as e:
            logger.error(f"[TwitterRSS] 调用文本模型评估推文失败: {e}")
            return {
                "worth_pushing": True,
                "translated_body": "",
                "translated_tags": [],
                "reason": "模型调用异常，默认放行",
            }

    async def _translate_only_without_filter(
        self, prepared_tweet: dict[str, Any]
    ) -> dict[str, str | list[str]]:
        """用于【直接推送】模式：不做任何 AI 价值/标签淘汰判断，仅对非空正文和标签进行中文直译"""
        orig_body = str(prepared_tweet.get("orig_body") or "").strip()
        orig_tags = prepared_tweet.get("orig_tags") or []
        if not orig_body and not orig_tags:
            return {"translated_body": "", "translated_tags": []}

        text_provider_id = str(self._get_setting("text_provider_id", "") or "").strip()
        system_prompt = "你是一个专业的推文直译助手。请直接将推文正文与标签翻译为中文，严格返回 JSON 对象。"
        prompt = (
            f"原推文正文: {json.dumps(orig_body, ensure_ascii=False)}\n"
            f"原推文标签列表: {json.dumps(orig_tags, ensure_ascii=False)}\n\n"
            "【要求】遇到人名（如画师、歌手、VTuber、创作者昵称、角色名）请尽量保留原文不翻译。\n"
            "请严格返回如下 JSON 格式：\n"
            "{\n"
            '  "translated_body": "若原推文正文非空，输出纯中文译文；若原推文正文为空，输出 \"\"",\n'
            '  "translated_tags": ["#标签译文1", "#标签译文2"]\n'
            "}"
        )
        try:
            raw_resp = await self._call_llm(
                prompt=prompt, system_prompt=system_prompt, provider_id=text_provider_id
            )
            data = self._extract_json_dict(raw_resp)
            return {
                "translated_body": str(data.get("translated_body") or "").strip() if orig_body else "",
                "translated_tags": self._normalize_translated_tags(data.get("translated_tags")),
            }
        except Exception as e:
            logger.debug(f"[TwitterRSS] 直接推送模式翻译跳过: {e}")
            return {"translated_body": "", "translated_tags": []}

    async def evaluate_tweet_for_group(
        self, prepared_tweet: dict[str, Any], group_rule: dict[str, Any]
    ) -> tuple[bool, dict[str, Any]]:
        """针对单个群聊的独立规则评估推文是否值得推送"""
        if self._should_skip_tweet(prepared_tweet, group_rule, media_prepared=True):
            logger.info(
                f"[TwitterRSS] 推文 {prepared_tweet.get('id')} (@{prepared_tweet.get('username')}) 命中推文类型过滤开关（转推/引用转推/回复/纯文字/图片），已按配置自动跳过。"
            )
            return False, prepared_tweet

        enriched = dict(prepared_tweet)
        # Visual matches belong to this group's evaluation, not shared media.
        enriched.pop("vision_matched_tags", None)

        # 若该账号对应推文类型设置为【直接推送】，则不经过 AI 判断内容是否值得推送，直接翻译并放行！
        if self._is_direct_push_tweet(enriched, group_rule):
            logger.info(
                f"[TwitterRSS] 群[{group_rule.get('group_name')}] 推文 {enriched.get('id')} (@{enriched.get('username')}) 命中单账号【直接推送】开关，跳过 AI 过滤判断直接推送！"
            )
            tr = await self._translate_only_without_filter(enriched)
            if tr.get("translated_body") and enriched.get("orig_body"):
                enriched["translated_body"] = tr["translated_body"]
            if tr.get("translated_tags"):
                enriched["translated_tags"] = tr["translated_tags"]
            return True, enriched
        has_images = len(enriched.get("local_images", [])) > 0
        vision_enabled = bool(group_rule.get("enable_vision_tag_filter", True))
        text_ai_enabled = bool(group_rule.get("enable_text_ai_filter", True))
        bypass_text = bool(self._get_setting("image_tweet_bypass_text_filter", True))

        if has_images and vision_enabled:
            v_res = await self._evaluate_vision_for_group(enriched, group_rule)
            if v_res.get("translated_body") and enriched.get("orig_body"):
                enriched["translated_body"] = v_res["translated_body"]
            if v_res.get("translated_tags"):
                enriched["translated_tags"] = v_res["translated_tags"]

            if not v_res.get("passed", False):
                match_details = ""
                if "matched_must_tags" in v_res:
                    match_details = (
                        f" | 已命中必须标签: {'、'.join(v_res['matched_must_tags']) or '无'}"
                        f" | 已命中任意标签: {'、'.join(v_res.get('matched_any_tags', [])) or '无'}"
                        f" | 命中排除标签: {'、'.join(v_res.get('matched_exclude_tags', [])) or '无'}"
                    )
                logger.info(
                    f"[TwitterRSS] 群[{group_rule.get('group_name')}] 推文 {enriched['id']} (@{enriched['username']}) 未通过视觉筛选: {v_res.get('reason')}{match_details}"
                )
                return False, enriched

            enriched["vision_matched_tags"] = list(dict.fromkeys(
                v_res.get("matched_must_tags", []) + v_res.get("matched_any_tags", [])
            ))
            matched_label = "、".join(enriched["vision_matched_tags"]) or "未配置包含标签"
            logger.info(
                f"[TwitterRSS] 群[{group_rule.get('group_name')}] 推文 {enriched['id']} (@{enriched['username']}) 通过视觉标签筛选 | 命中标签: {matched_label}"
            )
            if bypass_text:
                return True, enriched

        if text_ai_enabled:
            t_res = await self._evaluate_text_for_group(enriched, group_rule)
            if t_res.get("translated_body") and enriched.get("orig_body"):
                enriched["translated_body"] = t_res["translated_body"]
            if t_res.get("translated_tags") and not enriched.get("translated_tags"):
                enriched["translated_tags"] = t_res["translated_tags"]

            if not t_res.get("worth_pushing", True):
                logger.info(
                    f"[TwitterRSS] 群[{group_rule.get('group_name')}] 推文 {enriched['id']} (@{enriched['username']}) 未通过文本筛选: {t_res.get('reason')}"
                )
                return False, enriched
            logger.info(
                f"[TwitterRSS] 群[{group_rule.get('group_name')}] 推文 {enriched['id']} (@{enriched['username']}) 通过文本价值筛选"
            )

        return True, enriched
