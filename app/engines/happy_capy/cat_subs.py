"""Happy Capy 分类定时订阅：定期自动扫描指定分类并按评分/集数条件增量入队。"""
from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from datetime import datetime
from typing import Any

from app.core.config import is_disk_below_redline

from .batch_scan import parse_eps_from_remark, parse_rating_from_remark
from .client import HappyCapyClient
from .config import CONFIG_DIR, DOWNLOAD_DIR, load_settings
from .db import enqueue_task, get_active_keys, get_downloaded_keys, get_provider_proxy, load_providers

SUBS_FILE = CONFIG_DIR / "category_subs.json"
_LOCK = threading.Lock()
_SCHED_TASK: asyncio.Task[None] | None = None
_STOP_EVENT: asyncio.Event | None = None


def _load_subs_unlocked() -> list[dict[str, Any]]:
    if not SUBS_FILE.exists():
        return []
    try:
        raw = json.loads(SUBS_FILE.read_text(encoding="utf-8"))
        return [x for x in raw if isinstance(x, dict)] if isinstance(raw, list) else []
    except Exception:
        return []


def _save_subs_unlocked(items: list[dict[str, Any]]) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SUBS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SUBS_FILE)
    except Exception:
        pass


def list_cat_subs() -> list[dict[str, Any]]:
    with _LOCK:
        return _load_subs_unlocked()


def upsert_cat_sub(payload: dict[str, Any]) -> dict[str, Any]:
    pid = str(payload.get("provider_id") or "").strip()
    cid = str(payload.get("category_id") or "__home__").strip()
    if not pid:
        raise ValueError("缺少 provider_id")
    mode = str(payload.get("merge_mode") or "duration").strip().lower()
    if mode not in ("duration", "episodes", "season", "none"):
        mode = "duration"
    providers = {p["id"]: p for p in load_providers()}
    pinfo = providers.get(pid) or {}
    raw_ptitle = str(payload.get("provider_title") or "").strip()
    resolved_ptitle = raw_ptitle if (raw_ptitle and raw_ptitle != pid) else str(pinfo.get("title") or pid)
    raw_ctitle = str(payload.get("category_title") or "").strip()
    if not raw_ctitle or raw_ctitle == cid:
        cat_match = next((c for c in (pinfo.get("categories") or []) if str(c.get("id")) == cid), None)
        resolved_ctitle = str((cat_match or {}).get("title") or ("首页" if cid == "__home__" else cid))
    else:
        resolved_ctitle = raw_ctitle
    with _LOCK:
        items = _load_subs_unlocked()
        sub_id = str(payload.get("id") or "").strip()
        existing = next(
            (x for x in items if (sub_id and x.get("id") == sub_id) or (x.get("provider_id") == pid and x.get("category_id") == cid)),
            None,
        )
        rec = {
            "id": existing["id"] if existing else uuid.uuid4().hex[:10],
            "provider_id": pid,
            "provider_title": resolved_ptitle,
            "category_id": cid,
            "category_title": resolved_ctitle,
            "interval_hours": max(1, min(int(payload.get("interval_hours") or 24), 168)),
            "max_pages": max(1, min(int(payload.get("max_pages") or 3), 30)),
            "min_rating": max(0.0, float(payload.get("min_rating") or 0.0)),
            "min_episodes": max(0, int(payload.get("min_episodes") or 0)),
            "merge_mode": mode,
            "merge_value": max(1, min(int(payload.get("merge_value") or 60), 5000)),
            "max_file_mb": max(0, min(int(payload.get("max_file_mb") or 0), 102400)),
            "enabled": bool(payload.get("enabled", True)),
            "last_run_at": int(existing.get("last_run_at") or 0) if existing else 0,
            "last_enqueued": int(existing.get("last_enqueued") or 0) if existing else 0,
        }
        if existing:
            existing.update(rec)
        else:
            items.append(rec)
        _save_subs_unlocked(items)
        return rec


def delete_cat_sub(sub_id: str) -> bool:
    with _LOCK:
        items = _load_subs_unlocked()
        new_items = [x for x in items if x.get("id") != sub_id]
        if len(new_items) == len(items):
            return False
        _save_subs_unlocked(new_items)
        return True


def _update_sub_run_stats(sub_id: str, enqueued: int) -> None:
    with _LOCK:
        items = _load_subs_unlocked()
        for x in items:
            if x.get("id") == sub_id:
                x["last_run_at"] = int(time.time())
                x["last_enqueued"] = int(enqueued)
                break
        _save_subs_unlocked(items)


