"""NAS 下载目录多格式浏览、文本预览与防卡死 Range 流式播放路由。

支持：
- 视频：mp4 / mkv / webm / mov / m4v / avi / flv / ts
- 音频/音乐：mp3 / m4a / flac / wav / ogg / aac / opus / wma
- 电子书/文档：pdf / txt / md / epub / log / srt / vtt / nfo
安全与稳定性设计：
- 严格白名单根目录（Path.resolve() + is_relative_to 防路径穿越）
- 仅做当前目录单层 os.scandir（严禁递归全盘扫描）
- 自动忽略群晖系统目录（@eaDir/#recycle/#snapshot）与临时下载文件
- /stream 采用分块线程池读取 + HTTP Range 206 支持，断开连接自动释放句柄，绝不阻塞主事件循环
"""
from __future__ import annotations

import asyncio
import mimetypes
import os
import re
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, StreamingResponse

from .config import AUDIOBOOK_ROOT, DOWNLOAD_ROOT, MEDIA_BASE_DIR

router = APIRouter(prefix="/api/media", tags=["media_browser"])

# 扩展名分类集合
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".flv", ".ts"}
AUDIO_EXTS = {".mp3", ".m4a", ".flac", ".wav", ".ogg", ".aac", ".opus", ".wma"}
PDF_EXTS = {".pdf"}
TEXT_EXTS = {".txt", ".md", ".log", ".srt", ".vtt", ".nfo", ".json", ".csv"}
EBOOK_EXTS = {".epub", ".mobi", ".azw3"}
ALL_MEDIA_EXTS = VIDEO_EXTS | AUDIO_EXTS | PDF_EXTS | TEXT_EXTS | EBOOK_EXTS

SKIP_DIRS = {"@eaDir", "#recycle", "#snapshot", ".Trash", "__MACOSX"}
SKIP_EXTS = {".part", ".tmp", ".ytdl", ".crdownload", ".aria2", ".download"}

CHUNK_SIZE = 256 * 1024  # 256 KB 分块，兼顾吞吐与快速取消释放
MAX_TEXT_BYTES = 2 * 1024 * 1024  # 文本在线预览上限 2 MB，防大文件卡死
MAX_LIST_ENTRIES = 1000  # 单目录返回条目保护上限

_EXTRA_MIMES = {
    ".mkv": "video/x-matroska",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".ts": "video/mp2t",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".wav": "audio/wav",
    ".aac": "audio/aac",
    ".pdf": "application/pdf",
    ".epub": "application/epub+zip",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".srt": "text/plain; charset=utf-8",
    ".vtt": "text/vtt; charset=utf-8",
    ".nfo": "text/plain; charset=utf-8",
}

_NAT_RE = re.compile(r"(\d+)")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _natural_key(s: str) -> list[Any]:
    return [int(p) if p.isdigit() else p.lower() for p in _NAT_RE.split(s)]


def _get_roots() -> dict[str, dict[str, Any]]:
    return {
        "downloads": {"id": "downloads", "title": "下载目录", "path": MEDIA_BASE_DIR},
        "audiobooks": {"id": "audiobooks", "title": "有声书 / 音频", "path": AUDIOBOOK_ROOT},
    }


def _classify_ext(ext: str) -> str:
    e = ext.lower()
    if e in VIDEO_EXTS:
        return "video"
    if e in AUDIO_EXTS:
        return "audio"
    if e in PDF_EXTS:
        return "pdf"
    if e in TEXT_EXTS:
        return "text"
    if e in EBOOK_EXTS:
        return "ebook"
    return "other"


def _guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _EXTRA_MIMES:
        return _EXTRA_MIMES[ext]
    mt, _ = mimetypes.guess_type(str(path))
    return mt or "application/octet-stream"


def _is_under(target: Path, base: Path) -> bool:
    try:
        target.relative_to(base)
        return True
    except ValueError:
        return False


