#!/usr/bin/env python3
"""题材追踪 · 新浪 7×24 快讯增量落盘与关键词粗筛（纯标准库 + requests）。

为什么这样设计：
  新浪 7x24（zhibo.sina.com.cn/api/zhibo/feed）本机直连稳定、有精确到秒的 create_time 与真实原文 URL(docurl)，
  但分页只能回看近约 1~2 天（页码超过约 100 页后重复返回末页）。因此必须每次抓取都把新 id 追加进本地档案，
  并保留**首次抓到的时刻 first_seen_at**（已存在 id 绝不覆盖 first_seen_at）。
  这些自动匹配的新闻只做「消息流展示与粗筛提示」，绝不直接喂入 A 轴评分——A 轴只采用经人工/Agent 语义复核的
  catalysts.json，防止关键词误伤、旧闻翻炒与传闻自动推高分数。
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent.parent
DATA_DIR = HERE / "data"
ARCHIVE_FILE = DATA_DIR / "news_archive.json"

URL = "https://zhibo.sina.com.cn/api/zhibo/feed"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Referer": "https://finance.sina.com.cn/7x24",
}


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _atomic_write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _parse_dt(s: str) -> datetime | None:
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:19] if fmt.endswith("%S") else s[:16], fmt)
        except Exception:  # noqa: BLE001
            continue
    return None


def fetch_sina_page(page: int = 1, page_size: int = 50) -> list[dict]:
    params = {
        "page": page, "page_size": page_size, "pagesize": page_size,
        "zhibo_id": "152", "tag_id": "0", "dire": "f", "dpc": "1", "type": "1",
    }
    for k in range(3):
        try:
            r = requests.get(URL, params=params, headers=HEADERS, timeout=(3, 8))
            j = r.json()
            arr = (((j or {}).get("result") or {}).get("data") or {}).get("feed", {}).get("list") or []
            if isinstance(arr, list):
                return arr
        except Exception:  # noqa: BLE001
            time.sleep(0.4 * (k + 1))
    return []


def update_news_archive(themes: list[dict], pages: int = 4, max_age_days: int = 120) -> dict:
    now = _now_iso()
    existing = {"items": {}}
    if ARCHIVE_FILE.exists():
        try:
            loaded = json.loads(ARCHIVE_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded.get("items"), dict):
                existing = loaded
        except Exception:  # noqa: BLE001
            pass
    items_map: dict = existing["items"]
    seen_new = 0
    seen_fetched = 0
    cutoff_dt = datetime.now() - timedelta(days=max_age_days)

    # 先抓到的新页在前，遇到旧 id 不覆盖 first_seen_at
    for pg in range(1, pages + 1):
        arr = fetch_sina_page(pg, 50)
        if not arr:
            break
        for raw in arr:
            mid = str(raw.get("id") or "")
            text = (raw.get("rich_text") or "").strip()
            ctime = raw.get("create_time") or ""
            if not mid or not text or not ctime:
                continue
            seen_fetched += 1
            dt = _parse_dt(ctime)
            if dt and dt < cutoff_dt:
                continue
            url = raw.get("docurl") or ""
            if not str(url).startswith("http"):
                url = "https://finance.sina.com.cn/7x24/"
            is_new = mid not in items_map
            if is_new:
                seen_new += 1
            rec = {
                "id": mid,
                "publish_time": ctime[:19],
                "first_seen_at": (items_map.get(mid, {}).get("first_seen_at") or now),
                "text": text,
                "url": url,
                "source": "新浪7x24",
                "capture_mode": "live_archive",
            }
            items_map[mid] = rec
        # 当前页最后一条已经很老则提前停止翻页
        last_dt = _parse_dt(arr[-1].get("create_time") or "")
        if last_dt and last_dt < cutoff_dt:
            break
        time.sleep(0.15)

    # 控制档案规模：保留最近 max_age_days 内最多 30000 条
    sorted_items = sorted(items_map.values(), key=lambda x: x["publish_time"], reverse=True)
    cutoff_str = (datetime.now() - timedelta(days=max_age_days)).strftime("%Y-%m-%d %H:%M:%S")
    kept = [x for x in sorted_items if x["publish_time"] >= cutoff_str][:30000]
    items_map = {x["id"]: x for x in kept}

    # 关键词匹配（只为展示粗筛；返回每条新闻命中的主题 id 与关键词）
    kw_map = {t["id"]: (t.get("keywords") or []) for t in themes}
    theme_names = {t["id"]: t["short_name"] for t in themes}
    out_list = []
    for x in kept:
        txt = x["text"]
        matched = {}
        for tid, kws in kw_map.items():
            hits = []
            for kw in kws:
                if not kw:
                    continue
                if kw.isascii():
                    if re.search(r"(?<![A-Za-z0-9])" + re.escape(kw) + r"(?![A-Za-z0-9])", txt, re.I):
                        hits.append(kw)
                elif kw in txt:
                    hits.append(kw)
            if hits:
                matched[tid] = hits[:4]
        rec = dict(x)
        rec["matched_themes"] = matched
        out_list.append(rec)

    meta = {
        "updated": now,
        "archive_count": len(out_list),
        "fetched_this_run": seen_fetched,
        "new_this_run": seen_new,
        "earliest_in_archive": min((x["publish_time"] for x in out_list), default=None),
        "latest_in_archive": max((x["publish_time"] for x in out_list), default=None),
        "theme_short_names": theme_names,
        "note": "新浪7x24自动落盘+关键词粗筛；仅作消息流线索，不直接计入A轴催化分。first_seen_at 为该 id 首次被本模块抓到的本地时刻。",
    }
    _atomic_write_json(ARCHIVE_FILE, {"meta": meta, "items": items_map})
    # 单独存一份按时间倒序、只保留近72小时的展示索引，避免 build.py 每次全量扫几 MB JSON
    recent_cutoff = (datetime.now() - timedelta(hours=72)).strftime("%Y-%m-%d %H:%M:%S")
    recent = [x for x in out_list if x["publish_time"] >= recent_cutoff][:400]
    (DATA_DIR / "news_recent.json").write_text(
        json.dumps({"meta": meta, "items": recent}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    return {"meta": meta, "recent": recent}


def load_recent_news(themes: list[dict]) -> dict:
    if (DATA_DIR / "news_recent.json").exists():
        try:
            return json.loads((DATA_DIR / "news_recent.json").read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    return {"meta": {}, "recent": []}
