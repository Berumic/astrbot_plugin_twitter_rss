"""Plugin constants."""

from __future__ import annotations
import re

NITTER_HASHTAG_SEARCH_URLS = (
    "https://nitter.mie.foundation/search/rss?f=tweets&q={query}",
    "https://nitter.meowing.monster/search/rss?f=tweets&q={query}",
)

DEFAULT_HASHTAG_SEARCH_URLS = (
    "https://search.yahoo.co.jp/realtime/search?p={query}&ei=UTF-8",
    *NITTER_HASHTAG_SEARCH_URLS,
)

RETIRED_DEFAULT_HASHTAG_SEARCH_URLS = (
    "https://nitter.mie.foundation/search/rss?f=tweets&q={query}",
    "https://nitter.tiekoetter.com/search/rss?f=tweets&q={query}",
    "https://nitter.meowing.monster/search/rss?f=tweets&q={query}",
    "https://nitter.xitter.cc/search/rss?f=tweets&q={query}",
    "https://xnologin.com/search/rss?f=tweets&q={query}",
    "https://shi.meowing.de/search/rss?f=tweets&q={query}",
)

PREVIOUS_DEFAULT_HASHTAG_SEARCH_URLS = (
    "https://ruf.st/search/rss?f=tweets&q={query}",
    "https://nitter.mie.foundation/search/rss?f=tweets&q={query}",
)

LEGACY_HASHTAG_SEARCH_URL = "https://nitter.kareem.one/search/rss?f=tweets&q={query}"

LEGACY_HASHTAG_FALLBACK_URLS = [
    "https://nitter.meowing.monster/search/rss?f=tweets&q={query}",
    "https://nitter.pp.ua/search/rss?f=tweets&q={query}",
    "https://nitter.netbub.com/search/rss?f=tweets&q={query}",
]

FALLBACK_SOURCE_TEMPLATES = [
    "https://fxtwitter.com/{username}/feed.xml",
    "https://fixupx.com/{username}/feed.xml",
    "https://api.fxtwitter.com/2/profile/{username}/statuses",
    "https://rsshub.rssforever.com/twitter/user/{username}",
    "https://rsshub.pseudoyu.com/twitter/user/{username}",
    "https://hub.slarker.me/twitter/user/{username}",
    "https://nitter.poast.org/{username}/rss",
]

AI_PROMPT_DEFAULTS = {
    "vision_system_prompt": (
        '你是一个专业的图像标签识别与推文直译助手。请仔细观察图片并严格返回 JSON 对象，绝不要输出任何多余解释或分析。'
    ),
    "vision_filter_instructions": (
        '请完成以下任务：\n'
        '- 判断图片中命中了【必须包含标签】里的哪些标签，原样放入 matched_must_tags 数组。\n'
        '- 判断图片中命中了【其他任意标签】里的哪些标签，原样放入 matched_any_tags 数组。\n'
        '- 判断图片中命中了【禁止包含(排除)标签】里的哪些标签，原样放入 matched_exclude_tags 数组。\n'
        '- 若【原推文正文】非空，请将其直接翻译为自然流畅的中文放入 translated_body（只输出纯翻译译文，严禁添加“疑似…”、“画师…”、“意思是…”等任何解释说明；若原推文正文为空字符串，则 translated_body 必须为空字符串 ""）。\n'
        '- 【人名尽量不翻译】：翻译正文与标签时，遇到人名（包括画师名、歌手/唱见名、VTuber/虚拟主播名、创作者昵称、声优名、角色名，尤其是日文假名/英文名如 ちょこ、ななひら、桃寝ちのい、名取さな、somunia 等）请直接保留原文，严禁强行音译或意译成生硬的中文！\n'
        '- 若【原推文标签列表】非空，请将每个标签翻译为中文标签放入 translated_tags 数组（每个元素以 # 开头，涉及人名/专有创作者名的标签保留原文；若原推文无标签，则可结合画面补充 1~3 个核心中文 #标签 放入 translated_tags）。'
    ),
    "text_system_prompt": (
        '你是一个专业的推特资讯筛选与直译助手。请根据筛选标准评估推文是否值得推送，并提供正文与标签的直接中文翻译，严格返回 JSON 对象。'
    ),
    "text_filter_instructions": (
        '【翻译注意】遇到人名（如画师、歌手、VTuber、创作者昵称、角色名，尤其是日文假名/英文名如 ちょこ、ななひら、桃寝ちのい、名取さな 等）请尽量保留原文不翻译，不要强行音译或意译成生硬的中文。'
    ),
}

