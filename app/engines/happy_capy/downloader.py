"""后台下载调度器：调用 N_m3u8DL-RE / ffmpeg / HTTP 直连下载（代理跟随后端）。"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx

from app.core.media_meta import consolidate_same_title, unique_dest_path, unique_dir_path

from .client import HappyCapyClient
from .config import DOWNLOAD_DIR, load_settings
from .db import (
    fetch_next_queued,
    get_downloaded_record,
    get_provider_proxy,
    mark_downloaded,
    reset_interrupted_tasks,
    update_task,
)

_INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)%")
_SPEED_RE = re.compile(r"(\d+(?:\.\d+)?\s*(?:KB|MB|GB|B)/s)", re.IGNORECASE)


def sanitize_name(name: str, max_len: int = 120) -> str:
    """清洗非法文件名字符。"""
    cleaned = _INVALID_CHARS.sub(" ", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = "untitled"
    return cleaned[:max_len].rstrip(" .")


def build_output_dir(
    provider_title: str,
    category_title: str,
    folder_template: str,
) -> Path:
    """根据模板构建目标保存目录（搜索来源统一回落到组件根目录/原分类，不建搜索关键词碎片目录）。"""
    if folder_template in ("flat", "show_season"):
        return DOWNLOAD_DIR
    p_dir = sanitize_name(provider_title, 60)
    if folder_template == "provider" or not category_title:
        return DOWNLOAD_DIR / p_dir
    clean_cat = category_title.strip()
    if clean_cat.startswith(("搜索:", "搜索-")):
        # 搜索结果不建“搜索-关键词”子目录，优先回落到组件默认分类目录
        return DOWNLOAD_DIR / p_dir / "推荐 最新"
    c_dir = sanitize_name(clean_cat.replace(":", "-"), 60)
    return DOWNLOAD_DIR / p_dir / c_dir


def build_series_root(provider_title: str, folder_template: str) -> Path:
    """根据目录保存模板决定剧集根目录：show_season/flat 去掉组件层，其余保留组件层。"""
    if folder_template in ("show_season", "flat"):
        return DOWNLOAD_DIR
    return DOWNLOAD_DIR / sanitize_name(provider_title, 60)


_MEDIA_EXTS = frozenset({
    ".mp4", ".mkv", ".mov", ".m4v", ".ts", ".webm", ".flv", ".avi",
    ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".wav",
})


def _is_season_dir_name(name: str) -> bool:
    return name.strip().lower().startswith("season ")


def _dir_has_only_metadata(d: Path) -> bool:
    """判断目录中是否已无任何子目录和音视频文件（仅剩空目录或 nfo/海报等元数据）。"""
    try:
        for child in d.iterdir():
            if child.is_dir():
                return False
            if child.suffix.lower() in _MEDIA_EXTS:
                return False
        return True
    except OSError:
        return False


def delete_task_media(file_path: str, download_root: Path | None = None) -> dict[str, Any]:
    """安全删除任务对应的本地文件或季/剧集目录（绝不越界删除下载根目录或组件根目录）。"""
    raw = (file_path or "").strip()
    if not raw:
        return {"deleted": False, "path": "", "reason": "no_path"}
    root = (download_root or DOWNLOAD_DIR).resolve()
    try:
        target = Path(raw).resolve()
    except OSError as exc:
        return {"deleted": False, "path": raw, "reason": f"invalid_path:{exc}"}

    if target == root or root not in target.parents:
        return {"deleted": False, "path": str(target), "reason": "outside_root"}
    if target == root / "搜索":
        return {"deleted": False, "path": str(target), "reason": "protected_path"}
    if not target.exists():
        return {"deleted": False, "path": str(target), "reason": "not_found"}

    deleted_path = str(target)
    try:
        if target.is_dir():
            # 防护：如果直接指向 DOWNLOAD_DIR 的一级子目录且内部包含非 Season 子目录，视为组件根目录，拒绝整目录删除
            if target.parent == root and not _is_season_dir_name(target.name):
                has_non_season_subdir = any(
                    c.is_dir() and not _is_season_dir_name(c.name)
                    for c in target.iterdir()
                )
                if has_non_season_subdir:
                    return {"deleted": False, "path": str(target), "reason": "protected_provider_root"}
            shutil.rmtree(target)
            # 若删的是 Season XX 季目录，且其父剧集目录已无其他季和音视频文件，一并清理剧集目录
            parent = target.parent
            if (
                _is_season_dir_name(target.name)
                and parent != root
                and root in parent.parents
                and parent.is_dir()
                and _dir_has_only_metadata(parent)
            ):
                shutil.rmtree(parent)
                deleted_path = str(parent)
        else:
            target.unlink(missing_ok=True)
            nfo = target.with_suffix(".nfo")
            if nfo.is_file():
                nfo.unlink(missing_ok=True)
            parent = target.parent
            if (
                _is_season_dir_name(parent.name)
                and parent != root
                and root in parent.parents
                and parent.is_dir()
                and _dir_has_only_metadata(parent)
            ):
                shutil.rmtree(parent)
                deleted_path = str(parent)
                grand = parent.parent
                if (
                    grand != root
                    and root in grand.parents
                    and grand.is_dir()
                    and _dir_has_only_metadata(grand)
                ):
                    shutil.rmtree(grand)
                    deleted_path = str(grand)
        return {"deleted": True, "path": deleted_path, "reason": "ok"}
    except OSError as exc:
        return {"deleted": False, "path": str(target), "reason": f"os_error:{exc}"}


def is_from_search(category_title: str) -> bool:
    """判断任务是否来自搜索结果。"""
    c = (category_title or "").strip()
    return c.startswith(("搜索:", "搜索-"))


def extract_search_keyword(category_title: str) -> str:
    """提取干净的搜索关键词。"""
    c = (category_title or "").strip()
    for prefix in ("搜索:", "搜索-"):
        if c.startswith(prefix):
            return sanitize_name(c[len(prefix):], 60) or "其他"
    return sanitize_name(c, 60) or "其他"


def create_search_hardlink(
    src_path: Path,
    keyword: str,
    show_name: str,
) -> str:
    """将已下载文件/剧集目录硬链接到外层唯一的 `搜索/<搜索关键词>/` 下（零额外空间）。"""
    if not src_path.exists():
        return ""
    kw_dir = sanitize_name(keyword or "其他", 60)
    search_root = DOWNLOAD_DIR / "搜索" / kw_dir
    search_root.mkdir(parents=True, exist_ok=True)
    clean_show = sanitize_name(show_name, 100)
    try:
        if src_path.is_dir():
            dst_dir = search_root / clean_show
            if dst_dir.exists() and not dst_dir.is_dir():
                dst_dir = unique_dir_path(search_root, clean_show)
            dst_dir.mkdir(parents=True, exist_ok=True)
            linked = 0
            for f in sorted(src_path.iterdir()):
                if not f.is_file():
                    continue
                dst = dst_dir / f.name
                if dst.exists():
                    if dst.stat().st_ino == f.stat().st_ino:
                        continue
                    dst = unique_dest_path(dst_dir, f.stem, f.suffix)
                os.link(f, dst)
                linked += 1
            return str(dst_dir) if (linked > 0 or dst_dir.exists()) else ""
        else:
            dst = search_root / f"{clean_show}{src_path.suffix}"
            if dst.exists():
                if dst.stat().st_ino == src_path.stat().st_ino:
                    return str(dst)
                dst = unique_dest_path(search_root, clean_show, src_path.suffix)
            os.link(src_path, dst)
            return str(dst)
    except Exception:
        return ""


def _map_overall_pct(ep_pct: float, ep_idx: int, ep_total: int) -> float:
    """将当前单集下载百分比平滑映射到整季总进度区间，避免在 99% 与总进度之间来回跳变。"""
    clamped = min(100.0, max(0.0, float(ep_pct)))
    if ep_total <= 1:
        return round(min(99.0, clamped), 1)
    base = (max(1, ep_idx) - 1) * 100.0 / ep_total
    span = 100.0 / ep_total
    return round(min(99.0, max(0.0, base + span * (clamped / 100.0))), 1)


class DownloadManager:
    """管理后台并发下载任务。"""

    def __init__(self) -> None:
        self._running: dict[int, asyncio.Task[None]] = {}
        self._procs: dict[int, asyncio.subprocess.Process] = {}
        self._canceled: set[int] = set()
        self._loop_task: asyncio.Task[None] | None = None
        self._stopping = False

    def start(self) -> None:
        """启动调度循环。"""
        reset_interrupted_tasks()
        if self._loop_task is None or self._loop_task.done():
            self._stopping = False
            self._loop_task = asyncio.create_task(self._scheduler_loop())

    async def stop(self) -> None:
        """停止调度循环并终止子进程。"""
        self._stopping = True
        for proc in list(self._procs.values()):
            try:
                proc.terminate()
            except Exception:
                pass
        if self._loop_task:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except Exception:
                pass

    def cancel_task(self, task_id: int) -> None:
        """请求取消任务。"""
        self._canceled.add(task_id)
        proc = self._procs.get(task_id)
        if proc and proc.returncode is None:
            try:
                proc.terminate()
            except Exception:
                pass
        update_task(task_id, status="canceled", speed="", error_msg="已手动取消")

    async def _scheduler_loop(self) -> None:
        while not self._stopping:
            try:
                settings = load_settings()
                max_conc = max(1, min(int(settings.get("max_concurrent_downloads", 2)), 6))
                # 清理已结束任务引用
                for tid in list(self._running.keys()):
                    if self._running[tid].done():
                        self._running.pop(tid, None)
                        self._procs.pop(tid, None)

                slots = max_conc - len(self._running)
                if slots > 0:
                    # 全局磁盘剩余空间红线保护（默认 100 GB，0 表示不限制）
                    from app.core.config import is_disk_below_redline
                    below, _, _ = is_disk_below_redline(DOWNLOAD_DIR)
                    if below:
                        await asyncio.sleep(5.0)
                        continue
                    queued = fetch_next_queued(slots)
                    for task in queued:
                        tid = int(task["id"])
                        self._canceled.discard(tid)
                        self._running[tid] = asyncio.create_task(
                            self._execute_task(task, settings)
                        )
            except Exception:
                pass
            await asyncio.sleep(1.0)

    async def _probe_stream_kind(
        self,
        url: str,
        headers: dict[str, str],
        proxy_url: str | None = None,
    ) -> tuple[str, str]:
        """探测最终重定向地址与媒体类型（m3u8 / mp4 / unknown）。"""
        req_headers = {"User-Agent": "Mozilla/5.0"}
        for k, v in headers.items():
            if v:
                req_headers[str(k)] = str(v)
        kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(15.0),
            "follow_redirects": True,
            "trust_env": False,
        }
        if proxy_url:
            kwargs["proxy"] = proxy_url
        try:
            async with httpx.AsyncClient(**kwargs) as client:
                async with client.stream("GET", url, headers=req_headers) as resp:
                    final_url = str(resp.url)
                    ct = (resp.headers.get("content-type") or "").lower()
                    if "mpegurl" in ct or ".m3u8" in final_url.lower():
                        return "m3u8", final_url
                    if "video/" in ct or ".mp4" in final_url.lower():
                        return "mp4", final_url
                    chunk = await resp.aread()
                    # 只看开头判断是否 #EXTM3U
                    if chunk[:16].lstrip().startswith(b"#EXTM3U"):
                        return "m3u8", final_url
                    return "unknown", final_url
        except Exception:
            if ".m3u8" in url.lower():
                return "m3u8", url
            return "auto", url

    async def _unwrap_playback_json(
        self,
        url: str,
        headers: dict[str, str],
        proxy_url: str | None = None,
    ) -> tuple[str, dict[str, str]]:
        """若地址为后端 /api/v1/playback/ 且返回 JSON，则解包其中的 videoUrl 与 headers。"""
        if "/api/v1/playback/" not in url:
            return url, headers
        kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(15.0),
            "follow_redirects": True,
            "trust_env": False,
        }
        if proxy_url and not ("192.168." in url or "127.0.0.1" in url or "localhost" in url):
            kwargs["proxy"] = proxy_url
        try:
            async with httpx.AsyncClient(**kwargs) as client:
                resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0", **headers})
                ct = (resp.headers.get("content-type") or "").lower()
                if "json" in ct or resp.text.lstrip().startswith("{"):
                    data = resp.json()
                    vurl = str(data.get("videoUrl") or data.get("url") or "").strip()
                    if vurl:
                        merged_h = dict(headers)
                        for k, v in (data.get("headers") or {}).items():
                            if v:
                                merged_h[str(k)] = str(v)
                        return vurl, merged_h
        except Exception:
            pass
        return url, headers

    async def _download_single_stream(
        self,
        tid: int,
        play_url: str,
        headers: dict[str, str],
        out_dir: Path,
        base_name: str,
        threads: int,
        proxy_url: str,
        ep_label: str = "",
        ep_idx: int = 1,
        ep_total: int = 1,
    ) -> Path:
        """下载单个视频流并返回最终输出文件路径。"""
        out_dir.mkdir(parents=True, exist_ok=True)
        target_mp4 = out_dir / f"{base_name}.mp4"
        play_url, headers = await self._unwrap_playback_json(play_url, headers, proxy_url or None)
        use_proxy = proxy_url
        if use_proxy and ("192.168." in play_url or "127.0.0.1" in play_url or "localhost" in play_url):
            use_proxy = ""
        kind, final_url = await self._probe_stream_kind(play_url, headers, use_proxy or None)
        update_task(
            tid,
            status="downloading",
            speed=f"{ep_label}准备中..." if ep_label else "准备中...",
            file_path=str(target_mp4),
            log_tail=f"{ep_label}类型={kind}, 代理={'开启' if use_proxy else '直连/跟随后端'}, 地址={play_url[:100]}",
        )
        if kind == "mp4":
            await self._download_direct_mp4(
                tid, final_url, headers, target_mp4, use_proxy or None,
                ep_label=ep_label, ep_idx=ep_idx, ep_total=ep_total,
            )
        elif shutil.which("N_m3u8DL-RE") and kind in ("m3u8", "auto", "unknown"):
            ok = await self._download_with_n_m3u8dl(
                tid, play_url, headers, out_dir, base_name, threads, use_proxy or None,
                ep_label=ep_label, ep_idx=ep_idx, ep_total=ep_total,
            )
            if not ok and tid not in self._canceled:
                await self._download_with_ffmpeg(tid, play_url, headers, target_mp4, use_proxy or None)
        else:
            await self._download_with_ffmpeg(tid, play_url, headers, target_mp4, use_proxy or None)

        final_file = target_mp4
        if not final_file.exists():
            for ext in (".mp4", ".mkv", ".ts"):
                cand = out_dir / f"{base_name}{ext}"
                if cand.exists() and cand.stat().st_size > 0:
                    final_file = cand
                    break
        if not final_file.exists() or final_file.stat().st_size == 0:
            raise RuntimeError(f"{ep_label}下载结束但未找到有效输出文件")
        return final_file

    async def _execute_task(self, task: dict[str, Any], settings: dict[str, Any]) -> None:
        tid = int(task["id"])
        provider_id = str(task["provider_id"])
        item_id = str(task["item_id"])
        title = str(task["title"])
        provider_title = str(task["provider_title"])
        category_title = str(task.get("category_title") or "")

        try:
            client = HappyCapyClient(settings["widgets_url"])
            use_proxy = get_provider_proxy(provider_id)
            proxy_url = str(settings.get("proxy_url") or "").strip() if use_proxy else ""
            threads = max(1, min(int(settings.get("segment_threads", 6)), 16))
            folder_template = str(settings.get("folder_template", "provider"))
            out_dir = build_output_dir(
                provider_title,
                category_title,
                folder_template,
            )
            out_dir.mkdir(parents=True, exist_ok=True)
            show_name = sanitize_name(title, 100)
            max_eps_limit = max(0, int(task.get("max_episodes") or 0))
            merge_enabled = bool(task.get("merge_enabled"))
            merge_minutes = max(1, min(int(task.get("merge_minutes") or 60), 360))
            merge_mode = str(task.get("merge_mode") or "duration").strip().lower()
            if merge_mode not in ("duration", "episodes", "season"):
                merge_mode = "duration"
            merge_value = max(1, min(int(task.get("merge_value") or merge_minutes), 5000))
            max_file_mb = max(0, min(int(task.get("max_file_mb") or 0), 102400))

            # 1) 黄果短剧：先从详情页获取真实集数，再逐集解析（单集失败自动重试 1 次）
            if provider_id == "huangguo_ai":
                from urllib.parse import urlparse
                from .extras import huangguo_get_episode_count
                episodes: list[dict[str, Any]] = []
                seen_paths: set[str] = set()
                update_task(tid, status="resolving", speed="正在探测剧集数...", progress=1)
                expected_total = await huangguo_get_episode_count(
                    client.base_url, item_id, proxy_url=proxy_url or None
                )
                max_ep = expected_total if expected_total > 0 else 200
                if max_eps_limit > 0:
                    max_ep = min(max_ep, max_eps_limit)
                for ep_idx in range(1, max_ep + 1):
                    if tid in self._canceled:
                        return
                    ep_info: dict[str, Any] | None = None
                    last_err: Exception | None = None
                    for attempt in range(2):
                        try:
                            ep_info = await client.resolve_stream_info(provider_id, item_id, ep_idx)
                            break
                        except FileNotFoundError as exc:
                            last_err = exc
                            if attempt == 0 and expected_total > 0 and ep_idx <= expected_total:
                                await asyncio.sleep(0.8)
                                continue
                            break
                        except Exception as exc:
                            last_err = exc
                            if attempt == 0:
                                await asyncio.sleep(0.8)
                                continue
                            break
                    if ep_info is None:
                        if ep_idx == 1 and last_err is not None:
                            raise last_err
                        if expected_total > 0 and ep_idx < expected_total:
                            continue
                        break
                    ep_path = urlparse(ep_info["url"]).path
                    if ep_path in seen_paths:
                        break
                    seen_paths.add(ep_path)
                    episodes.append(ep_info)
            else:
                # 2) 标准后端组件：读取全部分集，并自动剔除「ep1=正片 + 后续为推荐视频」中的推荐项
                from .player import _mark_rec_episodes
                raw_eps = await client.get_all_episodes(provider_id, item_id)
                if len(raw_eps) >= 2:
                    tagged = _mark_rec_episodes(
                        [{**e, "title": e.get("episode_title") or e.get("title") or ""} for e in raw_eps],
                        provider_id,
                    )
                    non_rec = [e for e in tagged if not e.get("is_rec")]
                    episodes = non_rec if non_rec else raw_eps
                else:
                    episodes = raw_eps
                if max_eps_limit > 0:
                    episodes = episodes[:max_eps_limit]

            if not episodes:
                raise RuntimeError("未解析到任何可播放分集")

            # 剧集简介（详情接口 description），写入 tvshow.nfo 的 plot
            series_plot = next(
                (str(e.get("description") or "").strip() for e in episodes if e.get("description")),
                "",
            )

            # 单集模式：无数字 ID 后缀，同目录撞名使用 (2) 并在同目录自动归集
            if len(episodes) == 1:
                ep = episodes[0]
                done_rec = get_downloaded_record(provider_id, item_id)
                if done_rec and not bool(task.get("force")):
                    existing_fp = Path(str(done_rec["file_path"]))
                    if existing_fp.is_file() and existing_fp.stat().st_size > 1024:
                        link_note = ""
                        if is_from_search(category_title):
                            lp = create_search_hardlink(existing_fp, extract_search_keyword(category_title), show_name)
                            if lp:
                                link_note = "（已硬链接至搜索目录）"
                        update_task(
                            tid, status="completed", progress=100, speed=f"已存在跳过{link_note}",
                            file_path=str(existing_fp), file_size=existing_fp.stat().st_size, error_msg="",
                        )
                        return

                # 单部视频也统一按 Emby 剧集结构归档：`<series_root>/<视频名>/Season 01/<视频名> - S01E01.mp4`
                from .seasons import parse_season_info as _psi_single
                _si_single = _psi_single(title)
                _show_base = _si_single.get("canonical_base") or _si_single.get("base_title") or show_name
                _s_num_single = int(_si_single.get("season_num") or 1)
                _show_dir = build_series_root(provider_title, folder_template) / sanitize_name(_show_base, 80)
                _season_dir = _show_dir / f"Season {_s_num_single:02d}"
                _season_dir.mkdir(parents=True, exist_ok=True)
                from .naming import episode_stem as _ep_stem_single
                final_file = await self._download_single_stream(
                    tid, ep["url"], ep["headers"], _season_dir,
                    _ep_stem_single(sanitize_name(_show_base, 80), _s_num_single, 1),
                    threads, proxy_url
                )
                size = final_file.stat().st_size
                try:
                    from .emby_nfo import write_hc_series_nfo
                    await asyncio.to_thread(
                        write_hc_series_nfo,
                        _show_dir,
                        _season_dir,
                        _show_base,
                        provider_title,
                        category_title,
                        _s_num_single,
                        str(task.get("poster_url") or ""),
                        proxy_url,
                        plot=series_plot,
                        unique_id=f"{provider_id}:{item_id}",
                    )
                except Exception:
                    pass
                link_note = ""
                if is_from_search(category_title):
                    lp = create_search_hardlink(final_file, extract_search_keyword(category_title), show_name)
                    if lp:
                        link_note = "（已硬链接至搜索目录）"
                mark_downloaded(provider_id, item_id, title, str(_season_dir), size, episode_count=1)
                update_task(
                    tid, status="completed", progress=100, speed=f"完成{link_note}",
                    file_path=str(_season_dir), file_size=size, error_msg="",
                )
                return

            # 多集模式：按目录保存模板归档（show_season 去掉组件层，其余保留组件层，均按 Emby Season XX 组织）
            from .seasons import parse_season_info
            sinfo = parse_season_info(title)
            series_root = build_series_root(provider_title, folder_template)
            series_root.mkdir(parents=True, exist_ok=True)
            done_rec = get_downloaded_record(provider_id, item_id)
            if done_rec and Path(str(done_rec.get("file_path") or "")).is_dir():
                series_dir = Path(str(done_rec["file_path"]))
            elif task.get("file_path") and Path(str(task["file_path"])).is_dir():
                series_dir = Path(str(task["file_path"]))
            elif sinfo["is_multi_season"]:
                folder_base = sinfo.get("canonical_base") or sinfo["base_title"]
                base_dir = series_root / sanitize_name(folder_base, 80)
                series_dir = base_dir / sinfo["season_folder"]
            else:
                # 无季号剧集也统一归入 `主剧名/Season 01/`，便于后续出第二季/多季时自动并入同一主剧目录
                folder_base = sinfo.get("canonical_base") or sinfo["base_title"] or show_name
                base_dir = series_root / sanitize_name(folder_base, 80)
                series_dir = base_dir / "Season 01"
            series_dir.mkdir(parents=True, exist_ok=True)
            total_eps = len(episodes)
            total_size = 0
            ok_cnt = 0
            skip_cnt = 0
            failed_eps: list[int] = []

            update_task(
                tid, status="downloading", progress=1,
                speed=f"共 {total_eps} 集，开始逐集下载",
                file_path=str(series_dir),
            )
            pad_w = 3 if total_eps >= 100 else 2
            from .naming import episode_stem as _ep_stem
            _naming_show = sanitize_name(
                (sinfo.get("canonical_base") or sinfo.get("base_title") or show_name), 80
            )
            _naming_season = int(sinfo.get("season_num") or 1)
            for idx, ep in enumerate(episodes, 1):
                if tid in self._canceled:
                    return
                ep_num = int(ep.get("episode_number") or idx)
                ep_name = _ep_stem(_naming_show, _naming_season, ep_num, pad_w)
                ep_label = f"[{idx}/{total_eps}集] "
                existing = series_dir / f"{ep_name}.mp4"
                if not existing.exists():
                    for alt_name in (
                        f"E{ep_num:02d}.mp4", f"E{ep_num:03d}.mp4",
                        f"{_ep_stem(_naming_show, _naming_season, ep_num, 2)}.mp4",
                        f"{_ep_stem(_naming_show, _naming_season, ep_num, 3)}.mp4",
                    ):
                        alt = series_dir / alt_name
                        if alt.exists() and alt.stat().st_size > 4096:
                            try:
                                alt.replace(existing)
                                alt_nfo = alt.with_suffix(".nfo")
                                if alt_nfo.exists() and not existing.with_suffix(".nfo").exists():
                                    alt_nfo.replace(existing.with_suffix(".nfo"))
                            except OSError:
                                existing = alt
                            break
                if existing.exists() and existing.stat().st_size > 4096:
                    skip_cnt += 1
                    total_size += existing.stat().st_size
                    ok_cnt += 1
                    update_task(
                        tid,
                        progress=round(idx * 100.0 / total_eps, 1),
                        speed=f"{ep_label}已存在跳过",
                        file_size=total_size,
                    )
                    continue
                last_ep_exc: Exception | None = None
                downloaded_ep: Path | None = None
                for attempt in range(3):
                    if tid in self._canceled:
                        return
                    try:
                        downloaded_ep = await self._download_single_stream(
                            tid, ep["url"], ep["headers"], series_dir, ep_name, threads, proxy_url,
                            ep_label=ep_label, ep_idx=idx, ep_total=total_eps,
                        )
                        last_ep_exc = None
                        break
                    except Exception as ep_exc:
                        last_ep_exc = ep_exc
                        if attempt < 2 and tid not in self._canceled:
                            wait_s = 1.5 * (attempt + 1)
                            update_task(
                                tid,
                                log_tail=f"{ep_label}第 {attempt + 1} 次失败，{wait_s:.1f}s 后自动重试: {str(ep_exc)[:120]}",
                            )
                            await asyncio.sleep(wait_s)
                if downloaded_ep is not None:
                    total_size += downloaded_ep.stat().st_size
                    ok_cnt += 1
                    update_task(
                        tid,
                        progress=round(idx * 100.0 / total_eps, 1),
                        speed=f"{ep_label}完成",
                        file_size=total_size,
                    )
                else:
                    failed_eps.append(ep_num)
                    update_task(
                        tid,
                        log_tail=f"{ep_label}重试3次仍失败: {str(last_ep_exc)[:150]}",
                    )

            if tid in self._canceled:
                return

            if failed_eps:
                update_task(
                    tid,
                    status="failed",
                    progress=round(ok_cnt * 100.0 / total_eps, 1),
                    speed=f"完成 {ok_cnt}/{total_eps} 集（失败 {len(failed_eps)}）",
                    file_path=str(series_dir),
                    file_size=total_size,
                    error_msg=f"部分集下载失败（重试将自动跳过已下载集）: {failed_eps[:20]}",
                )
            else:
                merge_note = ""
                if merge_enabled and ok_cnt >= 2:
                    from .merger import merge_season_dir
                    mode_desc = (
                        "按季打包"
                        if merge_mode == "season"
                        else (f"按 {merge_value} 集" if merge_mode == "episodes" else f"按 {merge_value} 分钟")
                    )
                    if max_file_mb > 0:
                        mode_desc += f"·限{max_file_mb}MB/卷"
                    update_task(
                        tid,
                        status="downloading",
                        progress=99,
                        speed=f"正在无损{mode_desc}合并并三重校验...",
                    )
                    m_res = await asyncio.to_thread(
                        merge_season_dir,
                        series_dir,
                        merge_minutes,
                        True,
                        600.0,
                        merge_mode,
                        merge_value,
                        max_file_mb,
                    )
                    mg = m_res.get("merged_groups") or []
                    fg = m_res.get("failed_groups") or []
                    dl_cnt = len(m_res.get("deleted_files") or [])
                    if mg:
                        merge_note = f"，已合并 {len(mg)} 卷（删原 {dl_cnt} 集）"
                    if fg:
                        merge_note += f"，{len(fg)} 卷校验未过已保留原分集"
                    # 更新合并后实际目录大小
                    try:
                        total_size = sum(
                            f.stat().st_size for f in series_dir.iterdir()
                            if f.is_file() and f.suffix.lower() in (".mp4", ".mkv", ".mov")
                        )
                    except OSError:
                        pass

                try:
                    from .emby_nfo import write_hc_series_nfo
                    show_dir = series_dir.parent if series_dir.name.lower().startswith("season ") else series_dir
                    show_title = (sinfo.get("canonical_base") or sinfo["base_title"]) if sinfo["is_multi_season"] else (sinfo.get("canonical_base") or title)
                    s_num = int(sinfo.get("season_num") or 1)
                    await asyncio.to_thread(
                        write_hc_series_nfo,
                        show_dir,
                        series_dir,
                        show_title,
                        provider_title,
                        category_title,
                        s_num,
                        str(task.get("poster_url") or ""),
                        proxy_url,
                        plot=series_plot,
                        unique_id=f"{provider_id}:{item_id}",
                    )
                except Exception:
                    pass

                link_note = ""
                if is_from_search(category_title):
                    lp = create_search_hardlink(series_dir, extract_search_keyword(category_title), show_name)
                    if lp:
                        link_note = "，已硬链接至搜索目录"
                # 即使原分集已校验删除，也保留原始下载集数供追更比对
                mark_downloaded(provider_id, item_id, title, str(series_dir), total_size, episode_count=ok_cnt)
                update_task(
                    tid,
                    status="completed",
                    progress=100,
                    speed=f"全部完成（共 {total_eps} 集，跳过 {skip_cnt} 集{merge_note}{link_note}）",
                    file_path=str(series_dir),
                    file_size=total_size,
                    error_msg="",
                )
        except Exception as exc:
            if tid in self._canceled:
                return
            update_task(
                tid,
                status="failed",
                speed="",
                error_msg=str(exc)[:500],
            )

    async def _download_direct_mp4(
        self,
        tid: int,
        url: str,
        headers: dict[str, str],
        target: Path,
        proxy_url: str | None = None,
        ep_label: str = "",
        ep_idx: int = 1,
        ep_total: int = 1,
    ) -> None:
        tmp = target.with_suffix(".mp4.part")
        req_headers = {"User-Agent": "Mozilla/5.0"}
        for k, v in headers.items():
            if v:
                req_headers[str(k)] = str(v)

        kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(connect=20.0, read=60.0, write=30.0, pool=20.0),
            "follow_redirects": True,
            "trust_env": False,
        }
        if proxy_url:
            kwargs["proxy"] = proxy_url
        async with httpx.AsyncClient(**kwargs) as client:
            async with client.stream("GET", url, headers=req_headers) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("content-length") or 0)
                downloaded = 0
                last_flush_ts = 0.0
                with tmp.open("wb") as fh:
                    async for chunk in resp.aiter_bytes(chunk_size=262144):
                        if tid in self._canceled:
                            tmp.unlink(missing_ok=True)
                            return
                        fh.write(chunk)
                        downloaded += len(chunk)
                        now_ts = time.monotonic()
                        if now_ts - last_flush_ts >= 1.0:
                            pct = round(downloaded * 100.0 / total, 1) if total > 0 else 0
                            upd: dict[str, Any] = {
                                "progress": _map_overall_pct(pct, ep_idx, ep_total),
                                "speed": f"{ep_label}{downloaded / (1024*1024):.1f} MB",
                            }
                            if ep_total <= 1:
                                upd["file_size"] = downloaded
                            await asyncio.to_thread(update_task, tid, **upd)
                            last_flush_ts = now_ts
                if downloaded > 0:
                    pct = round(downloaded * 100.0 / total, 1) if total > 0 else 0
                    upd = {
                        "progress": _map_overall_pct(pct, ep_idx, ep_total),
                        "speed": f"{ep_label}{downloaded / (1024*1024):.1f} MB",
                    }
                    if ep_total <= 1:
                        upd["file_size"] = downloaded
                    await asyncio.to_thread(update_task, tid, **upd)
        tmp.replace(target)

    async def _download_with_n_m3u8dl(
        self,
        tid: int,
        url: str,
        headers: dict[str, str],
        out_dir: Path,
        base_name: str,
        threads: int,
        proxy_url: str | None = None,
        ep_label: str = "",
        ep_idx: int = 1,
        ep_total: int = 1,
    ) -> bool:
        tmp_dir = Path("/tmp/hc_dl") / f"task_{tid}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            "N_m3u8DL-RE",
            url,
            "--save-dir", str(out_dir),
            "--tmp-dir", str(tmp_dir),
            "--save-name", base_name,
            "--thread-count", str(threads),
            "--download-retry-count", "3",
            "--auto-select",
            "--del-after-done",
            "--no-ansi-color",
            "--mux-after-done", "format=mp4",
        ]
        if proxy_url:
            cmd.extend(["--custom-proxy", proxy_url])
        else:
            cmd.append("--use-system-proxy=false")
        for k, v in headers.items():
            if v:
                cmd.extend(["--header", f"{k}: {v}"])

        env = dict(os.environ)
        env.pop("http_proxy", None)
        env.pop("https_proxy", None)
        env.pop("HTTP_PROXY", None)
        env.pop("HTTPS_PROXY", None)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
        self._procs[tid] = proc
        lines: list[str] = []
        last_flush = 0.0
        last_fields: dict[str, Any] = {}
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            lines.append(line)
            if len(lines) > 12:
                lines.pop(0)
            fields: dict[str, Any] = {"log_tail": "\n".join(lines[-5:])}
            mp = _PCT_RE.search(line)
            ep_pct_raw = -1.0
            if mp:
                try:
                    pct = float(mp.group(1))
                    if 0 <= pct <= 100:
                        ep_pct_raw = pct
                        fields["progress"] = _map_overall_pct(pct, ep_idx, ep_total)
                except ValueError:
                    pass
            ms = _SPEED_RE.search(line)
            if ms:
                fields["speed"] = f"{ep_label}{ms.group(1)}"
            last_fields.update(fields)
            now = time.monotonic()
            if now - last_flush >= 1.0 or ep_pct_raw >= 99.0:
                last_flush = now
                snap = dict(last_fields)
                last_fields.clear()
                await asyncio.to_thread(update_task, tid, **snap)

        if last_fields:
            await asyncio.to_thread(update_task, tid, **last_fields)
        rc = await proc.wait()
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return rc == 0

    async def _download_with_ffmpeg(
        self,
        tid: int,
        url: str,
        headers: dict[str, str],
        target: Path,
        proxy_url: str | None = None,
        ep_label: str = "",
        ep_idx: int = 1,
        ep_total: int = 1,
    ) -> None:
        header_str = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if v)
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "warning"]
        if proxy_url:
            cmd.extend(["-http_proxy", proxy_url])
        if header_str:
            cmd.extend(["-headers", header_str])
        cmd.extend(["-i", url, "-c", "copy", "-bsf:a", "aac_adtstoasc", str(target)])

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self._procs[tid] = proc
        lines: list[str] = []
        last_flush = 0.0
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if line:
                lines.append(line)
                if len(lines) > 8:
                    lines.pop(0)
                now = time.monotonic()
                if now - last_flush >= 1.0:
                    last_flush = now
                    await asyncio.to_thread(update_task, tid, log_tail="\n".join(lines[-5:]))
        if lines:
            await asyncio.to_thread(update_task, tid, log_tail="\n".join(lines[-5:]))
        rc = await proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg 退出码 {rc}: {' | '.join(lines[-3:])}")
