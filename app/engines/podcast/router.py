"""有声书 / 播客转换 API 路由。"""
from __future__ import annotations

import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel

from . import file_book as fb
from . import search as search_svc
from . import service as svc

router = APIRouter(prefix="/api/engines/podcast", tags=["podcast"])


class PodAddReq(BaseModel):
    urls: str
    book_name: str = ""
    audio_format: str = "m4a"
    limit: int = 15
    use_proxy: bool | None = None


class PodSubReq(BaseModel):
    url: str
    book_name: str = ""
    audio_format: str = "m4a"
    limit: int = 15
    use_proxy: bool | None = None
    run_now: bool = True


class PodIdReq(BaseModel):
    id: str


class PodPauseReq(BaseModel):
    paused: bool


class PodPriorityReq(BaseModel):
    low_priority: bool


@router.get("/state")
async def get_state() -> dict[str, Any]:
    with svc.STATE_LOCK:
        next_ts = float(svc.SUBS_STATE.get("next_sync_at") or time.time())
        return {
            "storage": svc.get_storage_stats(),
            "current": svc.QUEUE_STATE["current"],
            "pending": svc.QUEUE_STATE["pending"],
            "history": svc.QUEUE_STATE["history"][:40],
            "paused": bool(svc.QUEUE_STATE.get("paused", False)),
            "low_priority": bool(svc.QUEUE_STATE.get("low_priority", True)),
            "yield_reason": svc.YIELD_REASON,
            "subscriptions": svc.SUBS_STATE["items"],
            "last_sync_at": svc.SUBS_STATE.get("last_sync_at") or "尚未执行",
            "next_sync_at": datetime.fromtimestamp(next_ts).strftime("%Y-%m-%d %H:%M:%S"),
        }


@router.post("/queue/pause")
async def queue_pause(req: PodPauseReq) -> dict[str, Any]:
    return {"success": True, "paused": svc.set_paused(req.paused)}


@router.post("/queue/priority")
async def queue_priority(req: PodPriorityReq) -> dict[str, Any]:
    return {"success": True, "low_priority": svc.set_low_priority(req.low_priority)}


class PodTtsConfigReq(BaseModel):
    fallback_to_edge: bool | None = None
    default_node_id: str | None = None
    default_voice: str | None = None
    default_bitrate: str | None = None
    nodes: list[dict[str, Any]] | None = None


class PodTtsProbeReq(BaseModel):
    url: str


class PodFileConvertReq(BaseModel):
    source_path: str
    book_name: str = ""
    folder_mode: str = "merge_book"  # merge_book | batch_books
    combine_single: bool = False
    max_file_mb: int = 200
    audio_format: str = "m4a"
    bitrate: str = "96k"
    node_id: str = "nas_edge"
    voice: str = "zh-CN-XiaoxiaoNeural"
    rate: int = 0
    limit: int = 30


@router.get("/tts/config")
async def get_tts_config() -> dict[str, Any]:
    cfg = fb.load_tts_config()
    return {**cfg, "edge_voices": fb.EDGE_VOICES, "bitrates": ["64k", "96k", "128k", "192k"]}


@router.post("/tts/config")
async def update_tts_config(req: PodTtsConfigReq) -> dict[str, Any]:
    saved = fb.save_tts_config(req.model_dump(exclude_none=True))
    return {"success": True, **saved, "edge_voices": fb.EDGE_VOICES}


@router.get("/tts/preview")
async def preview_tts_voice(
    voice: str = Query("zh-CN-XiaoxiaoNeural"),
    rate: int = Query(0, ge=-40, le=60),
    node_id: str = Query("nas_edge"),
) -> Response:
    try:
        data = await run_in_threadpool(fb.synth_preview_mp3, voice, rate, node_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"试听合成失败: {exc}") from exc
    return Response(content=data, media_type="audio/mpeg", headers={"Cache-Control": "public, max-age=3600"})


@router.post("/tts/probe")
async def probe_tts(req: PodTtsProbeReq) -> dict[str, Any]:
    ok, msg = await run_in_threadpool(fb.probe_tts_node, req.url)
    return {"ok": ok, "message": msg}


