"""Lightweight hot-topic fetcher: pull platform hot lists and save hourly JSON files.

Runs the fetch-only portion of hottopics.py without LLM analysis or HTML report.
Saves to data_langgraph_hourly/ (same format as /hot), so run_hot_archive.py
can pick up the files immediately after.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Optional

# Allow running from project root or scripts/ directory
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))


def _load_env() -> None:
    try:
        from tools.hottopics import load_env_file, apply_env_aliases
        load_env_file()
        apply_env_aliases()
    except Exception:
        pass


def _load_config() -> dict:
    try:
        from tools.hottopics import load_config
        return load_config() or {}
    except Exception:
        return {}


def fetch_all(config: Optional[dict] = None) -> dict:
    """Fetch hot lists from all enabled platforms and save to hourly JSON files."""
    if config is None:
        config = _load_config()

    platforms = []
    if config and "platforms" in config:
        platforms = [p for p in config["platforms"] if p.get("enabled", True)]
    else:
        # Defaults if config missing
        platforms = [
            {"id": "weibo", "name": "微博"},
            {"id": "zhihu", "name": "知乎"},
            {"id": "toutiao", "name": "今日头条"},
            {"id": "baidu", "name": "百度热搜"},
            {"id": "douyin", "name": "抖音"},
            {"id": "bilibili-hot-search", "name": "B站热搜"},
            {"id": "thepaper", "name": "澎湃新闻"},
        ]

    from tools.hottopics import BaseFetchNode, get_beijing_time

    results = {}
    for p in platforms:
        pid = p["id"]
        pname = p.get("name", pid)
        node = BaseFetchNode(pid, pname)
        # BaseFetchNode.__call__ fetches + saves hourly JSON automatically
        state = node({"raw_items": []})
        items = state.get("raw_items", [])
        results[pid] = len(items)
        time.sleep(0.8)  # polite crawl interval

    return results


def main() -> int:
    _load_env()

    # Run from project root so relative paths (data_langgraph_hourly, config/) work
    project_root = Path(__file__).resolve().parent.parent
    os.chdir(project_root)

    config = _load_config()
    print(f"开始抓取热榜数据...")
    results = fetch_all(config)

    total = sum(results.values())
    print(json.dumps({"platforms_fetched": len(results), "total_items": total, "detail": results},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
