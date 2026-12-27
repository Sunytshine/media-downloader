"""Happy Capy 整分类 / 多分类 / 整组件后台异步扫描与批量去重预览模块。"""
from __future__ import annotations

import asyncio
import re
import time
from typing import Any

_RATING_RE = re.compile(r"(\d+(?:\.\d+)?)\s*分")
_EPS_RE = re.compile(r"(?:更新至|全|共|第)?\s*(\d{1,4})\s*集")


def parse_rating_from_remark(remark: str) -> float:
    m = _RATING_RE.search(str(remark or ""))
    return float(m.group(1)) if m else 0.0


def parse_eps_from_remark(remark: str) -> int:
    m = _EPS_RE.search(str(remark or ""))
    return int(m.group(1)) if m else 0

from .client import HappyCapyClient
from .config import load_settings
from .db import (
    get_active_keys,
    get_downloaded_keys,
    get_provider_proxy,
    load_providers,
)

_STATE: dict[str, Any] = {
    "running": False,
    "provider_id": "",
    "provider_title": "",
    "scope": "",
    "total_cats": 0,
    "done_cats": 0,
    "current": "",
    "raw_seen": 0,
    "dup_count": 0,
    "filtered_count": 0,
    "downloaded_count": 0,
    "active_count": 0,
    "ready_count": 0,
    "started_at": 0.0,
    "finished_at": 0.0,
    "error": "",
}
_READY_ITEMS: list[dict[str, Any]] = []
_SCAN_TASK: asyncio.Task[None] | None = None


def get_scan_status(include_sample: bool = False) -> dict[str, Any]:
    out = {**_STATE, "has_result": len(_READY_ITEMS) > 0}
    if include_sample:
        out["sample"] = [
            {
                "item_id": x["item_id"],
                "title": x["title"],
                "category_title": x.get("category_title") or "",
                "remark": x.get("remark") or "",
            }
            for x in _READY_ITEMS[:30]
        ]
    return out


def get_ready_items() -> list[dict[str, Any]]:
    return list(_READY_ITEMS)


def clear_scan_result() -> None:
    _READY_ITEMS.clear()


