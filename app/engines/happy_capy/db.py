"""SQLite 状态存储：组件缓存、下载任务队列、按 组件+资源ID 去重记录。"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .config import DB_PATH, ensure_dirs

_LOCK = threading.Lock()


def _connect() -> sqlite3.Connection:
    ensure_dirs()
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db() -> None:
    """初始化数据库表结构。"""
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS providers_cache (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    version TEXT DEFAULT '',
                    capabilities TEXT DEFAULT '[]',
                    categories TEXT DEFAULT '[]',
                    is_live INTEGER DEFAULT 0,
                    updated_at INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider_id TEXT NOT NULL,
                    provider_title TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    category_title TEXT DEFAULT '',
                    poster_url TEXT DEFAULT '',
                    episode_index INTEGER DEFAULT 1,
                    episode_title TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'queued',
                    progress REAL DEFAULT 0,
                    speed TEXT DEFAULT '',
                    file_path TEXT DEFAULT '',
                    file_size INTEGER DEFAULT 0,
                    error_msg TEXT DEFAULT '',
                    log_tail TEXT DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    UNIQUE(provider_id, item_id, episode_index)
                );

                CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
                CREATE INDEX IF NOT EXISTS idx_tasks_provider_item ON tasks(provider_id, item_id);

                CREATE TABLE IF NOT EXISTS downloaded_items (
                    provider_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    title TEXT DEFAULT '',
                    file_path TEXT DEFAULT '',
                    file_size INTEGER DEFAULT 0,
                    downloaded_at INTEGER NOT NULL,
                    episode_count INTEGER DEFAULT 0,
                    latest_ep_count INTEGER DEFAULT 0,
                    last_checked_at INTEGER DEFAULT 0,
                    PRIMARY KEY(provider_id, item_id)
                );

                CREATE TABLE IF NOT EXISTS provider_health (
                    provider_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'unknown',
                    item_count INTEGER DEFAULT 0,
                    error_msg TEXT DEFAULT '',
                    checked_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS provider_prefs (
                    provider_id TEXT PRIMARY KEY,
                    use_proxy INTEGER DEFAULT 0,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS search_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    snap_key TEXT NOT NULL UNIQUE,
                    keyword TEXT NOT NULL,
                    scope TEXT NOT NULL DEFAULT 'all',
                    provider_ids TEXT NOT NULL DEFAULT '[]',
                    scope_label TEXT NOT NULL DEFAULT '',
                    min_score INTEGER DEFAULT 40,
                    item_count INTEGER DEFAULT 0,
                    filtered_low INTEGER DEFAULT 0,
                    total_provs INTEGER DEFAULT 0,
                    status_text TEXT DEFAULT '',
                    items_json TEXT NOT NULL DEFAULT '[]',
                    size_bytes INTEGER DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                """
            )
            # 兼容旧库：自动补齐追更所需的新字段
            cols = {r[1] for r in conn.execute("PRAGMA table_info(downloaded_items)").fetchall()}
            for col_name, col_def in (
                ("episode_count", "INTEGER DEFAULT 0"),
                ("latest_ep_count", "INTEGER DEFAULT 0"),
                ("last_checked_at", "INTEGER DEFAULT 0"),
            ):
                if col_name not in cols:
                    conn.execute(f"ALTER TABLE downloaded_items ADD COLUMN {col_name} {col_def}")
            t_cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            for col_name, col_def in (
                ("merge_enabled", "INTEGER DEFAULT 0"),
                ("merge_minutes", "INTEGER DEFAULT 60"),
                ("merge_mode", "TEXT DEFAULT 'duration'"),
                ("merge_value", "INTEGER DEFAULT 60"),
                ("max_episodes", "INTEGER DEFAULT 0"),
                ("max_file_mb", "INTEGER DEFAULT 0"),
            ):
                if col_name not in t_cols:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {col_name} {col_def}")
            conn.commit()
        finally:
            conn.close()


