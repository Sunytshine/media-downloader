"""Happy Capy 剧集 / 电影 Emby 兼容元数据（tvshow.nfo / season.nfo / .nfo / poster.jpg）生成工具。"""
from __future__ import annotations

import re
import ssl
import subprocess
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from app.core.config import load_global_settings

_MERGED_RANGE_RE = re.compile(r"^E(\d{1,5})-E(\d{1,5})\.(mp4|mkv|mov|m4v)$", re.IGNORECASE)
_SINGLE_EP_RE = re.compile(r"^E(\d{1,5})\.(mp4|mkv|mov|m4v)$", re.IGNORECASE)


def _probe_runtime_minutes(video_file: Path) -> int:
    """用 ffprobe 读时长（分钟，四舍五入），失败返回 0。"""
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(video_file)],
            capture_output=True, text=True, timeout=20,
        )
        dur = float((proc.stdout or "0").strip() or 0)
        return max(0, round(dur / 60)) if dur > 0 else 0
    except Exception:
        return 0


def _uniqueid_xml(unique_id: str, indent: str = "  ") -> str:
    uid = (unique_id or "").strip()
    if not uid:
        return ""
    return f'{indent}<uniqueid type="happycapy" default="true">{xml_escape(uid)}</uniqueid>\n'


_PLACEHOLDER_URL_KEYS = ("cover-placeholder", "logo-huangguo", "placeholder.", "default-cover", "loading.gif")
_MIN_REAL_POSTER_BYTES = 8192  # 小于 8KB 通常是占位 logo 图，改为视频抽帧兜底


def _extract_poster_from_video(video_file: Path, target: Path) -> bool:
    """使用 ffmpeg 从视频第 8 秒（失败则第 1 秒）抽取高清画面作为 poster.jpg 兜底。"""
    if not video_file.is_file():
        return False
    for ss in ("8", "1"):
        try:
            tmp = target.with_name(f".{target.stem}_tmp.jpg")
            cmd = [
                "ffmpeg", "-y", "-v", "error",
                "-ss", ss, "-i", str(video_file),
                "-frames:v", "1", "-f", "image2", "-q:v", "3",
                str(tmp),
            ]
            proc = subprocess.run(cmd, capture_output=True, timeout=20)
            if proc.returncode == 0 and tmp.exists() and tmp.stat().st_size > 2048:
                tmp.replace(target)
                return True
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
    return False


def _is_jpeg_bytes(data: bytes) -> bool:
    return len(data) >= 3 and data[:3] == b"\xff\xd8\xff"


def _save_as_jpeg(data: bytes, target: Path) -> bool:
    """确保落盘的 poster.jpg 为真正的标准 JPEG（自动将 HEIC/AVIF/WEBP/PNG 转码）。"""
    if _is_jpeg_bytes(data):
        tmp = target.with_name(f".{target.stem}_tmp.jpg")
        tmp.write_bytes(data)
        tmp.replace(target)
        return True
    src_tmp = target.with_name(f".{target.stem}_raw.img")
    out_tmp = target.with_name(f".{target.stem}_tmp.jpg")
    try:
        src_tmp.write_bytes(data)
        proc = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(src_tmp), "-frames:v", "1", "-f", "image2", "-q:v", "2", str(out_tmp)],
            capture_output=True, timeout=20,
        )
        if proc.returncode == 0 and out_tmp.exists() and out_tmp.stat().st_size > 2048:
            out_tmp.replace(target)
            return True
    except Exception:
        pass
    finally:
        src_tmp.unlink(missing_ok=True)
        out_tmp.unlink(missing_ok=True)
    return False


def _download_poster_if_missing(
    poster_url: str,
    target: Path,
    proxy_url: str = "",
    fallback_video: Path | None = None,
) -> bool:
    """尝试拉取剧集真实封面到标准 JPEG poster.jpg；拦截占位图，失败/无效时自动用视频抽帧兜底。"""
    if target.exists() and target.stat().st_size >= _MIN_REAL_POSTER_BYTES and _is_jpeg_bytes(target.read_bytes()[:4]):
        return True
    url = (poster_url or "").strip()
    low_url = url.lower()
    is_placeholder = any(k in low_url for k in _PLACEHOLDER_URL_KEYS)
    if url.startswith(("http://", "https://")) and not is_placeholder:
        try:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            handlers: list[Any] = [urllib.request.HTTPSHandler(context=ctx)]
            is_local = any(h in url for h in ("127.0.0.1", "localhost", "192.168.", "10.", "172.16."))
            if proxy_url and not is_local:
                handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
            opener = urllib.request.build_opener(*handlers)
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with opener.open(req, timeout=10) as resp:
                data = resp.read(5 * 1024 * 1024)
            if len(data) >= _MIN_REAL_POSTER_BYTES and _save_as_jpeg(data, target):
                return True
        except Exception:
            pass
    # 封面缺失 / 拉取失败 / 命中占位图 / 无法转码 -> 用视频真实画面抽帧兜底
    if fallback_video is not None:
        return _extract_poster_from_video(fallback_video, target)
    return False


