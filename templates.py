"""HTML 渲染模板兼容模块（单一真相源位于 templates/ 目录）。"""

from __future__ import annotations

import pathlib

_TEMPLATES_DIR = pathlib.Path(__file__).resolve().parent / "templates"


def load_template(filename: str) -> str:
    return (_TEMPLATES_DIR / filename).read_text(encoding="utf-8")


TWEET_CARD_TMPL = load_template("tweet_card.html")
DAILY_DIGEST_TMPL = load_template("daily_digest.html")