def _enqueue_file_task(
    source_path: str,
    book_name: str,
    audio_format: str,
    bitrate: str,
    node_id: str,
    voice: str,
    rate: int,
    limit: int,
    allow_dir: bool = False,
    combine_single: bool = False,
    max_file_mb: int = 200,
) -> dict[str, Any]:
    fp = fb.resolve_safe_source_path(source_path, allow_dir=allow_dir)
    if fp.is_file() and fp.suffix.lower() not in fb.SUPPORTED_EXTS:
        raise ValueError(f"暂不支持的文件格式: {fp.suffix}")
    final_book = (book_name or "").strip() or (fp.name if fp.is_dir() else fp.stem)
    lbl = f"文件夹合集《{final_book}》" if fp.is_dir() else f"文件转书《{final_book}》"
    item = {
        "id": uuid.uuid4().hex[:10],
        "url": f"file://{fp}",
        "source_path": str(fp),
        "output_dir": str(svc.get_podcast_download_dir()),
        "kind": "local_file",
        "label": lbl,
        "book_name": final_book,
        "combine_single": bool(combine_single),
        "max_file_mb": max(0, min(int(max_file_mb if max_file_mb is not None else 200), 4096)),
        "audio_format": "mp3" if audio_format == "mp3" else "m4a",
        "bitrate": bitrate if bitrate in fb.ALLOWED_BITRATES else "96k",
        "node_id": (node_id or "nas_edge").strip(),
        "voice": (voice or "zh-CN-XiaoxiaoNeural").strip(),
        "rate": max(-40, min(60, int(rate or 0))),
        "limit": max(0, min(int(limit if limit is not None else 30), 5000)),
        "source": "file",
        "status": "pending",
        "progress": 0.0,
        "note": "排队等待中",
        "added_at": svc.now_str(),
    }
    with svc.STATE_LOCK:
        svc.QUEUE_STATE["pending"].append(item)
        svc._save_queue()
    svc.append_log("INFO", f"已加入有声书队列: {lbl} ({item['bitrate']})")
    svc.WAKEUP_EVENT.set()
    return item


@router.post("/files/convert")
async def convert_file_to_audiobook(req: PodFileConvertReq) -> dict[str, Any]:
    try:
        sp = fb.resolve_safe_source_path(req.source_path, allow_dir=True)
        if sp.is_dir() and req.folder_mode == "batch_books":
            files = sorted(
                (p for p in sp.iterdir() if p.is_file() and p.suffix.lower() in fb.SUPPORTED_EXTS),
                key=lambda x: fb._natural_sort_key(x.name),
            )
            if not files:
                raise ValueError("该文件夹内未找到支持的电子书或音视频文件")
            items = [
                _enqueue_file_task(
                    str(f), f.stem, req.audio_format, req.bitrate,
                    req.node_id, req.voice, req.rate, req.limit, allow_dir=False, combine_single=req.combine_single, max_file_mb=req.max_file_mb,
                )
                for f in files
            ]
            return {"success": True, "added": len(items), "mode": "batch_books", "items": items}
        item = _enqueue_file_task(
            str(sp), req.book_name, req.audio_format, req.bitrate,
            req.node_id, req.voice, req.rate, req.limit, allow_dir=True, combine_single=req.combine_single, max_file_mb=req.max_file_mb,
        )
        return {"success": True, "added": 1, "mode": "merge_book" if sp.is_dir() else "single_file", "item": item}
    except (ValueError, PermissionError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/files/upload")
async def upload_and_convert_file(
    file: UploadFile = File(...),
    book_name: str = Form(""),
    audio_format: str = Form("m4a"),
    bitrate: str = Form("96k"),
    node_id: str = Form("nas_edge"),
    voice: str = Form("zh-CN-XiaoxiaoNeural"),
    rate: int = Form(0),
    limit: int = Form(30),
    combine_single: bool = Form(False),
    max_file_mb: int = Form(200),
) -> dict[str, Any]:
    raw_name = Path(str(file.filename or "book.txt")).name
    ext = Path(raw_name).suffix.lower()
    if ext not in fb.SUPPORTED_EXTS:
        raise HTTPException(status_code=400, detail=f"暂不支持的文件格式: {ext}")
    fb.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    safe_stem = fb.sanitize_name(Path(raw_name).stem, max_len=60, fallback="book")
    dest = fb.UPLOAD_DIR / f"{safe_stem}_{uuid.uuid4().hex[:6]}{ext}"
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="上传文件为空")
    dest.write_bytes(data)
    item = _enqueue_file_task(
        str(dest), (book_name or "").strip() or safe_stem, audio_format, bitrate,
        node_id, voice, rate, limit, combine_single=combine_single, max_file_mb=max_file_mb,
    )
    return {"success": True, "item": item, "uploaded_path": str(dest)}


@router.get("/search")
async def search_podcasts(
    q: str = Query(..., min_length=1, max_length=120),
    source: str = Query("all"),
    limit: int = Query(12, ge=1, le=25),
) -> dict[str, Any]:
    return await run_in_threadpool(search_svc.search_podcasts, query=q, source=source, limit=limit)


@router.post("/queue/add")
async def queue_add(req: PodAddReq) -> dict[str, Any]:
    res = svc.enqueue_inputs(
        req.urls,
        book_name=req.book_name,
        audio_format=req.audio_format,
        limit=req.limit,
        use_proxy=req.use_proxy,
        source="manual",
    )
    if res["added"] == 0 and res["skipped"] == 0:
        raise HTTPException(status_code=400, detail="未识别到有效的播客、RSS 或视频链接")
    return {"success": True, **res}


@router.post("/queue/cancel")
async def queue_cancel(req: PodIdReq) -> dict[str, Any]:
    res = svc.cancel_task(req.id)
    if not res.get("success"):
        raise HTTPException(status_code=404, detail=res.get("error", "未找到任务"))
    return res


