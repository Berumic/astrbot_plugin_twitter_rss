"""Strip runtime-injected per-account switches from _conf_schema.json before packaging or release.

Usage:
    python scripts/sanitize_schema.py                    # write clean copy to _conf_schema.clean.json
    python scripts/sanitize_schema.py --in-place         # sanitize _conf_schema.json in place
"""

from __future__ import annotations

import argparse
import copy
import json
import pathlib


def sanitize_schema(schema: dict) -> dict:
    cleaned = copy.deepcopy(schema)
    try:
        items = cleaned["group_subscriptions"]["templates"]["group_rule"]["items"]
        switches = items.get("account_switches")
        if isinstance(switches, dict) and isinstance(switches.get("items"), dict):
            sw_items = switches["items"]
            for key in list(sw_items.keys()):
                if key.startswith("ov_"):
                    sw_items.pop(key, None)
            if "account" in sw_items and isinstance(sw_items["account"], dict):
                sw_items["account"]["default"] = ""
                sw_items["account"]["options"] = []
    except (KeyError, TypeError):
        pass
    return cleaned


def main() -> None:
    parser = argparse.ArgumentParser(description="Sanitize _conf_schema.json for release packaging.")
    parser.add_argument("--in-place", action="store_true", help="Overwrite _conf_schema.json directly.")
    args = parser.parse_args()

    root = pathlib.Path(__file__).resolve().parents[1]
    src = root / "_conf_schema.json"
    data = json.loads(src.read_text(encoding="utf-8"))
    cleaned = sanitize_schema(data)
    dst = src if args.in_place else (root / "_conf_schema.clean.json")
    dst.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote sanitized schema to {dst} ({dst.stat().st_size} bytes, was {src.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