async def _run_scan(
    provider_id: str,
    scope: str,
    category_ids: list[str],
    max_pages_per_cat: int,
    max_items: int,
    skip_downloaded: bool,
    min_rating: float = 0.0,
    min_episodes: int = 0,
) -> None:
    global _READY_ITEMS
    started = time.time()
    providers = {p["id"]: p for p in load_providers()}
    pinfo = providers.get(provider_id)
    ptitle = pinfo["title"] if pinfo else provider_id
    all_cats = list((pinfo or {}).get("categories") or [])
    if not all_cats:
        all_cats = [{"id": "__home__", "title": "首页"}]

    if scope == "all":
        targets = all_cats
    elif scope == "selected":
        want = {str(x) for x in category_ids if str(x).strip()}
        targets = [c for c in all_cats if str(c.get("id")) in want]
    else:
        want = str(category_ids[0]) if category_ids else "__home__"
        targets = [c for c in all_cats if str(c.get("id")) == want]
        if not targets:
            targets = [{"id": want, "title": want}]

    _READY_ITEMS = []
    _STATE.update(
        {
            "running": True,
            "provider_id": provider_id,
            "provider_title": ptitle,
            "scope": scope,
            "total_cats": len(targets),
            "done_cats": 0,
            "current": "准备扫描...",
            "raw_seen": 0,
            "dup_count": 0,
            "filtered_count": 0,
            "downloaded_count": 0,
            "active_count": 0,
            "ready_count": 0,
            "started_at": started,
            "finished_at": 0.0,
            "error": "",
        }
    )

    try:
        if not targets:
            _STATE["error"] = "未选中任何分类"
            return

        settings = load_settings()
        use_proxy = get_provider_proxy(provider_id)
        proxy_url = str(settings.get("proxy_url") or "") if use_proxy else None
        client = HappyCapyClient(settings["widgets_url"], timeout=15.0)
        done_keys = get_downloaded_keys(provider_id) if skip_downloaded else set()
        active_keys = get_active_keys()
        seen_ids: set[str] = set()
        pages_cap = max(1, min(int(max_pages_per_cat or 10), 100))
        items_cap = max(0, int(max_items or 0))
        stopped_by_cap = False

        for cat in targets:
            if stopped_by_cap:
                break
            cid = str(cat.get("id") or "__home__")
            ctitle = str(cat.get("title") or cid)
            _STATE["current"] = f"{ptitle} · {ctitle}"
            for pg in range(1, pages_cap + 1):
                try:
                    res = await client.browse(
                        provider_id, ptitle, cid, ctitle, page=pg, proxy_url=proxy_url
                    )
                except Exception as exc:
                    _STATE["error"] = f"{ctitle} 第 {pg} 页失败：{str(exc)[:100]}"
                    break
                page_items = res.get("items") or []
                if not page_items:
                    break
                for it in page_items:
                    _STATE["raw_seen"] += 1
                    iid = str(it.get("item_id") or "")
                    if not iid:
                        continue
                    if iid in seen_ids:
                        _STATE["dup_count"] += 1
                        continue
                    seen_ids.add(iid)
                    key = (provider_id, iid)
                    if skip_downloaded and key in done_keys:
                        _STATE["downloaded_count"] += 1
                        continue
                    if key in active_keys:
                        _STATE["active_count"] += 1
                        continue
                    remark_str = str(it.get("remark") or "")
                    if min_rating > 0 and parse_rating_from_remark(remark_str) < min_rating:
                        _STATE["filtered_count"] += 1
                        continue
                    if min_episodes > 0 and parse_eps_from_remark(remark_str) < min_episodes:
                        _STATE["filtered_count"] += 1
                        continue
                    _READY_ITEMS.append(
                        {
                            "provider_id": provider_id,
                            "provider_title": ptitle,
                            "item_id": iid,
                            "title": str(it.get("title") or iid),
                            "category_title": ctitle,
                            "poster_url": str(it.get("poster_url") or ""),
                            "remark": str(it.get("remark") or ""),
                        }
                    )
                    _STATE["ready_count"] = len(_READY_ITEMS)
                    if items_cap > 0 and len(_READY_ITEMS) >= items_cap:
                        stopped_by_cap = True
                        break
                if stopped_by_cap:
                    break
                page_count = int(res.get("page_count") or pg)
                if pg >= page_count:
                    break
            _STATE["done_cats"] += 1
    except asyncio.CancelledError:
        _STATE["error"] = "扫描已手动取消"
        raise
    except Exception as exc:
        _STATE["error"] = str(exc)[:200]
    finally:
        _STATE["running"] = False
        _STATE["finished_at"] = time.time()
        _STATE["current"] = ""


def start_scan(
    provider_id: str,
    scope: str = "current",
    category_ids: list[str] | None = None,
    max_pages_per_cat: int = 10,
    max_items: int = 0,
    skip_downloaded: bool = True,
    min_rating: float = 0.0,
    min_episodes: int = 0,
) -> dict[str, Any]:
    global _SCAN_TASK
    if _STATE["running"] and _SCAN_TASK and not _SCAN_TASK.done():
        return {"started": False, "already_running": True, "status": get_scan_status()}
    norm_scope = scope if scope in ("current", "selected", "all") else "current"
    _SCAN_TASK = asyncio.create_task(
        _run_scan(
            provider_id.strip(),
            norm_scope,
            list(category_ids or []),
            max_pages_per_cat,
            max_items,
            skip_downloaded,
            max(0.0, float(min_rating or 0.0)),
            max(0, int(min_episodes or 0)),
        )
    )
    return {"started": True, "already_running": False, "status": get_scan_status()}


def cancel_scan() -> dict[str, Any]:
    global _SCAN_TASK
    if _SCAN_TASK and not _SCAN_TASK.done():
        _SCAN_TASK.cancel()
    return {"ok": True, "status": get_scan_status()}
