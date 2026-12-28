"""Happy Capy 剧集 / 电影 Emby 兼容元数据（tvshow.nfo / season.nfo / .nfo / poster.jpg）生成工具。"""
from __future__ import annotations

import re
import ssl
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from app.core.config import load_global_settings

_MERGED_RANGE_RE = re.compile(r"^E(\d{1,5})-E(\d{1,5})\.(mp4|mkv|mov|m4v)$", re.IGNORECASE)
_SINGLE_EP_RE = re.compile(r"^E(\d{1,5})\.(mp4|mkv|mov|m4v)$", re.IGNORECASE)


def _download_poster_if_missing(poster_url: str, target: Path, proxy_url: str = "") -> bool:
    """尝试拉取剧集封面到 poster.jpg，失败静默跳过，绝不阻塞主流程。"""
    url = (poster_url or "").strip()
    if not url.startswith(("http://", "https://")):
        return False
    if target.exists() and target.stat().st_size > 1024:
        return True
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        handlers: list[Any] = [urllib.request.HTTPSHandler(context=ctx)]
        # 内网地址不走代理
        is_local = any(h in url for h in ("127.0.0.1", "localhost", "192.168.", "10.", "172.16."))
        if proxy_url and not is_local:
            handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with opener.open(req, timeout=10) as resp:
            data = resp.read(5 * 1024 * 1024)
        if len(data) > 1024:
            tmp = target.with_suffix(".jpg.tmp")
            tmp.write_bytes(data)
            tmp.replace(target)
            return True
    except Exception:
        pass
    return False


def write_hc_movie_nfo(
    media_path: Path,
    title: str,
    provider_title: str = "",
    category_title: str = "",
    poster_url: str = "",
    proxy_url: str = "",
    force: bool = False,
) -> Path | None:
    """为单个视频（非多集）生成 Emby <movie> .nfo 与同名海报。"""
    if not force and not load_global_settings(include_secrets=True).get("emby_nfo_enabled"):
        return None
    if not media_path.exists():
        return None
    today = datetime.now().strftime("%Y-%m-%d")
    year = today[:4]
    safe_title = xml_escape((title or media_path.stem).strip())
    safe_studio = xml_escape((provider_title or "Happy Capy").strip())
    safe_genre = xml_escape((category_title or "短剧").strip())
    xml = (
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
        "<movie>\n"
        f"  <title>{safe_title}</title>\n"
        f"  <originaltitle>{safe_title}</originaltitle>\n"
        f"  <year>{year}</year>\n"
        f"  <premiered>{today}</premiered>\n"
        f"  <studio>{safe_studio}</studio>\n"
        f"  <genre>{safe_genre}</genre>\n"
        f"  <plot>{safe_studio} · {safe_genre}：{safe_title}</plot>\n"
        "</movie>\n"
    )
    nfo_path = media_path.with_suffix(".nfo")
    nfo_path.write_text(xml, encoding="utf-8")
    if poster_url:
        _download_poster_if_missing(poster_url, media_path.with_name(f"{media_path.stem}-poster.jpg"), proxy_url)
    return nfo_path


def write_hc_series_nfo(
    show_dir: Path,
    season_dir: Path,
    show_title: str,
    provider_title: str = "",
    category_title: str = "",
    season_num: int = 1,
    poster_url: str = "",
    proxy_url: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """为多集短剧主目录、季目录及其中所有单集/合并卷生成 Emby 剧集刮削文件。"""
    if not force and not load_global_settings(include_secrets=True).get("emby_nfo_enabled"):
        return {"enabled": False, "written": 0}
    if not season_dir.is_dir():
        return {"enabled": True, "written": 0}

    today = datetime.now().strftime("%Y-%m-%d")
    year = today[:4]
    s_num = max(1, int(season_num or 1))
    safe_show = xml_escape((show_title or show_dir.name).strip())
    safe_studio = xml_escape((provider_title or "Happy Capy").strip())
    safe_genre = xml_escape((category_title or "短剧").strip())
    written = 0

    # 1) 主剧目录 tvshow.nfo 与 poster.jpg
    show_dir.mkdir(parents=True, exist_ok=True)
    tvshow_nfo = show_dir / "tvshow.nfo"
    if not tvshow_nfo.exists():
        tv_xml = (
            '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
            "<tvshow>\n"
            f"  <title>{safe_show}</title>\n"
            f"  <originaltitle>{safe_show}</originaltitle>\n"
            f"  <year>{year}</year>\n"
            f"  <premiered>{today}</premiered>\n"
            f"  <studio>{safe_studio}</studio>\n"
            f"  <genre>{safe_genre}</genre>\n"
            f"  <plot>{safe_studio} · {safe_genre}：{safe_show}</plot>\n"
            "</tvshow>\n"
        )
        tvshow_nfo.write_text(tv_xml, encoding="utf-8")
        written += 1

    if poster_url:
        _download_poster_if_missing(poster_url, show_dir / "poster.jpg", proxy_url)

    # 2) 季目录 season.nfo（独立 Season XX 子目录时写入）
    if season_dir.resolve() != show_dir.resolve():
        season_nfo = season_dir / "season.nfo"
        if not season_nfo.exists():
            sn_xml = (
                '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
                "<season>\n"
                f"  <title>第 {s_num} 季</title>\n"
                f"  <seasonnumber>{s_num}</seasonnumber>\n"
                f"  <year>{year}</year>\n"
                f"  <premiered>{today}</premiered>\n"
                "</season>\n"
            )
            season_nfo.write_text(sn_xml, encoding="utf-8")
            written += 1

    # 3) 扫描季目录内所有分集/合并卷视频文件，生成同名 <episodedetails> .nfo
    for f in sorted(season_dir.iterdir()):
        if not f.is_file():
            continue
        m_range = _MERGED_RANGE_RE.match(f.name)
        m_single = _SINGLE_EP_RE.match(f.name)
        if not m_range and not m_single:
            continue
        ep_nfo = f.with_suffix(".nfo")
        if ep_nfo.exists():
            continue
        if m_range:
            s_ep, e_ep = int(m_range.group(1)), int(m_range.group(2))
            ep_num = s_ep
            ep_title = f"第 {s_ep}-{e_ep} 集合集"
        else:
            assert m_single is not None
            ep_num = int(m_single.group(1))
            ep_title = f"第 {ep_num} 集"
        ep_xml = (
            '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
            "<episodedetails>\n"
            f"  <title>{xml_escape(ep_title)}</title>\n"
            f"  <showtitle>{safe_show}</showtitle>\n"
            f"  <season>{s_num}</season>\n"
            f"  <episode>{ep_num}</episode>\n"
            f"  <aired>{today}</aired>\n"
            "</episodedetails>\n"
        )
        ep_nfo.write_text(ep_xml, encoding="utf-8")
        written += 1

    return {"enabled": True, "written": written}