def _resolve_safe_path(root_id: str, rel_path: str) -> tuple[Path, Path]:
    """根据 root_id + 相对路径解析出绝对安全路径；越权直接抛出 403。"""
    roots = _get_roots()
    meta = roots.get(root_id)
    if not meta:
        raise HTTPException(status_code=400, detail=f"未知根目录: {root_id}")
    base = meta["path"].resolve()
    raw_norm = (rel_path or "").replace("\\", "/").strip()
    if "\x00" in raw_norm:
        raise HTTPException(status_code=400, detail="非法路径")
    if raw_norm.startswith("/") or re.match(r"^[a-zA-Z]:", raw_norm):
        raise HTTPException(status_code=403, detail="禁止访问白名单目录以外的绝对路径")
    raw_rel = raw_norm.lstrip("/")
    candidate = (base / raw_rel).resolve() if raw_rel else base
    if not _is_under(candidate, base):
        raise HTTPException(status_code=403, detail="禁止访问白名单目录以外的路径")
    return base, candidate


def _resolve_abs_path(abs_path: str) -> tuple[str, Path, Path]:
    """将任务记录里的容器绝对路径映射回 (root_id, root_base, target_path)。"""
    raw = (abs_path or "").strip()
    if not raw or "\x00" in raw:
        raise HTTPException(status_code=400, detail="路径为空或非法")
    candidate = Path(raw).resolve()
    allowed_roots = [
        ("downloads", MEDIA_BASE_DIR.resolve()),
        ("audiobooks", AUDIOBOOK_ROOT.resolve()),
        ("downloads", DOWNLOAD_ROOT.resolve()),
    ]
    for rid, base in allowed_roots:
        if _is_under(candidate, base):
            return rid, base, candidate
    raise HTTPException(status_code=403, detail="文件路径不在允许浏览的目录内")


def _list_dir_sync(
    root_id: str,
    rel_path: str,
    media_filter: str,
    sort_by: str,
    keyword: str,
) -> dict[str, Any]:
    base, target = _resolve_safe_path(root_id, rel_path)
    if not target.exists():
        return {
            "root": root_id,
            "path": "",
            "exists": False,
            "breadcrumbs": [],
            "entries": [],
            "total": 0,
            "truncated": False,
        }
    if not target.is_dir():
        raise HTTPException(status_code=400, detail="目标路径不是目录")

    clean_rel = "" if target == base else target.relative_to(base).as_posix()
    breadcrumbs: list[dict[str, str]] = []
    if clean_rel:
        acc: list[str] = []
        for part in clean_rel.split("/"):
            acc.append(part)
            breadcrumbs.append({"name": part, "path": "/".join(acc)})

    kw = (keyword or "").strip().lower()
    entries: list[dict[str, Any]] = []
    truncated = False

    try:
        with os.scandir(target) as it:
            for entry in it:
                name = entry.name
                if name.startswith(".") or name in SKIP_DIRS:
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if kw and kw not in name.lower():
                    continue
                if is_dir:
                    if media_filter not in ("all", "dir"):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                        mtime = int(st.st_mtime)
                    except OSError:
                        mtime = 0
                    sub_rel = f"{clean_rel}/{name}" if clean_rel else name
                    entries.append({
                        "name": name,
                        "path": sub_rel,
                        "root": root_id,
                        "is_dir": True,
                        "kind": "dir",
                        "ext": "",
                        "size": 0,
                        "mtime": mtime,
                    })
                else:
                    if media_filter == "dir":
                        continue
                    ext = Path(name).suffix.lower()
                    if ext in SKIP_EXTS:
                        continue
                    kind = _classify_ext(ext)
                    if media_filter == "video" and kind != "video":
                        continue
                    if media_filter == "audio" and kind != "audio":
                        continue
                    if media_filter == "doc" and kind not in ("pdf", "text", "ebook"):
                        continue
                    if media_filter == "all" and kind == "other":
                        # 全部模式下仍展示媒体和常见文档，避免混入杂乱缓存文件
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                        size = int(st.st_size)
                        mtime = int(st.st_mtime)
                    except OSError:
                        continue
                    sub_rel = f"{clean_rel}/{name}" if clean_rel else name
                    entries.append({
                        "name": name,
                        "path": sub_rel,
                        "root": root_id,
                        "is_dir": False,
                        "kind": kind,
                        "ext": ext,
                        "size": size,
                        "mtime": mtime,
                    })
                if len(entries) >= MAX_LIST_ENTRIES:
                    truncated = True
                    break
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=f"无权限读取目录: {exc}") from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"读取目录失败: {exc}") from exc

    if sort_by == "name":
        entries.sort(key=lambda x: (0 if x["is_dir"] else 1, _natural_key(x["name"])))
    elif sort_by == "size":
        entries.sort(key=lambda x: (0 if x["is_dir"] else 1, -int(x["size"]), _natural_key(x["name"])))
    else:  # mtime 默认按最新修改倒序，文件夹优先
        entries.sort(key=lambda x: (0 if x["is_dir"] else 1, -int(x["mtime"]), _natural_key(x["name"])))

    return {
        "root": root_id,
        "path": clean_rel,
        "exists": True,
        "breadcrumbs": breadcrumbs,
        "entries": entries,
        "total": len(entries),
        "truncated": truncated,
    }


