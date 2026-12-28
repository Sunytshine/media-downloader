"""Happy Capy 缓存批量刷新与每日定时刷新调度器。

规则：
- 置顶组件：刷新全部分类（第 1 页）
- 非置顶组件：刷新前 N 类（默认 5，可配置）
- 单组件刷新：刷新当前组件全部分类（第 1 页）
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any

from .browse_cache import (
    get_cache_config,
    mark_daily_refresh_done,
    record_refresh_summary,
    set_cached_browse,
)
from .client import HappyCapyClient
from .config import load_settings
from .db import get_provider_proxy, load_providers, save_provider_health

_STATE: dict[str, Any] = {
    "running": False,
    "scope": "",
    "target_provider_id": "",
    "target_provider_title": "",
    "total_providers": 0,
    "done_providers": 0,
    "total_cats": 0,
    "done_cats": 0,
    "ok_cats": 0,
    "fail_cats": 0,
    "current": "",
    "started_at": 0.0,
    "finished_at": 0.0,
    "error": "",
}
_ACTIVE_TASK: asyncio.Task[None] | None = None
_SCHED_TASK: asyncio.Task[None] | None = None
_STOP_EVENT: asyncio.Event | None = None


def _extract_categories(provider: dict[str, Any]) -> list[dict[str, str]]:
    """提取组件分类列表并按 id 去重；无分类时回退为 __home__。"""
    raw_cats = provider.get("categories") or []
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for c in raw_cats:
        cid = str((c or {}).get("id") or "").strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        out.append({"id": cid, "title": str((c or {}).get("title") or cid)})
    if not out:
        out.append({"id": "__home__", "title": "首页"})
    return out


def get_refresh_status() -> dict[str, Any]:
    cfg = get_cache_config()
    return {
        **_STATE,
        "daily_refresh_enabled": cfg["daily_refresh_enabled"],
        "daily_refresh_hour": cfg["daily_refresh_hour"],
        "non_pinned_refresh_cats": cfg["non_pinned_refresh_cats"],
        "last_daily_refresh_date": cfg["last_daily_refresh_date"],
        "last_refresh_summary": cfg["last_refresh_summary"],
    }


async def _run_refresh(scope: str, provider_id: str = "") -> None:
    started = time.time()
    cfg = get_cache_config()
    pinned_set = set(cfg["pinned_providers"])
    non_pinned_n = int(cfg["non_pinned_refresh_cats"])
    providers = load_providers()
    settings = load_settings()

    if scope == "single":
        targets = [p for p in providers if p.get("id") == provider_id]
        target_title = targets[0]["title"] if targets else provider_id
    else:
        targets = list(providers)
        target_title = ""

    plan: list[tuple[dict[str, Any], list[dict[str, str]], bool]] = []
    total_cats = 0
    for p in targets:
        pid = str(p.get("id") or "")
        cats = _extract_categories(p)
        is_all = (scope == "single") or (pid in pinned_set)
        selected = cats if is_all else cats[:non_pinned_n]
        plan.append((p, selected, is_all))
        total_cats += len(selected)

    _STATE.update(
        {
            "running": True,
            "scope": scope,
            "target_provider_id": provider_id if scope == "single" else "",
            "target_provider_title": target_title,
            "total_providers": len(plan),
            "done_providers": 0,
            "total_cats": total_cats,
            "done_cats": 0,
            "ok_cats": 0,
            "fail_cats": 0,
            "current": "准备刷新...",
            "started_at": started,
            "finished_at": 0.0,
            "error": "",
        }
    )

    try:
        if not plan:
            _STATE["error"] = "未找到可刷新的组件"
            return

        client = HappyCapyClient(settings["widgets_url"], timeout=15.0)
        sem = asyncio.Semaphore(3)
        proxy_base = str(settings.get("proxy_url") or "")

        for p, selected, keep_all in plan:
            pid = str(p.get("id") or "")
            ptitle = str(p.get("title") or pid)
            use_proxy = get_provider_proxy(pid)
            proxy_url = proxy_base if (use_proxy and proxy_base) else None

            ok_cnt_p = 0
            empty_cnt_p = 0
            max_items_p = 0
            last_err_p = ""

            async def _fetch_cat(cat: dict[str, str]) -> None:
                nonlocal ok_cnt_p, empty_cnt_p, max_items_p, last_err_p
                cid = cat["id"]
                ctitle = cat["title"]
                async with sem:
                    _STATE["current"] = f"{ptitle} · {ctitle}"
                    try:
                        res = await client.browse(
                            pid, ptitle, cid, ctitle, 1, proxy_url=proxy_url
                        )
                        items = (res or {}).get("items") or []
                        if items:
                            set_cached_browse(pid, cid, 1, res, keep_all=keep_all)
                            _STATE["ok_cats"] += 1
                            ok_cnt_p += 1
                            if len(items) > max_items_p:
                                max_items_p = len(items)
                        else:
                            _STATE["fail_cats"] += 1
                            empty_cnt_p += 1
                    except Exception as exc:
                        _STATE["fail_cats"] += 1
                        last_err_p = f"{type(exc).__name__}: {exc}".strip(": ")[:180]
                    finally:
                        _STATE["done_cats"] += 1

            await asyncio.gather(*[_fetch_cat(c) for c in selected])
            # 顺手同步更新组件健康状态（零额外网络请求，与「检测状态」一致）
            if ok_cnt_p > 0:
                p_status, p_err = "ok", ""
            elif empty_cnt_p > 0:
                p_status, p_err = "empty", "返回空列表"
            else:
                p_status, p_err = "error", last_err_p or "请求失败"
            try:
                await asyncio.to_thread(
                    save_provider_health,
                    [{
                        "provider_id": pid,
                        "status": p_status,
                        "item_count": max_items_p,
                        "error_msg": p_err,
                    }],
                )
            except Exception:
                pass
            _STATE["done_providers"] += 1
    except asyncio.CancelledError:
        _STATE["error"] = "刷新任务已取消"
        raise
    except Exception as exc:
        _STATE["error"] = str(exc)
    finally:
        finished = time.time()
        _STATE["running"] = False
        _STATE["finished_at"] = finished
        _STATE["current"] = ""
        summary = {
            "scope": scope,
            "target_provider_id": provider_id if scope == "single" else "",
            "target_provider_title": target_title,
            "total_providers": int(_STATE["total_providers"]),
            "total_cats": int(_STATE["total_cats"]),
            "ok_cats": int(_STATE["ok_cats"]),
            "fail_cats": int(_STATE["fail_cats"]),
            "duration_sec": round(max(0.0, finished - started), 1),
            "finished_at": int(finished),
        }
        if scope == "daily":
            today = datetime.now().strftime("%Y-%m-%d")
            mark_daily_refresh_done(today, summary)
            print(
                f"[HC-CACHE] {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} 每日缓存刷新完成："
                f"{summary['total_providers']} 个组件 · 成功 {summary['ok_cats']}/{summary['total_cats']} 类 · "
                f"耗时 {summary['duration_sec']}s",
                flush=True,
            )
        else:
            record_refresh_summary(summary)


def start_refresh(scope: str = "all", provider_id: str = "") -> dict[str, Any]:
    """异步启动缓存刷新任务；已有任务在跑时直接返回当前进度。"""
    global _ACTIVE_TASK
    norm_scope = scope if scope in ("all", "single", "daily") else "all"
    if _STATE["running"] and _ACTIVE_TASK and not _ACTIVE_TASK.done():
        return {"started": False, "already_running": True, "status": get_refresh_status()}
    if norm_scope == "single" and not (provider_id or "").strip():
        return {"started": False, "error": "请指定需要刷新的组件 ID", "status": get_refresh_status()}
    _ACTIVE_TASK = asyncio.create_task(_run_refresh(norm_scope, (provider_id or "").strip()))
    return {"started": True, "already_running": False, "status": get_refresh_status()}


async def _scheduler_loop(stop_event: asyncio.Event) -> None:
    """每 60 秒检查一次：到达每日设定小时且当天未执行时，自动按规则刷新缓存。"""
    while not stop_event.is_set():
        try:
            cfg = get_cache_config()
            if cfg["daily_refresh_enabled"] and not _STATE["running"]:
                now = datetime.now()
                today = now.strftime("%Y-%m-%d")
                if now.hour == int(cfg["daily_refresh_hour"]) and cfg["last_daily_refresh_date"] != today:
                    print(
                        f"[HC-CACHE] {now.strftime('%Y-%m-%d %H:%M:%S')} 触发每日定时缓存刷新"
                        f"（置顶 {len(cfg['pinned_providers'])} 个全类 / 非置顶前 {cfg['non_pinned_refresh_cats']} 类）",
                        flush=True,
                    )
                    # 先占位记录当天日期，避免异常情况下反复触发
                    mark_daily_refresh_done(today)
                    start_refresh(scope="daily")
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=60.0)
        except asyncio.TimeoutError:
            continue


def start_scheduler() -> None:
    """启动每日缓存刷新后台调度器。"""
    global _SCHED_TASK, _STOP_EVENT
    if _SCHED_TASK and not _SCHED_TASK.done():
        return
    _STOP_EVENT = asyncio.Event()
    _SCHED_TASK = asyncio.create_task(_scheduler_loop(_STOP_EVENT))


async def stop_scheduler() -> None:
    """优雅停止定时调度器与正在执行的刷新任务。"""
    global _SCHED_TASK, _STOP_EVENT, _ACTIVE_TASK
    if _STOP_EVENT:
        _STOP_EVENT.set()
    if _SCHED_TASK and not _SCHED_TASK.done():
        _SCHED_TASK.cancel()
        try:
            await _SCHED_TASK
        except Exception:
            pass
    _SCHED_TASK = None
    if _ACTIVE_TASK and not _ACTIVE_TASK.done():
        _ACTIVE_TASK.cancel()
        try:
            await _ACTIVE_TASK
        except Exception:
            pass
    _ACTIVE_TASK = None