def save_providers(providers: list[dict[str, Any]]) -> None:
    """覆盖更新后端组件缓存。"""
    now = int(time.time())
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("DELETE FROM providers_cache")
            for p in providers:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO providers_cache
                    (id, title, version, capabilities, categories, is_live, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        p["id"],
                        p["title"],
                        p.get("version", ""),
                        json.dumps(p.get("capabilities", []), ensure_ascii=False),
                        json.dumps(p.get("categories", []), ensure_ascii=False),
                        1 if p.get("is_live") else 0,
                        now,
                    ),
                )
            conn.commit()
        finally:
            conn.close()


def load_providers() -> list[dict[str, Any]]:
    """读取缓存的后端组件列表（附带健康状态与代理勾选偏好）。"""
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                """
                SELECT p.*,
                       h.status AS health_status,
                       h.item_count AS health_count,
                       h.error_msg AS health_error,
                       h.checked_at AS health_checked_at,
                       COALESCE(pr.use_proxy, 0) AS use_proxy
                FROM providers_cache p
                LEFT JOIN provider_health h ON h.provider_id = p.id
                LEFT JOIN provider_prefs pr ON pr.provider_id = p.id
                ORDER BY p.is_live ASC, p.title COLLATE NOCASE ASC
                """
            ).fetchall()
            result: list[dict[str, Any]] = []
            for r in rows:
                result.append(
                    {
                        "id": r["id"],
                        "title": r["title"],
                        "version": r["version"],
                        "capabilities": json.loads(r["capabilities"] or "[]"),
                        "categories": json.loads(r["categories"] or "[]"),
                        "is_live": bool(r["is_live"]),
                        "updated_at": r["updated_at"],
                        "health_status": r["health_status"] or "unknown",
                        "health_count": int(r["health_count"] or 0),
                        "health_error": r["health_error"] or "",
                        "health_checked_at": int(r["health_checked_at"] or 0),
                        "use_proxy": bool(r["use_proxy"]),
                    }
                )
            return result
        finally:
            conn.close()


def save_provider_health(rows: list[dict[str, Any]]) -> None:
    """批量保存组件健康状态。"""
    now = int(time.time())
    with _LOCK:
        conn = _connect()
        try:
            for item in rows:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO provider_health
                    (provider_id, status, item_count, error_msg, checked_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        str(item["provider_id"]),
                        str(item["status"]),
                        int(item.get("item_count") or 0),
                        str(item.get("error_msg") or "")[:200],
                        now,
                    ),
                )
            conn.commit()
        finally:
            conn.close()