async def run_cat_sub(sub_id: str) -> dict[str, Any]:
    sub = next((x for x in list_cat_subs() if x.get("id") == sub_id), None)
    if not sub:
        return {"ok": False, "error": "订阅不存在"}
    below, free_gb, redline = is_disk_below_redline(DOWNLOAD_DIR)
    if below:
        return {"ok": False, "error": f"磁盘剩余 {free_gb} GB 低于红线 {redline} GB，已跳过本次自动扫描"}

    pid = sub["provider_id"]
    cid = sub["category_id"]
    ctitle = sub.get("category_title") or cid
    providers = {p["id"]: p for p in load_providers()}
    ptitle = sub.get("provider_title") or (providers.get(pid) or {}).get("title") or pid
    settings = load_settings()
    use_proxy = get_provider_proxy(pid)
    proxy_url = str(settings.get("proxy_url") or "") if use_proxy else None
    client = HappyCapyClient(settings["widgets_url"], timeout=15.0)
    done_keys = get_downloaded_keys(pid)
    active_keys = get_active_keys()
    min_rating = float(sub.get("min_rating") or 0.0)
    min_episodes = int(sub.get("min_episodes") or 0)
    mode = str(sub.get("merge_mode") or "duration")
    merge_enabled = mode != "none"
    merge_val = max(1, int(sub.get("merge_value") or 60))
    max_file_mb = max(0, min(int(sub.get("max_file_mb") or 0), 102400))

    enqueued = 0
    seen: set[str] = set()
    for pg in range(1, max(1, int(sub.get("max_pages") or 3)) + 1):
        res = await client.browse(pid, ptitle, cid, ctitle, page=pg, proxy_url=proxy_url)
        items = res.get("items") or []
        if not items:
            break
        for it in items:
            iid = str(it.get("item_id") or "")
            if not iid or iid in seen:
                continue
            seen.add(iid)
            if (pid, iid) in done_keys or (pid, iid) in active_keys:
                continue
            remark = str(it.get("remark") or "")
            if min_rating > 0 and parse_rating_from_remark(remark) < min_rating:
                continue
            if min_episodes > 0 and parse_eps_from_remark(remark) < min_episodes:
                continue
            _, reason = enqueue_task({
                "provider_id": pid,
                "provider_title": ptitle,
                "item_id": iid,
                "title": str(it.get("title") or iid),
                "category_title": ctitle,
                "poster_url": str(it.get("poster_url") or ""),
                "force": False,
                "merge_enabled": merge_enabled,
                "merge_mode": mode if merge_enabled else "duration",
                "merge_value": merge_val,
                "merge_minutes": merge_val if mode == "duration" else 60,
                "max_file_mb": max_file_mb,
                "max_episodes": 0,
            })
            if reason in ("enqueued", "requeued"):
                enqueued += 1
        if pg >= int(res.get("page_count") or pg):
            break

    _update_sub_run_stats(sub_id, enqueued)
    return {"ok": True, "sub_id": sub_id, "enqueued": enqueued}


async def _scheduler_loop(stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            now = time.time()
            below, _, _ = is_disk_below_redline(DOWNLOAD_DIR)
            if not below:
                for sub in list_cat_subs():
                    if not sub.get("enabled", True):
                        continue
                    interval_sec = max(1, int(sub.get("interval_hours") or 24)) * 3600
                    if now - float(sub.get("last_run_at") or 0) >= interval_sec:
                        res = await run_cat_sub(sub["id"])
                        print(
                            f"[HC-CATSUB] {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} "
                            f"{sub.get('provider_title')}/{sub.get('category_title')} -> {res}",
                            flush=True,
                        )
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=300.0)
        except asyncio.TimeoutError:
            continue


def start_cat_subs_scheduler() -> None:
    global _SCHED_TASK, _STOP_EVENT
    if _SCHED_TASK and not _SCHED_TASK.done():
        return
    _STOP_EVENT = asyncio.Event()
    _SCHED_TASK = asyncio.create_task(_scheduler_loop(_STOP_EVENT))


async def stop_cat_subs_scheduler() -> None:
    global _SCHED_TASK, _STOP_EVENT
    if _STOP_EVENT:
        _STOP_EVENT.set()
    if _SCHED_TASK and not _SCHED_TASK.done():
        _SCHED_TASK.cancel()
        try:
            await _SCHED_TASK
        except Exception:
            pass
    _SCHED_TASK = None
