"""有声书 / 播客搜索模块（Apple Podcasts/iTunes 公开 API + 复用 B站搜索）。"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any
from urllib.parse import urlencode

import httpx

from app.core.config import load_global_settings
from app.engines.video_subs import search as vs_search
from . import service as svc

_CACHE_LOCK = threading.Lock()
_CACHE: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
_CACHE_TTL = 30.0
_CACHE_MAX = 80


def _search_itunes(query: str, limit: int = 12) -> dict[str, Any]:
    """调用 Apple Podcasts / iTunes 公开 Search API，免 Key 直接返回 RSS。"""
    params = {
        "media": "podcast",
        "entity": "podcast",
        "term": query,
        "limit": max(1, min(limit, 25)),
        "country": "CN",
    }
    url = f"https://itunes.apple.com/search?{urlencode(params)}"
    headers = {"User-Agent": "Mozilla/5.0 (compatible; MediaDownloader/1.22)"}
    settings = load_global_settings(include_secrets=True)
    proxy_url = str(settings.get("proxy_url") or "").strip() or None

    data: dict[str, Any] | None = None
    last_err = ""
    # 先尝试直连，失败且有代理时自动回退代理
    attempts = [None, proxy_url] if proxy_url else [None]
    for p in attempts:
        try:
            with httpx.Client(timeout=10.0, follow_redirects=True, proxy=p, trust_env=False) as client:
                r = client.get(url, headers=headers)
                if r.status_code == 200:
                    data = r.json()
                    break
                last_err = f"HTTP {r.status_code}"
        except Exception as exc:
            last_err = str(exc)

    if data is None:
        return {"items": [], "error": f"iTunes 搜索失败: {last_err}"}

    items: list[dict[str, Any]] = []
    for row in data.get("results") or []:
        feed_url = str(row.get("feedUrl") or "").strip()
        if not feed_url:
            continue
        title = str(row.get("collectionName") or row.get("trackName") or "").strip()
        author = str(row.get("artistName") or "").strip()
        cover = str(row.get("artworkUrl600") or row.get("artworkUrl100") or "").strip()
        genre = str(row.get("primaryGenreName") or "").strip()
        ep_cnt = int(row.get("trackCount") or 0)
        items.append({
            "source": "itunes",
            "id": f"it_{row.get('collectionId') or hash(feed_url)}",
            "title": title or feed_url,
            "author": author,
            "cover": cover,
            "url": feed_url,
            "meta_extra": " · ".join(x for x in [genre, f"{ep_cnt}集" if ep_cnt > 0 else ""] if x),
        })
    return {"items": items, "error": ""}


def _search_bili_audio(query: str, limit: int = 8) -> dict[str, Any]:
    res = vs_search._search_bilibili(query, kind="video", sort="default", page=1, limit=limit)
    items: list[dict[str, Any]] = []
    for it in res.get("items") or []:
        extra = " · ".join(x for x in [it.get("duration") or "", it.get("views") or ""] if x)
        items.append({
            "source": "bilibili",
            "id": f"ba_{it.get('id')}",
            "title": it.get("title") or "",
            "author": it.get("author") or "",
            "cover": it.get("cover") or "",
            "url": it.get("url") or "",
            "meta_extra": extra,
        })
    return {"items": items, "error": str(res.get("error") or "")}


def _annotate_subs(items: list[dict[str, Any]]) -> None:
    with svc.STATE_LOCK:
        sub_urls = {str(s.get("url") or "").rstrip("/") for s in (svc.SUBS_STATE.get("items") or [])}
    for it in items:
        it["is_subscribed"] = str(it.get("url") or "").rstrip("/") in sub_urls


def search_podcasts(query: str, source: str = "all", limit: int = 12) -> dict[str, Any]:
    q = (query or "").strip()
    if not q:
        return {"query": "", "items": [], "errors": {}, "cached": False}
    src = source if source in ("all", "itunes", "bilibili") else "all"
    lim = max(1, min(int(limit or 12), 25))
    key = f"{src}|{lim}|{q.lower()}"
    now = time.time()

    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and (now - hit[0]) < _CACHE_TTL:
            _CACHE.move_to_end(key)
            out = dict(hit[1])
            copied = [dict(x) for x in out["items"]]
            _annotate_subs(copied)
            out["items"] = copied
            out["cached"] = True
            return out

    it_res: dict[str, Any] = {"items": [], "error": ""}
    bi_res: dict[str, Any] = {"items": [], "error": ""}
    threads: list[threading.Thread] = []

    if src in ("all", "itunes"):
        def _t1() -> None:
            nonlocal it_res
            it_res = _search_itunes(q, limit=lim)
        t = threading.Thread(target=_t1, daemon=True)
        threads.append(t)
        t.start()

    if src in ("all", "bilibili"):
        def _t2() -> None:
            nonlocal bi_res
            bi_res = _search_bili_audio(q, limit=min(lim, 10))
        t = threading.Thread(target=_t2, daemon=True)
        threads.append(t)
        t.start()

    for t in threads:
        t.join(timeout=18.0)

    merged = list(it_res["items"]) + list(bi_res["items"])
    errors: dict[str, str] = {}
    if it_res.get("error"):
        errors["itunes"] = it_res["error"]
    if bi_res.get("error"):
        errors["bilibili"] = bi_res["error"]

    result = {"query": q, "source": src, "items": merged, "errors": errors, "cached": False}
    if merged:
        with _CACHE_LOCK:
            _CACHE[key] = (now, result)
            _CACHE.move_to_end(key)
            while len(_CACHE) > _CACHE_MAX:
                _CACHE.popitem(last=False)

    out_items = [dict(x) for x in merged]
    _annotate_subs(out_items)
    result["items"] = out_items
    return result
