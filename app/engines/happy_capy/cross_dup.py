"""Happy Capy 跨组件同名检测与深度对比（元数据 + ffprobe 时长/分辨率 + 72B dHash 画面指纹）。"""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
from pathlib import Path
from typing import Any

from .client import HappyCapyClient
from .config import load_settings
from .db import get_downloaded_map, get_provider_proxy
from .player import _unwrap_hc_stream_url
from .seasons import parse_season_info

# 清洗括号内的推广/状态/副标题词（如（火爆预售中！！！）、（试道大会）、【完结】）
_BRACKET_RE = re.compile(r"[\(\[（【][^)\]）】]{0,40}[\)\]）】]")
_PROMO_TAIL_RE = re.compile(r"(?:火爆预售|预售中|抢先看|完整版|高清版|未删减|无删减|全集|完结|更新至\d+集)+[!！\s]*$")
_PUNCT_RE = re.compile(r"[\s·\-_:：,，.。!！?？'\"“”‘’/\\|]+")
_EP_NUM_RE = re.compile(r"(?:更新至|全|共|第)?\s*(\d{1,4})\s*集")
_MERGED_FILE_RE = re.compile(r"(?:E\d{1,4}\s*[-–~]\s*E?\d{1,4}|第\s*\d+\s*[-–~]\s*\d+\s*集)", re.I)


def normalize_show_title(title: str) -> str:
    """提取用于跨组件同名比对的干净主剧名键。"""
    s = (title or "").strip()
    if not s:
        return ""
    s = _BRACKET_RE.sub(" ", s)
    s = _PROMO_TAIL_RE.sub("", s).strip()
    si = parse_season_info(s)
    base = str(si.get("canonical_base") or si.get("base_title") or s).strip()
    base = _PUNCT_RE.sub("", base).lower()
    return base


def extract_ep_count_from_remark(remark: str) -> int:
    if not remark:
        return 0
    m = _EP_NUM_RE.search(str(remark))
    return int(m.group(1)) if m else 0


def build_cross_index(
    all_done_map: dict[tuple[str, str], dict[str, Any]],
    provider_titles: dict[str, str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """根据全局已下载记录构建 normalized_title -> [record...] 索引。"""
    idx: dict[str, list[dict[str, Any]]] = {}
    pt_map = provider_titles or {}
    for (pid, iid), rec in all_done_map.items():
        fp = str(rec.get("file_path") or "")
        if not fp:
            continue
        title = str(rec.get("title") or "")
        key = normalize_show_title(title)
        if len(key) < 2:
            continue
        idx.setdefault(key, []).append({
            "provider_id": pid,
            "provider_title": pt_map.get(pid, pid),
            "item_id": iid,
            "title": title,
            "episode_count": int(rec.get("episode_count") or 0),
            "file_path": fp,
        })
    return idx


def find_cross_matches(
    provider_id: str,
    title: str,
    cross_index: dict[str, list[dict[str, Any]]],
    item_id: str = "",
) -> list[dict[str, Any]]:
    """查找其他组件中已下载的同名剧集（排除当前组件同 ID）。"""
    key = normalize_show_title(title)
    if len(key) < 2 or not cross_index:
        return []
    cands = cross_index.get(key) or []
    out: list[dict[str, Any]] = []
    for c in cands:
        if c["provider_id"] == provider_id and (not item_id or c["item_id"] == item_id):
            continue
        if c["provider_id"] == provider_id:
            continue
        out.append(c)
    return out


def _pick_first_local_video(path_str: str) -> Path | None:
    """从文件或季/剧目录定位第 1 集视频文件（含旧分类目录迁移后的自动兜底）。"""
    p = Path(path_str or "")
    if p.is_file() and p.suffix.lower() in (".mp4", ".mkv", ".mov", ".m4v", ".ts"):
        return p
    if not p.is_dir() and path_str:
        # 兼容旧路径如 .../黄果短剧/推荐 最新/剧名 -> .../黄果短剧/剧名
        if p.parent.name and p.parent.parent.is_dir():
            alt = p.parent.parent / p.name
            if alt.is_dir():
                p = alt
    if not p.is_dir():
        return None
    # 优先直接在当前目录找视频
    vids = sorted(
        f for f in p.iterdir()
        if f.is_file() and f.suffix.lower() in (".mp4", ".mkv", ".mov", ".m4v", ".ts")
    )
    if vids:
        return vids[0]
    # 兜底递归找 Season 01 下第一集
    for f in sorted(p.rglob("*")):
        if f.is_file() and f.suffix.lower() in (".mp4", ".mkv", ".mov", ".m4v", ".ts"):
            return f
    return None


def _ffprobe_info(
    target: str,
    headers: dict[str, str] | None = None,
    proxy_url: str = "",
    timeout: float = 14.0,
) -> dict[str, Any] | None:
    """用 ffprobe 读取本地文件或远端流头元数据（时长、分辨率、编码），不下载正文。"""
    cmd = ["ffprobe", "-v", "error"]
    is_remote = target.startswith(("http://", "https://"))
    if is_remote:
        if proxy_url and not any(h in target for h in ("127.0.0.1", "localhost", "192.168.")):
            cmd.extend(["-http_proxy", proxy_url])
        if headers:
            hdr_lines = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if v)
            if hdr_lines:
                cmd.extend(["-headers", hdr_lines])
    cmd.extend([
        "-show_entries", "format=duration:stream=codec_type,codec_name,width,height",
        "-of", "json",
        target,
    ])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout or "{}")
        dur = float((data.get("format") or {}).get("duration") or 0.0)
        w = h = 0
        vcodec = ""
        for st in (data.get("streams") or []):
            if st.get("codec_type") == "video":
                w = int(st.get("width") or 0)
                h = int(st.get("height") or 0)
                vcodec = str(st.get("codec_name") or "")
                if w > 0 and h > 0:
                    break
        if dur <= 0 and w <= 0:
            return None
        return {
            "duration": round(max(0.0, dur), 1),
            "width": w,
            "height": h,
            "codec": vcodec,
        }
    except Exception:
        return None