def write_hc_movie_nfo(
    media_path: Path,
    title: str,
    provider_title: str = "",
    category_title: str = "",
    poster_url: str = "",
    proxy_url: str = "",
    force: bool = False,
    plot: str = "",
    unique_id: str = "",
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
    safe_plot = xml_escape((plot or "").strip()) or f"{safe_studio} · {safe_genre}：{safe_title}"
    runtime = _probe_runtime_minutes(media_path)
    xml = (
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
        "<movie>\n"
        f"  <title>{safe_title}</title>\n"
        f"  <originaltitle>{safe_title}</originaltitle>\n"
        f"  <sorttitle>{safe_title}</sorttitle>\n"
        + _uniqueid_xml(unique_id)
        + f"  <year>{year}</year>\n"
        f"  <premiered>{today}</premiered>\n"
        f"  <releasedate>{today}</releasedate>\n"
        + (f"  <runtime>{runtime}</runtime>\n" if runtime else "")
        + f"  <plot>{safe_plot}</plot>\n"
        f"  <outline>{safe_plot}</outline>\n"
        f"  <studio>{safe_studio}</studio>\n"
        f"  <genre>{safe_genre}</genre>\n"
        f"  <tag>{safe_genre}</tag>\n"
        f"  <tag>{safe_studio}</tag>\n"
        f"  <poster>{xml_escape(media_path.stem)}-poster.jpg</poster>\n"
        f"  <thumb>{xml_escape(media_path.stem)}-poster.jpg</thumb>\n"
        f"  <fanart>{xml_escape(media_path.stem)}-poster.jpg</fanart>\n"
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
    plot: str = "",
    unique_id: str = "",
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
    safe_plot = xml_escape((plot or "").strip()) or f"{safe_studio} · {safe_genre}：{safe_show}"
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
            f"  <sorttitle>{safe_show}</sorttitle>\n"
            + _uniqueid_xml(unique_id)
            + f"  <year>{year}</year>\n"
            f"  <premiered>{today}</premiered>\n"
            f"  <releasedate>{today}</releasedate>\n"
            f"  <plot>{safe_plot}</plot>\n"
            f"  <outline>{safe_plot}</outline>\n"
            f"  <studio>{safe_studio}</studio>\n"
            f"  <genre>{safe_genre}</genre>\n"
            f"  <tag>{safe_genre}</tag>\n"
            f"  <tag>{safe_studio}</tag>\n"
            "  <poster>poster.jpg</poster>\n"
            "  <thumb>poster.jpg</thumb>\n"
            "  <fanart>poster.jpg</fanart>\n"
            "</tvshow>\n"
        )
        tvshow_nfo.write_text(tv_xml, encoding="utf-8")
        written += 1
    else:
        # 已有 tvshow.nfo 时刷新简介并补齐缺失字段（保留其余字段）
        try:
            existing = tvshow_nfo.read_text(encoding="utf-8", errors="ignore")
            if True:
                updated = existing
                if re.search(r"<plot>.*?</plot>", updated, flags=re.DOTALL):
                    updated = re.sub(
                        r"<plot>.*?</plot>",
                        f"<plot>{safe_plot}</plot>",
                        updated,
                        count=1,
                        flags=re.DOTALL,
                    )
                else:
                    updated = updated.replace(
                        "</tvshow>",
                        f"  <plot>{safe_plot}</plot>\n</tvshow>",
                        1,
                    )
                if re.search(r"<outline>.*?</outline>", updated, flags=re.DOTALL):
                    updated = re.sub(
                        r"<outline>.*?</outline>",
                        f"<outline>{safe_plot}</outline>",
                        updated,
                        count=1,
                        flags=re.DOTALL,
                    )
                else:
                    updated = updated.replace(
                        f"<plot>{safe_plot}</plot>",
                        f"<plot>{safe_plot}</plot>\n  <outline>{safe_plot}</outline>",
                        1,
                    )
                # 补齐旧版 nfo 缺失的字段（sorttitle/uniqueid/releasedate/tag/海报引用）
                extras = ""
                if "<sorttitle>" not in updated:
                    extras += f"  <sorttitle>{safe_show}</sorttitle>\n"
                if unique_id and "<uniqueid" not in updated:
                    extras += _uniqueid_xml(unique_id)
                if "<releasedate>" not in updated:
                    extras += f"  <releasedate>{today}</releasedate>\n"
                if "<tag>" not in updated:
                    extras += f"  <tag>{safe_genre}</tag>\n  <tag>{safe_studio}</tag>\n"
                if "<poster>" not in updated:
                    extras += "  <poster>poster.jpg</poster>\n  <thumb>poster.jpg</thumb>\n  <fanart>poster.jpg</fanart>\n"
                if extras:
                    updated = updated.replace("</tvshow>", extras + "</tvshow>", 1)
                if updated != existing:
                    tvshow_nfo.write_text(updated, encoding="utf-8")
                    written += 1
        except Exception:
            pass

    # 2) 季目录 season.nfo（独立 Season XX 子目录时写入）
    if season_dir.resolve() != show_dir.resolve():
        season_nfo = season_dir / "season.nfo"
        sn_xml = (
            '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
            "<season>\n"
            f"  <title>第 {s_num} 季</title>\n"
            f"  <showtitle>{safe_show}</showtitle>\n"
            f"  <seasonnumber>{s_num}</seasonnumber>\n"
            + _uniqueid_xml(unique_id)
            + f"  <year>{year}</year>\n"
            f"  <premiered>{today}</premiered>\n"
            f"  <releasedate>{today}</releasedate>\n"
            f"  <plot>{safe_plot}</plot>\n"
            f"  <outline>{safe_plot}</outline>\n"
            "  <poster>../poster.jpg</poster>\n"
            "</season>\n"
        )
        if not season_nfo.exists() or season_nfo.read_text(encoding="utf-8", errors="ignore") != sn_xml:
            season_nfo.write_text(sn_xml, encoding="utf-8")
            written += 1

    # 3) 扫描季目录内所有分集/合并卷视频文件，生成同名 <episodedetails> .nfo
    first_video: Path | None = None
    for f in sorted(season_dir.iterdir()):
        if not f.is_file():
            continue
        m_range = _MERGED_RANGE_RE.match(f.name)
        m_single = _SINGLE_EP_RE.match(f.name)
        if not m_range and not m_single:
            continue
        if first_video is None:
            first_video = f
        ep_nfo = f.with_suffix(".nfo")
        if m_range:
            s_ep, e_ep = int(m_range.group(1)), int(m_range.group(2))
            ep_num = s_ep
            ep_title = f"第 {s_ep}-{e_ep} 集合集"
        else:
            assert m_single is not None
            ep_num = int(m_single.group(1))
            ep_title = f"第 {ep_num} 集"
        runtime = _probe_runtime_minutes(f)
        ep_uid = f"{unique_id}:s{s_num}e{ep_num}" if unique_id else ""
        ep_xml = (
            '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
            "<episodedetails>\n"
            f"  <title>{xml_escape(ep_title)}</title>\n"
            f"  <originaltitle>{xml_escape(ep_title)}</originaltitle>\n"
            f"  <showtitle>{safe_show}</showtitle>\n"
            + _uniqueid_xml(ep_uid)
            + f"  <season>{s_num}</season>\n"
            f"  <episode>{ep_num}</episode>\n"
            + (f"  <displayseason>{s_num}</displayseason>\n  <displayepisode>{e_ep}</displayepisode>\n" if m_range else "")
            + f"  <aired>{today}</aired>\n"
            f"  <premiered>{today}</premiered>\n"
            f"  <releasedate>{today}</releasedate>\n"
            + (f"  <runtime>{runtime}</runtime>\n" if runtime else "")
            + f"  <plot>{safe_plot}</plot>\n"
            f"  <outline>{safe_plot}</outline>\n"
            f"  <studio>{safe_studio}</studio>\n"
            f"  <genre>{safe_genre}</genre>\n"
            f"  <tag>{safe_genre}</tag>\n"
            "  <thumb>../poster.jpg</thumb>\n"
            "</episodedetails>\n"
        )
        if not ep_nfo.exists() or ep_nfo.read_text(encoding="utf-8", errors="ignore") != ep_xml:
            ep_nfo.write_text(ep_xml, encoding="utf-8")
            written += 1

    # 4) 确保主剧目录拥有真实海报 poster.jpg（拦截占位图，缺失时用第 1 集视频抽帧兜底）
    _download_poster_if_missing(poster_url, show_dir / "poster.jpg", proxy_url, fallback_video=first_video)

    return {"enabled": True, "written": written}