def set_provider_proxy(provider_id: str, use_proxy: bool) -> None:
    """保存某个组件是否勾选使用代理。"""
    now = int(time.time())
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO provider_prefs (provider_id, use_proxy, updated_at)
                VALUES (?, ?, ?)
                """,
                (str(provider_id), 1 if use_proxy else 0, now),
            )
            conn.commit()
        finally:
            conn.close()


def get_provider_proxy(provider_id: str) -> bool:
    """查询某个组件是否勾选使用代理。"""
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT use_proxy FROM provider_prefs WHERE provider_id = ?",
                (str(provider_id),),
            ).fetchone()
            return bool(row["use_proxy"]) if row else False
        finally:
            conn.close()


def get_downloaded_keys(provider_id: str | None = None) -> set[tuple[str, str]]:
    """获取已下载的 (provider_id, item_id) 集合。"""
    with _LOCK:
        conn = _connect()
        try:
            if provider_id:
                rows = conn.execute(
                    "SELECT provider_id, item_id FROM downloaded_items WHERE provider_id = ?",
                    (provider_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT provider_id, item_id FROM downloaded_items"
                ).fetchall()
            return {(r["provider_id"], r["item_id"]) for r in rows}
        finally:
            conn.close()


def get_active_keys() -> set[tuple[str, str]]:
    """获取正在排队或下载中的 (provider_id, item_id) 集合。"""
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT provider_id, item_id FROM tasks WHERE status IN ('queued', 'downloading', 'resolving')"
            ).fetchall()
            return {(r["provider_id"], r["item_id"]) for r in rows}
        finally:
            conn.close()


def count_local_episodes(file_path: str) -> int:
    """根据已下载路径统计本地集数（目录按视频文件数统计，单文件返回 1）。"""
    if not file_path:
        return 0
    try:
        fp = Path(file_path)
        if not fp.exists():
            return 0
        if fp.is_dir():
            manifest = fp / ".merge_manifest.json"
            if manifest.is_file():
                try:
                    m_data = json.loads(manifest.read_text(encoding="utf-8"))
                    orig = int(m_data.get("original_ep_count") or 0)
                    if orig > 0:
                        return orig
                except Exception:
                    pass
            # 合并卷文件名自带集数范围（S01E001-E007 = 7 集，兼容旧 E001-E007），无需 .merge_manifest.json
            total = 0
            for f in fp.iterdir():
                if not (f.is_file() and f.suffix.lower() in (".mp4", ".mkv", ".ts", ".mov", ".webm") and f.stat().st_size > 4096):
                    continue
                from .naming import parse_episode_filename
                parsed = parse_episode_filename(f.name)
                if parsed:
                    total += parsed[2] - parsed[1] + 1
                else:
                    total += 1
            return total
        return 1 if fp.stat().st_size > 4096 else 0
    except Exception:
        return 0


def get_downloaded_map(provider_id: str | None = None) -> dict[tuple[str, str], dict[str, Any]]:
    """获取已下载记录映射（含本地已下集数与远端最新集数）。"""
    with _LOCK:
        conn = _connect()
        try:
            if provider_id:
                rows = conn.execute(
                    "SELECT provider_id, item_id, title, file_path, episode_count, latest_ep_count, last_checked_at "
                    "FROM downloaded_items WHERE provider_id = ?",
                    (provider_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT provider_id, item_id, title, file_path, episode_count, latest_ep_count, last_checked_at "
                    "FROM downloaded_items"
                ).fetchall()
            out: dict[tuple[str, str], dict[str, Any]] = {}
            to_backfill: list[tuple[int, str, str]] = []
            for r in rows:
                ep_cnt = int(r["episode_count"] or 0)
                if ep_cnt <= 0 and r["file_path"]:
                    ep_cnt = count_local_episodes(str(r["file_path"]))
                    if ep_cnt > 0:
                        to_backfill.append((ep_cnt, r["provider_id"], r["item_id"]))
                out[(r["provider_id"], r["item_id"])] = {
                    "title": r["title"] or "",
                    "file_path": r["file_path"] or "",
                    "episode_count": ep_cnt,
                    "latest_ep_count": int(r["latest_ep_count"] or 0),
                    "last_checked_at": int(r["last_checked_at"] or 0),
                }
            if to_backfill:
                conn.executemany(
                    "UPDATE downloaded_items SET episode_count = ? WHERE provider_id = ? AND item_id = ?",
                    to_backfill,
                )
                conn.commit()
            return out
        finally:
            conn.close()


def list_downloaded_items(provider_id: str | None = None) -> list[dict[str, Any]]:
    """列出已下载记录（用于追更巡检）。"""
    dmap = get_downloaded_map(provider_id)
    return [{"provider_id": k[0], "item_id": k[1], **v} for k, v in dmap.items()]


def update_latest_ep_count(provider_id: str, item_id: str, latest_ep_count: int) -> None:
    """更新某已下载资源的远端最新集数与检查时间。"""
    now = int(time.time())
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE downloaded_items SET latest_ep_count = ?, last_checked_at = ? "
                "WHERE provider_id = ? AND item_id = ?",
                (int(latest_ep_count), now, str(provider_id), str(item_id)),
            )
            conn.commit()
        finally:
            conn.close()


def mark_downloaded(
    provider_id: str,
    item_id: str,
    title: str,
    file_path: str,
    file_size: int,
    episode_count: int = 0,
) -> None:
    """记录已下载项（按 组件+资源ID 去重，并记录已下载集数）。"""
    now = int(time.time())
    ep_cnt = int(episode_count or 0) or count_local_episodes(file_path)
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO downloaded_items
                (provider_id, item_id, title, file_path, file_size, downloaded_at, episode_count, latest_ep_count, last_checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, MAX(?, COALESCE((SELECT latest_ep_count FROM downloaded_items WHERE provider_id=? AND item_id=?), 0)), ?)
                """,
                (provider_id, item_id, title, file_path, file_size, now, ep_cnt, ep_cnt, provider_id, item_id, now),
            )
            conn.commit()
        finally:
            conn.close()


