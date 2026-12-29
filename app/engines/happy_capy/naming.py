"""Emby 标准剧集文件命名：`<剧名> - S01E001.mp4` / 合并卷 `<剧名> - S01E001-E007.mp4`。

解析同时兼容旧命名 `E001.mp4` / `E001-E007.mp4`，保证存量目录的
追更计数、合并、nfo 生成不受影响。
"""
from __future__ import annotations

import re
from pathlib import Path

# 新命名：任意位置出现 S<季>E<集>[-E<集>]
_NEW_RE = re.compile(r"S(\d{1,2})E(\d{1,5})(?:-E(\d{1,5}))?(?=\.|$|[^0-9])", re.IGNORECASE)
# 旧命名：整名就是 E<集>[-E<集>]
_LEGACY_RE = re.compile(r"^E(\d{1,5})(?:-E(\d{1,5}))?\.", re.IGNORECASE)
_SEASON_DIR_RE = re.compile(r"^Season\s*(\d{1,2})$", re.IGNORECASE)


def episode_stem(show_title: str, season_num: int, ep_num: int, pad_w: int = 2) -> str:
    return f"{show_title} - S{max(1, int(season_num or 1)):02d}E{int(ep_num):0{pad_w}d}"


def merged_stem(show_title: str, season_num: int, start_ep: int, end_ep: int, pad_w: int = 2) -> str:
    s = max(1, int(season_num or 1))
    return f"{show_title} - S{s:02d}E{int(start_ep):0{pad_w}d}-E{int(end_ep):0{pad_w}d}"


def parse_episode_filename(name: str) -> tuple[int, int, int] | None:
    """返回 (season, start_ep, end_ep)；旧命名 season=0 表示未知。无法解析返回 None。"""
    m = _NEW_RE.search(name or "")
    if m:
        start = int(m.group(2))
        end = int(m.group(3)) if m.group(3) else start
        return int(m.group(1)), start, max(start, end)
    m = _LEGACY_RE.match(name or "")
    if m:
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else start
        return 0, start, max(start, end)
    return None


def season_num_from_dir(season_dir: Path) -> int:
    m = _SEASON_DIR_RE.match(season_dir.name or "")
    return int(m.group(1)) if m else 1


def show_title_from_dir(season_dir: Path) -> str:
    """季目录的父目录名即剧名；不在 Season 子目录时用目录本身。"""
    if _SEASON_DIR_RE.match(season_dir.name or ""):
        return season_dir.parent.name
    return season_dir.name