def _resolve_best_remote_eps(remote_eps: int, remote_remark: str, info_eps: int) -> int:
    """结合列表 remark 与详情流返回集数，规避七猫翻倍虚报(如36 vs 18)和黄豆单集兜底(如1 vs 21)。"""
    rm_eps = extract_ep_count_from_remark(remote_remark)
    if rm_eps > 0:
        if info_eps <= 0:
            return rm_eps
        # 典型脏数据：七猫翻倍(info=36, remark=18) 或 黄豆只返回首集(info=1, remark=21)
        if info_eps > rm_eps * 1.4 or (info_eps == 1 and rm_eps > 1):
            return rm_eps
        return max(rm_eps, info_eps)
    if remote_eps > 0:
        return remote_eps
    return max(0, info_eps)


def _compute_dhash_at(
    target: str,
    seek_sec: float,
    headers: dict[str, str] | None = None,
    proxy_url: str = "",
    timeout: float = 14.0,
    crop_center: bool = False,
) -> int | None:
    """使用 ffmpeg 在指定秒数抽取 9x8 灰度原始帧（仅 72 字节）计算 64 位 dHash；支持中心去边消除水印/黑边。"""
    cmd = ["ffmpeg", "-v", "error"]
    is_remote = target.startswith(("http://", "https://"))
    if is_remote:
        if proxy_url and not any(h in target for h in ("127.0.0.1", "localhost", "192.168.")):
            cmd.extend(["-http_proxy", proxy_url])
        if headers:
            hdr_lines = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if v)
            if hdr_lines:
                cmd.extend(["-headers", hdr_lines])
    vf = "crop=iw*0.86:ih*0.86,scale=9:8,format=gray" if crop_center else "scale=9:8,format=gray"
    cmd.extend([
        "-ss", f"{max(0.0, seek_sec):.1f}",
        "-i", target,
        "-frames:v", "1",
        "-vf", vf,
        "-f", "rawvideo",
        "pipe:1",
    ])
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
        raw = proc.stdout or b""
        if proc.returncode != 0 or len(raw) < 72:
            return None
        bits = 0
        for row in range(8):
            off = row * 9
            for col in range(8):
                bits = (bits << 1) | (1 if raw[off + col] > raw[off + col + 1] else 0)
        return bits
    except Exception:
        return None


def _hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def _fmt_dur(sec: float) -> str:
    s = max(0, int(round(sec)))
    h, rem = divmod(s, 3600)
    m, sec_r = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec_r:02d}" if h else f"{m:02d}:{sec_r:02d}"