def get_downloaded_record(provider_id: str, item_id: str) -> dict[str, Any] | None:
    """查询单条已下载记录，并校验本地文件是否真实有效存在。"""
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT * FROM downloaded_items WHERE provider_id = ? AND item_id = ?",
                (str(provider_id), str(item_id)),
            ).fetchone()
            if not row:
                return None
            rec = dict(row)
        finally:
            conn.close()
    fp = Path(str(rec.get("file_path") or ""))
    if fp and fp.exists():
        return rec
    return None


def enqueue_task(item: dict[str, Any]) -> tuple[int | None, str]:
    """将资源加入下载队列。返回 (task_id, reason)。"""
    provider_id = str(item["provider_id"])
    item_id = str(item["item_id"])
    episode_index = int(item.get("episode_index", 1) or 1)
    now = int(time.time())

    # 仅在同组件+同ID且本地文件确认仍存在时才跳过（严谨防误跳）
    done_rec = get_downloaded_record(provider_id, item_id)
    if done_rec and not item.get("force"):
        return None, "already_downloaded"

    with _LOCK:
        conn = _connect()
        try:

            existing = conn.execute(
                "SELECT id, status FROM tasks WHERE provider_id = ? AND item_id = ? AND episode_index = ?",
                (provider_id, item_id, episode_index),
            ).fetchone()
            if existing:
                if existing["status"] in ("queued", "resolving", "downloading"):
                    return existing["id"], "already_active"
                # 失败/取消/完成（force）允许重入队列
                conn.execute(
                    """
                    UPDATE tasks
                    SET status='queued', progress=0, speed='', error_msg='', log_tail='',
                        title=?, category_title=?, merge_enabled=?, merge_minutes=?, merge_mode=?, merge_value=?, max_episodes=?, max_file_mb=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        item.get("title", ""),
                        item.get("category_title", ""),
                        1 if item.get("merge_enabled") else 0,
                        max(1, min(int(item.get("merge_minutes") or 60), 360)),
                        str(item.get("merge_mode") or "duration"),
                        max(1, min(int(item.get("merge_value") or item.get("merge_minutes") or 60), 5000)),
                        max(0, int(item.get("max_episodes") or 0)),
                        max(0, min(int(item.get("max_file_mb") or 0), 102400)),
                        now,
                        existing["id"],
                    ),
                )
                conn.commit()
                return existing["id"], "requeued"

            cur = conn.execute(
                """
                INSERT INTO tasks
                (provider_id, provider_title, item_id, title, category_title, poster_url,
                 episode_index, episode_title, merge_enabled, merge_minutes, merge_mode, merge_value, max_episodes, max_file_mb,
                 status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (
                    provider_id,
                    item.get("provider_title", provider_id),
                    item_id,
                    item.get("title", item_id),
                    item.get("category_title", ""),
                    item.get("poster_url", ""),
                    episode_index,
                    item.get("episode_title", ""),
                    1 if item.get("merge_enabled") else 0,
                    max(1, min(int(item.get("merge_minutes") or 60), 360)),
                    str(item.get("merge_mode") or "duration"),
                    max(1, min(int(item.get("merge_value") or item.get("merge_minutes") or 60), 5000)),
                    max(0, int(item.get("max_episodes") or 0)),
                    max(0, min(int(item.get("max_file_mb") or 0), 102400)),
                    now,
                    now,
                ),
            )
            conn.commit()
            return int(cur.lastrowid), "enqueued"
        finally:
            conn.close()


def update_task(task_id: int, **fields: Any) -> None:
    """更新任务字段。"""
    if not fields:
        return
    fields["updated_at"] = int(time.time())
    cols = ", ".join(f"{k} = ?" for k in fields.keys())
    vals = list(fields.values()) + [task_id]
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(f"UPDATE tasks SET {cols} WHERE id = ?", vals)
            conn.commit()
        finally:
            conn.close()


def get_task(task_id: int) -> dict[str, Any] | None:
    """读取单个任务。"""
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def list_tasks(status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    """列出下载任务。"""
    with _LOCK:
        conn = _connect()
        try:
            if status and status != "all":
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tasks ORDER BY CASE status "
                    "WHEN 'downloading' THEN 0 WHEN 'resolving' THEN 1 "
                    "WHEN 'queued' THEN 2 WHEN 'failed' THEN 3 "
                    "ELSE 4 END, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def fetch_next_queued(limit: int = 1) -> list[dict[str, Any]]:
    """取出待下载任务并立即标记为 resolving。"""
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE status = 'queued' ORDER BY id ASC LIMIT ?",
                (limit,),
            ).fetchall()
            result: list[dict[str, Any]] = []
            now = int(time.time())
            for r in rows:
                conn.execute(
                    "UPDATE tasks SET status='resolving', updated_at=? WHERE id=?",
                    (now, r["id"]),
                )
                d = dict(r)
                d["status"] = "resolving"
                result.append(d)
            conn.commit()
            return result
        finally:
            conn.close()


def reset_interrupted_tasks() -> None:
    """容器启动时将上次中断的任务重置回 queued。"""
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE tasks SET status='queued', speed='', updated_at=? "
                "WHERE status IN ('resolving', 'downloading')",
                (int(time.time()),),
            )
            conn.commit()
        finally:
            conn.close()