@router.get("/roots")
async def list_media_roots() -> dict[str, Any]:
    out: list[dict[str, Any]] = []
    for rid, meta in _get_roots().items():
        p: Path = meta["path"]
        out.append({"id": rid, "title": meta["title"], "exists": p.exists() and p.is_dir()})
    return {"roots": out}


@router.get("/list")
async def list_media_dir(
    root: str = Query("downloads"),
    path: str = Query(""),
    filter: str = Query("all"),  # all | video | audio | doc | dir
    sort: str = Query("mtime"),  # mtime | name | size
    q: str = Query(""),
) -> dict[str, Any]:
    return await run_in_threadpool(_list_dir_sync, root, path, filter, sort, q)


def _expand_playlist_sync(target_abs: str, root_id: str, rel_path: str) -> dict[str, Any]:
    if target_abs:
        rid, base, target = _resolve_abs_path(target_abs)
    else:
        rid = root_id
        base, target = _resolve_safe_path(root_id, rel_path)
    if not target.exists():
        raise HTTPException(status_code=404, detail="文件或目录不存在")

    items: list[dict[str, Any]] = []
    if target.is_file():
        ext = target.suffix.lower()
        kind = _classify_ext(ext)
        if kind == "other":
            raise HTTPException(status_code=400, detail=f"暂不支持在线预览该格式: {ext}")
        st = target.stat()
        rel = target.relative_to(base).as_posix()
        items.append({
            "name": target.name,
            "abs_path": str(target),
            "root": rid,
            "path": rel,
            "kind": kind,
            "ext": ext,
            "size": int(st.st_size),
        })
        return {"title": target.name, "is_dir": False, "items": items}

    # 目录：单层读取可播放的视频/音频/文档并自然排序
    try:
        with os.scandir(target) as it:
            for entry in it:
                name = entry.name
                if name.startswith(".") or name in SKIP_DIRS:
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    ext = Path(name).suffix.lower()
                    if ext in SKIP_EXTS:
                        continue
                    kind = _classify_ext(ext)
                    if kind == "other":
                        continue
                    st = entry.stat(follow_symlinks=False)
                    full = Path(entry.path).resolve()
                    if not _is_under(full, base):
                        continue
                    items.append({
                        "name": name,
                        "abs_path": str(full),
                        "root": rid,
                        "path": full.relative_to(base).as_posix(),
                        "kind": kind,
                        "ext": ext,
                        "size": int(st.st_size),
                    })
                except OSError:
                    continue
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"读取目录失败: {exc}") from exc

    items.sort(key=lambda x: _natural_key(x["name"]))
    return {"title": target.name, "is_dir": True, "items": items}


@router.get("/playlist")
async def get_media_playlist(
    abs_path: str = Query(""),
    root: str = Query("downloads"),
    path: str = Query(""),
) -> dict[str, Any]:
    """将单文件或多集文件夹展开为有序播放/阅读列表（供独立 Tab 与队列快捷播放复用）。"""
    return await run_in_threadpool(_expand_playlist_sync, abs_path, root, path)


def _read_text_preview_sync(target_abs: str, root_id: str, rel_path: str) -> dict[str, Any]:
    if target_abs:
        _, _, target = _resolve_abs_path(target_abs)
    else:
        _, target = _resolve_safe_path(root_id, rel_path)
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    size = target.stat().st_size
    truncated = size > MAX_TEXT_BYTES
    with target.open("rb") as f:
        raw = f.read(MAX_TEXT_BYTES)
    encoding = "utf-8"
    text = ""
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            text = raw.decode(enc)
            encoding = enc
            break
        except UnicodeDecodeError:
            continue
    return {
        "name": target.name,
        "size": int(size),
        "encoding": encoding,
        "truncated": truncated,
        "max_bytes": MAX_TEXT_BYTES,
        "content": text,
    }