def _compare_sync(
    local_file: Path | None,
    remote_url: str,
    remote_headers: dict[str, str],
    remote_proxy: str,
    local_eps: int,
    remote_eps: int,
    include_dhash: bool,
) -> dict[str, Any]:
    local_info = _ffprobe_info(str(local_file)) if local_file else None
    remote_info = _ffprobe_info(remote_url, headers=remote_headers, proxy_url=remote_proxy) if remote_url else None
    is_local_merged = bool(local_file and _MERGED_FILE_RE.search(local_file.name))

    dur_diff: float | None = None
    if local_info and remote_info and local_info["duration"] > 0 and remote_info["duration"] > 0:
        dur_diff = round(abs(local_info["duration"] - remote_info["duration"]), 1)

    dhash_distances: list[int] = []
    dhash_mode = "normal"
    points: list[float] = []
    local_hashes: dict[float, int] = {}
    if include_dhash and local_file and remote_url:
        ref_dur = min(
            local_info["duration"] if (local_info and local_info["duration"] > 0) else 60.0,
            remote_info["duration"] if (remote_info and remote_info["duration"] > 0) else 60.0,
        )
        points = [min(10.0, max(1.0, ref_dur * 0.15))]
        if ref_dur >= 40:
            points.append(min(60.0, ref_dur * 0.45))
        for pt in points:
            hl = _compute_dhash_at(str(local_file), pt)
            if hl is not None:
                local_hashes[pt] = hl
            hr = _compute_dhash_at(remote_url, pt, headers=remote_headers, proxy_url=remote_proxy)
            if hl is not None and hr is not None:
                dhash_distances.append(_hamming_distance(hl, hr))

        # 灰区补偿（13~26）：自动启用中心去边重算（消除台标水印/微黑边），并在时长接近时容忍 ±2s 片头偏移
        prelim_min = min(dhash_distances) if dhash_distances else None
        prelim_same_dur = (not is_local_merged) and dur_diff is not None and dur_diff <= 5.0
        if prelim_min is not None and 13 <= prelim_min <= 26 and points:
            pt0 = points[0]
            hl_c = _compute_dhash_at(str(local_file), pt0, crop_center=True)
            hr_c = _compute_dhash_at(remote_url, pt0, headers=remote_headers, proxy_url=remote_proxy, crop_center=True)
            if hl_c is not None and hr_c is not None:
                d_c = _hamming_distance(hl_c, hr_c)
                if d_c < prelim_min:
                    dhash_distances.append(d_c)
                    dhash_mode = "center_crop"
                    prelim_min = d_c
            if prelim_min > 12 and prelim_same_dur and pt0 in local_hashes:
                for delta in (-2.0, 2.0):
                    hr_off = _compute_dhash_at(
                        remote_url, max(0.5, pt0 + delta),
                        headers=remote_headers, proxy_url=remote_proxy,
                    )
                    if hr_off is not None:
                        d_off = _hamming_distance(local_hashes[pt0], hr_off)
                        if d_off < prelim_min:
                            dhash_distances.append(d_off)
                            dhash_mode = "offset_matched"
                            prelim_min = d_off
                            if d_off <= 8:
                                break

    min_hamming = min(dhash_distances) if dhash_distances else None
    similarity_pct = round((64 - min_hamming) * 100.0 / 64.0, 1) if min_hamming is not None else None

    # 综合判定（本地为合并包时忽略总时长差，仅以画面 dHash 为准）
    same_visual = min_hamming is not None and min_hamming <= 12
    diff_visual = min_hamming is not None and min_hamming >= 22
    same_dur = (not is_local_merged) and dur_diff is not None and dur_diff <= 5.0
    diff_dur = (not is_local_merged) and dur_diff is not None and dur_diff >= 30.0
    local_px = (local_info["width"] * local_info["height"]) if local_info else 0
    remote_px = (remote_info["width"] * remote_info["height"]) if remote_info else 0
    higher_res = bool(remote_px > local_px * 1.3 and local_px > 0)
    more_eps = bool(remote_eps > local_eps and local_eps > 0)

    if diff_visual and same_dur:
        verdict = "maybe_same_recut"
        badge = "时长吻合 · 疑似不同压制/裁边版"
        if higher_res:
            badge = "时长吻合 · 新源画质更高"
        summary = (
            f"第 1 集时长仅差 {dur_diff:.1f} 秒，但画面特征差异较大（相似度 {similarity_pct:.1f}%），"
            "可能是片头偏移、加水印或裁边压制版本，建议按画质与集数确认。"
        )
    elif diff_visual or (diff_dur and not same_visual):
        verdict = "diff_version"
        badge = "疑似不同版本"
        summary = "第 1 集时长或画面差异较大，可能是另一部剧、剪辑版或合集。"
    elif same_visual or same_dur:
        merged_note = (
            f"本地为合并包，时长与单集不同属正常；画面特征高度吻合（相似度 {similarity_pct:.1f}%）。"
            if (is_local_merged and similarity_pct is not None)
            else "第 1 集时长与画面特征高度吻合，"
        )
        if higher_res and more_eps:
            verdict = "same_show_better"
            badge = "高度疑似同部 · 更高清且集数更多"
            summary = f"{merged_note}且新源分辨率更高、集数更多，推荐考虑替换或补全。"
        elif higher_res:
            verdict = "same_show_higher_res"
            badge = "高度疑似同部 · 新源画质更高"
            summary = f"{merged_note}新源分辨率更高，可按需替换。"
        elif more_eps:
            verdict = "same_show_more_eps"
            badge = "高度疑似同部 · 新源集数更多"
            summary = f"{merged_note}但新源有 {remote_eps} 集（本地 {local_eps} 集）。"
        else:
            verdict = "same_show"
            badge = "高度疑似同一部"
            summary = f"{merged_note}建议直接观看本地版本避免重复占空间。"
    elif is_local_merged and min_hamming is not None and 13 <= min_hamming <= 21:
        verdict = "maybe_same_merged"
        badge = "合并包 · 画面中等相似，请人工确认"
        summary = (
            f"本地为合并包，时长与单集不同属正常；第 1 集画面相似度 {similarity_pct:.1f}%（处于灰区），"
            "可能是片头偏移、加水印或不同压制版，建议结合画质与集数确认。"
        )
    elif more_eps:
        verdict = "maybe_more_eps"
        badge = "同名 · 新源集数更多"
        summary = f"未能完整提取对比信息，但新源集数更多（{remote_eps} vs {local_eps}）。"
    else:
        verdict = "unknown"
        badge = "同名 · 请人工确认"
        summary = "暂无法取得足够流信息完成自动判定，请按集数与标题决定。"

    return {
        "ok": True,
        "local": {
            "file": str(local_file) if local_file else "",
            "is_merged": is_local_merged,
            "episode_count": local_eps,
            "duration": local_info["duration"] if local_info else 0,
            "duration_text": _fmt_dur(local_info["duration"]) if local_info else "-",
            "resolution": f"{local_info['width']}x{local_info['height']}" if (local_info and local_info["width"]) else "-",
            "codec": local_info["codec"] if local_info else "-",
        },
        "remote": {
            "episode_count": remote_eps,
            "duration": remote_info["duration"] if remote_info else 0,
            "duration_text": _fmt_dur(remote_info["duration"]) if remote_info else "-",
            "resolution": f"{remote_info['width']}x{remote_info['height']}" if (remote_info and remote_info["width"]) else "-",
            "codec": remote_info["codec"] if remote_info else "-",
        },
        "dur_diff_sec": dur_diff,
        "dhash_hamming": min_hamming,
        "dhash_mode": dhash_mode,
        "visual_similarity_pct": similarity_pct,
        "verdict": verdict,
        "badge": badge,
        "summary": summary,
    }