def delete_downloaded_record(provider_id: str, item_id: str) -> None:
    """删除单条已下载去重记录（用于删除任务连带删文件后允许重新下载）。"""
    if not provider_id or not item_id:
        return
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "DELETE FROM downloaded_items WHERE provider_id = ? AND item_id = ?",
                (str(provider_id), str(item_id)),
            )
            conn.commit()
        finally:
            conn.close()


def delete_task(task_id: int) -> None:
    """删除任务记录（不删已下载文件）。"""
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            conn.commit()
        finally:
            conn.close()


def clear_finished_tasks() -> int:
    """清理已完成/已取消的任务记录。"""
    with _LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "DELETE FROM tasks WHERE status IN ('completed', 'canceled')"
            )
            conn.commit()
            return int(cur.rowcount)
        finally:
            conn.close()


def clear_queued_tasks() -> int:
    """一键清空所有排队中（queued）任务，不影响已完成或正在下载的任务。"""
    with _LOCK:
        conn = _connect()
        try:
            cur = conn.execute("DELETE FROM tasks WHERE status = 'queued'")
            conn.commit()
            return int(cur.rowcount)
        finally:
            conn.close()


def get_stats() -> dict[str, int]:
    """统计任务状态数量。"""
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT status, COUNT(*) as cnt FROM tasks GROUP BY status"
            ).fetchall()
            counts = {r["status"]: int(r["cnt"]) for r in rows}
            dedup_cnt = conn.execute(
                "SELECT COUNT(*) FROM downloaded_items"
            ).fetchone()[0]
            counts["dedup_total"] = int(dedup_cnt)
            return counts
        finally:
            conn.close()


def _make_snap_key(keyword: str, scope: str, provider_ids: list[str], min_score: int) -> str:
    pids = ",".join(sorted(str(x) for x in (provider_ids or [])))
    return f"{str(keyword or '').strip().lower()}|{scope}|{pids}|{int(min_score or 0)}"