@router.post("/queue/clear")
async def queue_clear() -> dict[str, Any]:
    with svc.STATE_LOCK:
        cnt = len(svc.QUEUE_STATE["pending"])
        svc.QUEUE_STATE["pending"] = []
        svc._save_queue()
    return {"success": True, "cleared": cnt}


@router.post("/subscriptions/add")
async def subs_add(req: PodSubReq) -> dict[str, Any]:
    urls = svc.extract_urls(req.url)
    if not urls:
        raise HTTPException(status_code=400, detail="请输入小宇宙播客主页、RSS 订阅源或频道链接")
    added = []
    for u in urls:
        _, label = svc.classify_source(u)
        with svc.STATE_LOCK:
            if any(s["url"] == u for s in svc.SUBS_STATE["items"]):
                continue
            item = {
                "id": uuid.uuid4().hex[:10],
                "url": u,
                "label": req.book_name.strip() or label,
                "book_name": req.book_name.strip(),
                "audio_format": req.audio_format,
                "limit": max(1, min(int(req.limit or 15), 200)),
                "use_proxy": req.use_proxy,
                "enabled": True,
                "added_at": svc.now_str(),
            }
            svc.SUBS_STATE["items"].append(item)
            svc._save_subs()
            added.append(item)
    if not added:
        raise HTTPException(status_code=400, detail="未识别到新的订阅源或已在列表中")
    if req.run_now:
        for item in added:
            svc.enqueue_inputs(
                item["url"],
                book_name=item["book_name"],
                audio_format=item["audio_format"],
                limit=item["limit"],
                use_proxy=item["use_proxy"],
                source="subscription",
            )
    return {"success": True, "added": len(added)}


@router.post("/subscriptions/toggle")
async def subs_toggle(req: PodIdReq) -> dict[str, Any]:
    with svc.STATE_LOCK:
        for s in svc.SUBS_STATE["items"]:
            if s["id"] == req.id:
                s["enabled"] = not s.get("enabled", True)
                svc._save_subs()
                return {"success": True, "enabled": s["enabled"]}
    raise HTTPException(status_code=404, detail="未找到订阅源")


@router.post("/subscriptions/delete")
async def subs_delete(req: PodIdReq) -> dict[str, Any]:
    with svc.STATE_LOCK:
        before = len(svc.SUBS_STATE["items"])
        svc.SUBS_STATE["items"] = [s for s in svc.SUBS_STATE["items"] if s["id"] != req.id]
        svc._save_subs()
        return {"success": len(svc.SUBS_STATE["items"]) < before}


@router.post("/subscriptions/sync-now")
async def subs_sync_now() -> dict[str, Any]:
    return {"success": True, "enqueued": svc.trigger_subscriptions_sync("手动触发追更")}


@router.get("/logs")
async def get_logs() -> dict[str, Any]:
    with svc.LOG_LOCK:
        if not svc.LOG_FILE.exists():
            return {"logs": "暂无运行日志"}
        lines = svc.LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    return {"logs": "\n".join(lines[-250:])}


@router.post("/logs/clear")
async def clear_logs() -> dict[str, Any]:
    with svc.LOG_LOCK:
        svc.LOG_FILE.write_text("", encoding="utf-8")
    return {"success": True}


def get_summary() -> dict[str, Any]:
    with svc.STATE_LOCK:
        active = len(svc.QUEUE_STATE["pending"]) + (1 if svc.QUEUE_STATE.get("current") else 0)
        done = sum(1 for h in svc.QUEUE_STATE["history"] if h.get("status") == "done")
        failed = sum(1 for h in svc.QUEUE_STATE["history"] if h.get("status") == "failed")
    return {
        "engine_id": "podcast",
        "active": active,
        "completed": done,
        "failed": failed,
        "download_dir": str(svc.get_podcast_download_dir()),
    }


def get_unified_tasks() -> list[dict[str, Any]]:
    status_map = {"pending": "queued", "downloading": "downloading", "done": "completed", "failed": "failed", "aborted": "canceled"}
    out: list[dict[str, Any]] = []
    target_dir = str(svc.get_podcast_download_dir())
    with svc.STATE_LOCK:
        items = ([svc.QUEUE_STATE["current"]] if svc.QUEUE_STATE.get("current") else []) + list(svc.QUEUE_STATE["pending"]) + list(svc.QUEUE_STATE["history"][:30])
        for it in items:
            st = status_map.get(str(it.get("status") or "pending"), "queued")
            out.append({
                "id": f"pod_{it['id']}",
                "engine": "podcast",
                "engine_title": "有声书 / 播客",
                "title": it.get("label") or it.get("url"),
                "status": st,
                "progress": float(it.get("progress") or (100.0 if st == "completed" else 0.0)),
                "speed": it.get("note") or "",
                "file_path": target_dir,
                "error_msg": it.get("note") if st == "failed" else "",
                "created_at": it.get("added_at") or it.get("started_at") or "",
                "updated_at": it.get("finished_at") or it.get("started_at") or it.get("added_at") or "",
            })
    return out