async def compare_cross_media(
    local_path: str,
    remote_provider_id: str,
    remote_item_id: str,
    local_eps: int = 0,
    remote_eps: int = 0,
    remote_remark: str = "",
    include_dhash: bool = True,
) -> dict[str, Any]:
    """异步执行跨源第 1 集深度对比（流解析在协程，ffprobe/ffmpeg 抽帧在线程池）。"""
    local_file = _pick_first_local_video(local_path)
    settings = load_settings()
    client = HappyCapyClient(settings["widgets_url"], timeout=15.0)
    use_proxy = get_provider_proxy(remote_provider_id)
    proxy_url = str(settings.get("proxy_url") or "") if use_proxy else ""

    remote_url = ""
    remote_headers: dict[str, str] = {}
    info_eps = 0
    try:
        info = await client.resolve_stream_info(remote_provider_id, remote_item_id, 1)
        if info and info.get("url"):
            remote_url = _unwrap_hc_stream_url(str(info["url"]))
            remote_headers = {str(k): str(v) for k, v in (info.get("headers") or {}).items() if v}
        if info:
            info_eps = int(info.get("episode_count") or 0)
    except Exception:
        pass

    final_remote_eps = _resolve_best_remote_eps(remote_eps, remote_remark, info_eps)

    return await asyncio.to_thread(
        _compare_sync,
        local_file,
        remote_url,
        remote_headers,
        proxy_url,
        local_eps,
        final_remote_eps,
        include_dhash,
    )