def save_search_snapshot(
    keyword: str,
    scope: str,
    provider_ids: list[str],
    scope_label: str,
    min_score: int,
    items: list[dict[str, Any]],
    filtered_low: int,
    total_provs: int,
    status_text: str,
) -> int:
    """保存或更新一条永久搜索快照（仅存文本元数据，单条约数十 KB）。"""
    now = int(time.time())
    kw = str(keyword or "").strip()
    if not kw or not items:
        return 0
    pids_sorted = sorted(str(x) for x in (provider_ids or []))
    snap_key = _make_snap_key(kw, scope, pids_sorted, min_score)
    items_json = json.dumps(items, ensure_ascii=False)
    size_bytes = len(items_json.encode("utf-8"))
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO search_snapshots (
                    snap_key, keyword, scope, provider_ids, scope_label, min_score,
                    item_count, filtered_low, total_provs, status_text, items_json,
                    size_bytes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(snap_key) DO UPDATE SET
                    scope_label = excluded.scope_label,
                    item_count = excluded.item_count,
                    filtered_low = excluded.filtered_low,
                    total_provs = excluded.total_provs,
                    status_text = excluded.status_text,
                    items_json = excluded.items_json,
                    size_bytes = excluded.size_bytes,
                    updated_at = excluded.updated_at
                """,
                (
                    snap_key, kw, scope, json.dumps(pids_sorted, ensure_ascii=False),
                    scope_label, int(min_score or 0), len(items), int(filtered_low or 0),
                    int(total_provs or 0), status_text, items_json, size_bytes, now, now,
                ),
            )
            row = conn.execute(
                "SELECT id FROM search_snapshots WHERE snap_key = ?", (snap_key,)
            ).fetchone()
            conn.commit()
            return int(row["id"]) if row else 0
        finally:
            conn.close()


def list_search_snapshots(limit: int = 200) -> dict[str, Any]:
    """返回搜索快照目录列表（不含大 JSON 正文）及总占用空间。"""
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                """
                SELECT id, keyword, scope, provider_ids, scope_label, min_score,
                       item_count, filtered_low, total_provs, status_text,
                       size_bytes, created_at, updated_at
                FROM search_snapshots
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (max(1, min(500, int(limit or 200))),),
            ).fetchall()
            tot_row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS sz FROM search_snapshots"
            ).fetchone()
            items = []
            for r in rows:
                d = dict(r)
                try:
                    d["provider_ids"] = json.loads(d.get("provider_ids") or "[]")
                except Exception:
                    d["provider_ids"] = []
                d["size_kb"] = round(int(d.get("size_bytes") or 0) / 1024.0, 1)
                items.append(d)
            total_bytes = int(tot_row["sz"] or 0) if tot_row else 0
            return {
                "snapshots": items,
                "count": int(tot_row["cnt"] or 0) if tot_row else len(items),
                "total_size_kb": round(total_bytes / 1024.0, 1),
            }
        finally:
            conn.close()


def get_search_snapshot(snap_id: int) -> dict[str, Any] | None:
    """按 ID 读取某条快照完整结果。"""
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT * FROM search_snapshots WHERE id = ?", (int(snap_id),)
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            try:
                d["provider_ids"] = json.loads(d.get("provider_ids") or "[]")
            except Exception:
                d["provider_ids"] = []
            try:
                d["items"] = json.loads(d.pop("items_json", "[]") or "[]")
            except Exception:
                d["items"] = []
            d["size_kb"] = round(int(d.get("size_bytes") or 0) / 1024.0, 1)
            return d
        finally:
            conn.close()


def find_search_snapshot(
    keyword: str, scope: str, provider_ids: list[str], min_score: int
) -> dict[str, Any] | None:
    """按条件精确查找已有快照（不含正文则先查元数据，命中直接返回完整数据）。"""
    snap_key = _make_snap_key(keyword, scope, provider_ids, min_score)
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT id FROM search_snapshots WHERE snap_key = ?", (snap_key,)
            ).fetchone()
            if not row:
                return None
            sid = int(row["id"])
        finally:
            conn.close()
    return get_search_snapshot(sid)


def delete_search_snapshot(snap_id: int) -> bool:
    """删除单条搜索快照。"""
    with _LOCK:
        conn = _connect()
        try:
            cur = conn.execute("DELETE FROM search_snapshots WHERE id = ?", (int(snap_id),))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


def clear_search_snapshots() -> int:
    """清空全部搜索快照。"""
    with _LOCK:
        conn = _connect()
        try:
            cur = conn.execute("DELETE FROM search_snapshots")
            conn.commit()
            return int(cur.rowcount or 0)
        finally:
            conn.close()

