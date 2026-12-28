"""Happy Capy 分类列表 LRU 持久化缓存（支持置顶全类、非置顶前N类及每日定时刷新配置）。"""
from __future__ import annotations

import json
import threading
import time
from typing import Any

from .config import CONFIG_DIR

CACHE_FILE = CONFIG_DIR / "browse_cache.json"
CACHE_CFG_FILE = CONFIG_DIR / "browse_cache_cfg.json"
_LOCK = threading.Lock()
_LOADED = False
# 结构: { provider_id: { "category_id::page": {"ts": float, "last_access": float, "data": dict} } }
_STORE: dict[str, dict[str, dict[str, Any]]] = {}
_CFG: dict[str, Any] = {
    "max_cats_per_provider": 10,
    "ttl_seconds": 86400,
    "non_pinned_refresh_cats": 5,
    "daily_refresh_enabled": True,
    "daily_refresh_hour": 4,
    "pinned_providers": [],
    "last_daily_refresh_date": "",
    "last_refresh_summary": {},
}
_PINNED_SAFETY_LIMIT = 200


def _clean_pinned(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for x in raw:
        s = str(x or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _save_cfg_locked() -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_CFG_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_CFG, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(CACHE_CFG_FILE)
    except Exception:
        pass


def _load_locked() -> None:
    global _LOADED, _STORE
    if _LOADED:
        return
    _LOADED = True
    if CACHE_CFG_FILE.exists():
        try:
            raw_cfg = json.loads(CACHE_CFG_FILE.read_text(encoding="utf-8"))
            if isinstance(raw_cfg, dict):
                _CFG["max_cats_per_provider"] = max(1, min(int(raw_cfg.get("max_cats_per_provider") or 10), 50))
                _CFG["ttl_seconds"] = max(60, min(int(raw_cfg.get("ttl_seconds") or 86400), 172800))
                _CFG["non_pinned_refresh_cats"] = max(1, min(int(raw_cfg.get("non_pinned_refresh_cats") or 5), 50))
                if "daily_refresh_enabled" in raw_cfg:
                    _CFG["daily_refresh_enabled"] = bool(raw_cfg.get("daily_refresh_enabled"))
                if "daily_refresh_hour" in raw_cfg:
                    _CFG["daily_refresh_hour"] = max(0, min(int(raw_cfg.get("daily_refresh_hour")), 23))
                _CFG["pinned_providers"] = _clean_pinned(raw_cfg.get("pinned_providers"))
                _CFG["last_daily_refresh_date"] = str(raw_cfg.get("last_daily_refresh_date") or "")
                if isinstance(raw_cfg.get("last_refresh_summary"), dict):
                    _CFG["last_refresh_summary"] = dict(raw_cfg["last_refresh_summary"])
        except Exception:
            pass
    if CACHE_FILE.exists():
        try:
            raw = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                _STORE = raw
        except Exception:
            _STORE = {}


_SAVE_DIRTY = False
_SAVE_TIMER_RUNNING = False


def _flush_store_bg() -> None:
    global _SAVE_DIRTY, _SAVE_TIMER_RUNNING
    time.sleep(2.0)
    with _LOCK:
        if not _SAVE_DIRTY:
            _SAVE_TIMER_RUNNING = False
            return
        _SAVE_DIRTY = False
        _SAVE_TIMER_RUNNING = False
        try:
            payload = json.dumps(_STORE, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            return
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_FILE.with_suffix(".json.tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(CACHE_FILE)
    except Exception:
        pass


def _save_store_locked() -> None:
    global _SAVE_DIRTY, _SAVE_TIMER_RUNNING
    _SAVE_DIRTY = True
    if not _SAVE_TIMER_RUNNING:
        _SAVE_TIMER_RUNNING = True
        threading.Thread(target=_flush_store_bg, daemon=True, name="hc-cache-flush").start()


def get_cache_config() -> dict[str, Any]:
    with _LOCK:
        _load_locked()
        total_entries = sum(len(v) for v in _STORE.values())
        size_kb = round(CACHE_FILE.stat().st_size / 1024, 1) if CACHE_FILE.exists() else 0.0
        return {
            "max_cats_per_provider": int(_CFG["max_cats_per_provider"]),
            "ttl_seconds": int(_CFG["ttl_seconds"]),
            "non_pinned_refresh_cats": int(_CFG["non_pinned_refresh_cats"]),
            "daily_refresh_enabled": bool(_CFG["daily_refresh_enabled"]),
            "daily_refresh_hour": int(_CFG["daily_refresh_hour"]),
            "pinned_providers": list(_CFG["pinned_providers"]),
            "last_daily_refresh_date": str(_CFG["last_daily_refresh_date"]),
            "last_refresh_summary": dict(_CFG["last_refresh_summary"]),
            "cached_providers": len(_STORE),
            "cached_entries": total_entries,
            "disk_size_kb": size_kb,
        }


def is_provider_pinned(provider_id: str) -> bool:
    with _LOCK:
        _load_locked()
        return provider_id in _CFG["pinned_providers"]


def mark_daily_refresh_done(date_str: str, summary: dict[str, Any] | None = None) -> None:
    with _LOCK:
        _load_locked()
        _CFG["last_daily_refresh_date"] = str(date_str or "")
        if summary is not None:
            _CFG["last_refresh_summary"] = dict(summary)
        _save_cfg_locked()


def record_refresh_summary(summary: dict[str, Any]) -> None:
    with _LOCK:
        _load_locked()
        _CFG["last_refresh_summary"] = dict(summary)
        _save_cfg_locked()


def set_cache_config(
    max_cats_per_provider: int | None = None,
    ttl_seconds: int | None = None,
    non_pinned_refresh_cats: int | None = None,
    daily_refresh_enabled: bool | None = None,
    daily_refresh_hour: int | None = None,
    pinned_providers: list[str] | None = None,
) -> dict[str, Any]:
    with _LOCK:
        _load_locked()
        if max_cats_per_provider is not None:
            _CFG["max_cats_per_provider"] = max(1, min(int(max_cats_per_provider), 50))
        if ttl_seconds is not None:
            _CFG["ttl_seconds"] = max(60, min(int(ttl_seconds), 172800))
        if non_pinned_refresh_cats is not None:
            _CFG["non_pinned_refresh_cats"] = max(1, min(int(non_pinned_refresh_cats), 50))
        if daily_refresh_enabled is not None:
            _CFG["daily_refresh_enabled"] = bool(daily_refresh_enabled)
        if daily_refresh_hour is not None:
            _CFG["daily_refresh_hour"] = max(0, min(int(daily_refresh_hour), 23))
        if pinned_providers is not None:
            _CFG["pinned_providers"] = _clean_pinned(pinned_providers)
        _save_cfg_locked()

        # 立即按新上限裁剪非置顶组件的 LRU 条目（置顶组件保留全部分类）
        pinned_set = set(_CFG["pinned_providers"])
        limit = int(_CFG["max_cats_per_provider"])
        trimmed = False
        for pid, bucket in list(_STORE.items()):
            eff_limit = _PINNED_SAFETY_LIMIT if pid in pinned_set else limit
            if len(bucket) > eff_limit:
                ordered = sorted(bucket.items(), key=lambda kv: float(kv[1].get("last_access") or 0), reverse=True)
                _STORE[pid] = dict(ordered[:eff_limit])
                trimmed = True
        if trimmed:
            _save_store_locked()
    return get_cache_config()


def get_cached_browse(provider_id: str, category_id: str, page: int, allow_stale: bool = False) -> dict[str, Any] | None:
    """读取缓存的分类列表；命中时更新 LRU 访问时间。"""
    key = f"{category_id}::{page}"
    now = time.time()
    with _LOCK:
        _load_locked()
        bucket = _STORE.get(provider_id)
        if not bucket or key not in bucket:
            return None
        entry = bucket[key]
        age = now - float(entry.get("ts") or 0)
        if not allow_stale and age > float(_CFG["ttl_seconds"]):
            return None
        entry["last_access"] = now
        src = entry.get("data") or {}
        return {
            **src,
            "items": [dict(it) for it in (src.get("items") or [])],
            "cached": True,
            "cache_age_sec": int(age),
        }


def set_cached_browse(
    provider_id: str,
    category_id: str,
    page: int,
    data: dict[str, Any],
    keep_all: bool = False,
) -> None:
    """写入分类列表缓存；非置顶组件超出上限时按 LRU 自动淘汰最久未用分类。"""
    items = data.get("items") or []
    if not items:
        return
    key = f"{category_id}::{page}"
    now = time.time()
    with _LOCK:
        _load_locked()
        bucket = _STORE.setdefault(provider_id, {})
        bucket[key] = {
            "ts": now,
            "last_access": now,
            "data": {**data, "items": [dict(it) for it in items]},
        }
        is_pinned = keep_all or (provider_id in _CFG["pinned_providers"])
        limit = _PINNED_SAFETY_LIMIT if is_pinned else int(_CFG["max_cats_per_provider"])
        if len(bucket) > limit:
            ordered = sorted(bucket.items(), key=lambda kv: float(kv[1].get("last_access") or 0), reverse=True)
            _STORE[provider_id] = dict(ordered[:limit])
        _save_store_locked()


def clear_browse_cache(provider_id: str = "") -> dict[str, Any]:
    with _LOCK:
        _load_locked()
        if provider_id:
            _STORE.pop(provider_id, None)
        else:
            _STORE.clear()
        _save_store_locked()
    return get_cache_config()
