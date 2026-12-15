"""Template loader and macaron palette helpers."""

from __future__ import annotations
import colorsys, math, pathlib, re
from typing import Any
from .constants import MACARON_PALETTES, _EMOJI_RE, _FORBIDDEN_META_KEYWORDS

_TEMPLATES_DIR = pathlib.Path(__file__).resolve().parent / "templates"

_TEMPLATE_CACHE: dict[str, tuple[float, str]] = {}

def _load_html_template(filename: str) -> str:

    path = _TEMPLATES_DIR / filename

    mtime = path.stat().st_mtime

    cached = _TEMPLATE_CACHE.get(filename)

    if cached and cached[0] == mtime:

        return cached[1]

    content = path.read_text(encoding="utf-8")

    _TEMPLATE_CACHE[filename] = (mtime, content)

    return content

TWEET_CARD_TMPL = _load_html_template("tweet_card.html")

DAILY_DIGEST_TMPL = _load_html_template("daily_digest.html")

def _extract_macaron_palette_from_image_sync(
    img_path: str, fallback: dict[str, str]
) -> dict[str, str]:
    """
    从推文插画中提取主导色相 (Dominant Hue)，并转换为与插画无缝融合的马卡龙色卡：
    - 优先采样画面左半侧（与文字渐变交界处）及全图的高饱和像素，按色相分桶加权统计主色调
    - 将主色相转换为高明度低饱和的马卡龙背景色 (card_rgb / card_soft_rgb)、边框色与高对比度强调色 (accent)
    """
    try:
        from PIL import Image
    except ImportError:
        return fallback

    p = pathlib.Path(img_path)
    if not p.exists() or not p.is_file():
        return fallback

    try:
        with Image.open(p) as im:
            rgb_im = im.convert("RGB").resize((64, 64))
            w, h = rgb_im.size
            px = rgb_im.load()

            num_bins = 24
            bin_weights = [0.0] * num_bins
            bin_h_sum = [0.0] * num_bins
            bin_s_sum = [0.0] * num_bins

            for y in range(h):
                for x in range(w):
                    r, g, b = px[x, y]
                    rf, gf, bf = r / 255.0, g / 255.0, b / 255.0
                    hue, light, sat = colorsys.rgb_to_hls(rf, gf, bf)

                    # 过滤接近纯白、纯黑或无彩度灰阶背景像素
                    if light < 0.12 or light > 0.94 or sat < 0.12:
                        continue

                    # 处于卡片左半侧（与渐变文字区交界处）的像素赋予更高权重，使渐变过渡更自然
                    pos_weight = 1.45 if x < (w * 0.55) else 1.0
                    weight = (sat ** 1.15) * (1.0 - abs(light - 0.58)) * pos_weight
                    if weight <= 0:
                        continue

                    b_idx = int(hue * num_bins) % num_bins
                    bin_weights[b_idx] += weight
                    bin_h_sum[b_idx] += hue * weight
                    bin_s_sum[b_idx] += sat * weight

            best_bin = max(range(num_bins), key=lambda i: bin_weights[i])
            if bin_weights[best_bin] <= 0.01:
                return fallback

            dom_h = (bin_h_sum[best_bin] / bin_weights[best_bin]) % 1.0

            def hls_to_rgb_tuple(h_val: float, l_val: float, s_val: float) -> tuple[int, int, int]:
                rr, gg, bb = colorsys.hls_to_rgb(h_val, l_val, s_val)
                return (
                    max(0, min(255, int(round(rr * 255)))),
                    max(0, min(255, int(round(gg * 255)))),
                    max(0, min(255, int(round(bb * 255)))),
                )

            # 1. 马卡龙卡片主背景色 (柔和马卡龙粉彩 L=0.915, S=0.75，避免过白)
            c_r, c_g, c_b = hls_to_rgb_tuple(dom_h, 0.915, 0.75)
            # 2. 马卡龙卡片右侧衔接底色 (L=0.895, S=0.78)
            cs_r, cs_g, cs_b = hls_to_rgb_tuple(dom_h, 0.895, 0.78)
            # 3. 马卡龙边框色 (L=0.84, S=0.75)
            cb_r, cb_g, cb_b = hls_to_rgb_tuple(dom_h, 0.84, 0.75)
            # 4. 胶囊徽章与装饰条强调色（黄绿系色相天然亮度高，压低明度保证白字清晰高对比）
            accent_l = 0.36 if 0.10 <= dom_h <= 0.26 else 0.44
            accent_s = 0.78 if 0.10 <= dom_h <= 0.26 else 0.76
            ac_r, ac_g, ac_b = hls_to_rgb_tuple(dom_h, accent_l, accent_s)

            return {
                "name": "image_adaptive_macaron",
                "card_rgb": f"{c_r}, {c_g}, {c_b}",
                "card_soft_rgb": f"{cs_r}, {cs_g}, {cs_b}",
                "card_border": f"#{cb_r:02X}{cb_g:02X}{cb_b:02X}",
                "accent": f"#{ac_r:02X}{ac_g:02X}{ac_b:02X}",
                "accent_rgb": f"{ac_r}, {ac_g}, {ac_b}",
                "tag_bg": f"rgba({ac_r}, {ac_g}, {ac_b}, 0.11)",
            }
    except Exception:
        return fallback