CONFIG_SECTIONS = {
    "global_push_config": ("全局推送配置", ["default_push_image", "default_push_text", "skip_replies", "skip_retweets", "skip_quote_retweets", "default_push_retweet", "default_push_reply", "send_original_images"]),
    "push_format_config": ("推送样式与链接", ["tweet_card_theme", "enable_japanese_furigana", "japanese_furigana_style", "include_external_links", "direct_link_force_push", "push_send_mode", "enable_merge_forward_over_3", "merge_forward_image_threshold", "merge_forward_uin"]),
    "ai_config": ("AI 模型与筛选", ["text_provider_id", "vision_provider_id", "image_tweet_bypass_text_filter", "vision_system_prompt", "vision_filter_instructions", "text_system_prompt", "text_filter_instructions"]),
    "fetch_config": ("抓取与并发配置", ["poll_interval_minutes", "fetch_concurrency", "processing_concurrency", "request_interval_seconds", "max_video_download_mb", "first_run_mark_seen", "test_push_tweet_count"]),
    "source_config": ("订阅源与网络配置", ["rss_base_url", "enable_multi_source_fallback", "hashtag_search_urls", "hashtag_search_url", "hashtag_search_fallback_urls", "http_proxy"]),
    "digest_config": ("每日简报配置", ["enable_daily_digest", "daily_digest_time", "daily_digest_max_items", "daily_digest_prompt"]),
}

MACARON_PALETTES: list[dict[str, str]] = [
    {
        "name": "sakura_blush",
        "card_rgb": "254, 228, 238",
        "card_soft_rgb": "252, 216, 230",
        "card_border": "#F9B8D4",
        "accent": "#D6336C",
        "accent_rgb": "214, 51, 108",
        "tag_bg": "rgba(214, 51, 108, 0.12)",
    },
    {
        "name": "mint_seafoam",
        "card_rgb": "220, 246, 236",
        "card_soft_rgb": "204, 240, 226",
        "card_border": "#8CE9C6",
        "accent": "#0D9488",
        "accent_rgb": "13, 148, 136",
        "tag_bg": "rgba(13, 148, 136, 0.12)",
    },
    {
        "name": "apricot_cream",
        "card_rgb": "254, 233, 212",
        "card_soft_rgb": "253, 222, 192",
        "card_border": "#FDBA8C",
        "accent": "#DD5B19",
        "accent_rgb": "221, 91, 25",
        "tag_bg": "rgba(221, 91, 25, 0.12)",
    },
    {
        "name": "taro_lavender",
        "card_rgb": "235, 228, 255",
        "card_soft_rgb": "224, 214, 254",
        "card_border": "#C4B5FD",
        "accent": "#7048E8",
        "accent_rgb": "112, 72, 232",
        "tag_bg": "rgba(112, 72, 232, 0.12)",
    },
    {
        "name": "soda_sky",
        "card_rgb": "222, 239, 255",
        "card_soft_rgb": "208, 231, 254",
        "card_border": "#93C5FD",
        "accent": "#0284C7",
        "accent_rgb": "2, 132, 199",
        "tag_bg": "rgba(2, 132, 199, 0.12)",
    },
    {
        "name": "lemon_butter",
        "card_rgb": "254, 242, 200",
        "card_soft_rgb": "253, 234, 178",
        "card_border": "#FCD34D",
        "accent": "#B45309",
        "accent_rgb": "180, 83, 9",
        "tag_bg": "rgba(180, 83, 9, 0.12)",
    },
    {
        "name": "matcha_pistachio",
        "card_rgb": "224, 244, 222",
        "card_soft_rgb": "210, 238, 207",
        "card_border": "#86EFAC",
        "accent": "#15803D",
        "accent_rgb": "21, 128, 61",
        "tag_bg": "rgba(21, 128, 61, 0.12)",
    },
    {
        "name": "berry_coral",
        "card_rgb": "254, 226, 230",
        "card_soft_rgb": "253, 212, 218",
        "card_border": "#FDA4AF",
        "accent": "#E11D48",
        "accent_rgb": "225, 29, 72",
        "tag_bg": "rgba(225, 29, 72, 0.12)",
    },
]

_EMOJI_RE = re.compile(
    "["
    "\U0001F1E0-\U0001F1FF"
    "\U0001F300-\U0001F5FF"
    "\U0001F600-\U0001F64F"
    "\U0001F680-\U0001F6FF"
    "\U0001F700-\U0001F77F"
    "\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FA6F"
    "\U0001FA70-\U0001FAFF"
    "\u2600-\u26FF"
    "\u2700-\u27BF"
    "\uFE0F"
    "]+",
    flags=re.UNICODE,
)

_FORBIDDEN_META_KEYWORDS = (
    "无法判断",
    "暂无法",
    "未进一步说明",
    "未进一步透露",
    "未透露",
    "尚未透露",
    "未提及",
    "尚未提及",
    "未包含可核验",
    "所提供素材未",
    "素材未包含",
    "尚不清楚",
    "暂不清楚",
    "未提供更多",
    "未给出更多",
    "未说明具体",
    "无法核实",
    "无法确认",
)

_STATUS_URL_RE = re.compile(
    r"https?://(?:www\.)?(?:x|twitter|fxtwitter|fixupx|vxtwitter)\.com/([A-Za-z0-9_]+)/status/(\d+)\S*",
    re.I,
)