@router.get("/text")
async def preview_text_file(
    abs_path: str = Query(""),
    root: str = Query("downloads"),
    path: str = Query(""),
) -> dict[str, Any]:
    """安全预览 TXT / MD / LOG / SRT / NFO 等文本文件（自动识别 UTF-8 / GB18030，上限 2MB）。"""
    return await run_in_threadpool(_read_text_preview_sync, abs_path, root, path)


def _read_chunk(fp: Any, count: int) -> bytes:
    return fp.read(count)


async def _stream_file_range(file_path: Path, start: int, length: int) -> AsyncIterator[bytes]:
    """分块异步流式读取，客户端断开或异常时立即关闭句柄，绝不阻塞主事件循环。"""
    fp = None
    try:
        fp = await run_in_threadpool(file_path.open, "rb")
        await run_in_threadpool(fp.seek, start)
        remaining = length
        while remaining > 0:
            to_read = min(CHUNK_SIZE, remaining)
            chunk = await run_in_threadpool(_read_chunk, fp, to_read)
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk
    except (asyncio.CancelledError, BrokenPipeError, ConnectionResetError, OSError):
        return
    finally:
        if fp is not None:
            try:
                await run_in_threadpool(fp.close)
            except Exception:
                pass


@router.get("/stream")
async def stream_media_file(
    request: Request,
    abs_path: str = Query(""),
    root: str = Query("downloads"),
    path: str = Query(""),
    download: bool = Query(False),
):
    """安全流式传输视频/音乐/PDF/电子书，完整支持 HTTP Range (206) 拖动与并发断开释放。"""
    try:
        if abs_path:
            _, _, target = _resolve_abs_path(abs_path)
        else:
            _, target = _resolve_safe_path(root, path)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"路径解析失败: {exc}") from exc

    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    ext = target.suffix.lower()
    if ext not in ALL_MEDIA_EXTS:
        raise HTTPException(status_code=403, detail=f"不支持的媒体格式: {ext}")

    try:
        file_size = target.stat().st_size
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"读取文件属性失败: {exc}") from exc

    mime = _guess_mime(target)
    encoded_name = quote(target.name)
    disp = "attachment" if download else "inline"
    base_headers = {
        "Accept-Ranges": "bytes",
        "Content-Disposition": f"{disp}; filename*=UTF-8''{encoded_name}",
        "Cache-Control": "no-cache",
    }

    range_header = (request.headers.get("range") or "").strip()
    if not range_header:
        base_headers["Content-Length"] = str(file_size)
        return StreamingResponse(
            _stream_file_range(target, 0, file_size),
            status_code=200,
            media_type=mime,
            headers=base_headers,
        )

    m = _RANGE_RE.match(range_header)
    if not m or file_size == 0:
        return JSONResponse(
            {"detail": "无效的 Range 请求头"},
            status_code=416,
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    start_str, end_str = m.group(1), m.group(2)
    if start_str == "" and end_str == "":
        return JSONResponse(
            {"detail": "无效的 Range 范围"},
            status_code=416,
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    if start_str == "":
        suffix_len = int(end_str)
        start = max(0, file_size - suffix_len)
        end = file_size - 1
    else:
        start = int(start_str)
        end = int(end_str) if end_str else file_size - 1
        if start >= file_size:
            return JSONResponse(
                {"detail": "Range 起点超出文件大小"},
                status_code=416,
                headers={"Content-Range": f"bytes */{file_size}"},
            )
        end = min(end, file_size - 1)

    if end < start:
        return JSONResponse(
            {"detail": "Range 范围倒置"},
            status_code=416,
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    length = end - start + 1
    base_headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
    base_headers["Content-Length"] = str(length)
    return StreamingResponse(
        _stream_file_range(target, start, length),
        status_code=206,
        media_type=mime,
        headers=base_headers,
    )