def _compute_harmonious_digest_theme(
    rendered_items: list[dict[str, Any]], fallback: dict[str, str]
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """
    综合所有新闻词条的颜色（而非仅看第 01 条），在色相环上通过余弦亲和度聚类与圆周向量合成，
    计算出最契合整期所有词条的全局主题马卡龙色卡 (theme, theme_mid, theme_end)：
    - 对所有词条提取色相角 (2*pi*H)，含插画词条赋予更高权重
    - 计算每个词条与全局所有词条的色相余弦亲和度得分，找出整期日报的主导色系中心
    - 对主导色系簇内的所有词条进行圆周向量加权平均，合成和谐统一的顶部标题 UI 配色（绝不因互补色直接相加而发灰发脏）
    """
    if not rendered_items:
        return fallback, fallback, fallback

    item_hues: list[tuple[float, float, dict[str, str]]] = []
    for idx, item in enumerate(rendered_items):
        pal = item.get("palette") or fallback
        ac_rgb_str = str(pal.get("accent_rgb") or "214, 51, 108")
        try:
            parts = [int(x.strip()) for x in ac_rgb_str.split(",")]
            r, g, b = parts[0] / 255.0, parts[1] / 255.0, parts[2] / 255.0
            h_val, l_val, s_val = colorsys.rgb_to_hls(r, g, b)
        except Exception:
            h_val, l_val, s_val = 0.94, 0.44, 0.76

        # 含插画提取色的词条权重更高
        w = 1.4 if item.get("thumb_src") else 1.0
        item_hues.append((h_val, w, pal))

    # 1. 计算每个词条在整期所有词条中的色相亲和度得分，找出全局主导色系中心
    best_center_h = item_hues[0][0]
    best_score = -1.0
    for h_i, w_i, _ in item_hues:
        score = 0.0
        for h_j, w_j, _ in item_hues:
            angle_diff = 2.0 * math.pi * (h_i - h_j)
            affinity = max(0.0, math.cos(angle_diff))
            score += w_j * (affinity ** 1.5)
        if score > best_score:
            best_score = score
            best_center_h = h_i

    # 2. 对同属主导色系簇（色相差在 ±50° 内）的所有词条进行圆周向量平均，合成全局代表色相
    sin_sum = 0.0
    cos_sum = 0.0
    for h_j, w_j, _ in item_hues:
        angle_diff = 2.0 * math.pi * (h_j - best_center_h)
        if math.cos(angle_diff) >= math.cos(math.radians(50)):
            rad = 2.0 * math.pi * h_j
            sin_sum += w_j * math.sin(rad)
            cos_sum += w_j * math.cos(rad)

    if abs(sin_sum) > 1e-6 or abs(cos_sum) > 1e-6:
        synth_h = (math.atan2(sin_sum, cos_sum) / (2.0 * math.pi)) % 1.0
    else:
        synth_h = best_center_h

    def build_palette_from_hue(h_val: float) -> dict[str, str]:
        def hls_rgb(hh: float, ll: float, ss: float) -> tuple[int, int, int]:
            rr, gg, bb = colorsys.hls_to_rgb(hh, ll, ss)
            return (
                max(0, min(255, int(round(rr * 255)))),
                max(0, min(255, int(round(gg * 255)))),
                max(0, min(255, int(round(bb * 255)))),
            )

        c_r, c_g, c_b = hls_rgb(h_val, 0.915, 0.75)
        cs_r, cs_g, cs_b = hls_rgb(h_val, 0.895, 0.78)
        cb_r, cb_g, cb_b = hls_rgb(h_val, 0.83, 0.75)
        ac_r, ac_g, ac_b = hls_rgb(h_val, 0.43, 0.76)
        return {
            "name": "digest_AllItems_harmonic",
            "card_rgb": f"{c_r}, {c_g}, {c_b}",
            "card_soft_rgb": f"{cs_r}, {cs_g}, {cs_b}",
            "card_border": f"#{cb_r:02X}{cb_g:02X}{cb_b:02X}",
            "accent": f"#{ac_r:02X}{ac_g:02X}{ac_b:02X}",
            "accent_rgb": f"{ac_r}, {ac_g}, {ac_b}",
            "tag_bg": f"rgba({ac_r}, {ac_g}, {ac_b}, 0.12)",
        }

    main_theme = build_palette_from_hue(synth_h)

    # 3. 找出与主色相搭配的第二代表色（用于渐变过渡条与中段背景）及收尾色
    secondary_candidates = [
        (h_j, w_j)
        for h_j, w_j, _ in item_hues
        if math.cos(2.0 * math.pi * (h_j - synth_h)) < math.cos(math.radians(25))
    ]
    if secondary_candidates:
        sec_h = secondary_candidates[0][0]
        mid_theme = build_palette_from_hue(sec_h)
    else:
        mid_theme = build_palette_from_hue((synth_h + 0.04) % 1.0)

    end_theme = rendered_items[-1].get("palette") or mid_theme
    return main_theme, mid_theme, end_theme

def _clean_digest_text(text: str, is_summary: bool = False) -> str:
    """移除 Emoji 及任何类似‘无法判断xxx’、‘未进一步说明xxx’的冗余废话分句"""
    if not text:
        return ""
    cleaned = _EMOJI_RE.sub("", str(text)).strip()
    if not is_summary:
        return cleaned

    sentences = re.split(r"([。；;！!])", cleaned)
    kept_parts: list[str] = []
    idx = 0
    while idx < len(sentences):
        seg = sentences[idx]
        punct = sentences[idx + 1] if idx + 1 < len(sentences) else ""
        idx += 2
        if not seg.strip():
            continue
        sub_clauses = re.split(r"([，,；;])", seg)
        filtered_clauses: list[str] = []
        c_idx = 0
        while c_idx < len(sub_clauses):
            c_seg = sub_clauses[c_idx]
            c_punct = sub_clauses[c_idx + 1] if c_idx + 1 < len(sub_clauses) else ""
            c_idx += 2
            if any(kw in c_seg for kw in _FORBIDDEN_META_KEYWORDS):
                break
            filtered_clauses.append(c_seg + c_punct)

        rebuilt = "".join(filtered_clauses).rstrip("，,；; ")
        if rebuilt and not any(kw in rebuilt for kw in _FORBIDDEN_META_KEYWORDS):
            kept_parts.append(rebuilt + (punct or "。"))

    result = "".join(kept_parts).strip().rstrip("；;，,") + ("。" if kept_parts else "")
    result = result.replace("。。", "。")
    return result or cleaned
