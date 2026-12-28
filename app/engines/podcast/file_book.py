"""本地文件 / 电子书（TXT/MD/EPUB/PDF/音视频）转有声书核心模块。

支持：
- NAS 内置 edge-tts（默认，免配置，多中文音色，走全局代理）
- 局域网 PC / 其他端 OpenAI 兼容 /v1/audio/speech 远程 TTS 节点（支持离线自动回退）
- 音质 / 体积控制（64k / 96k / 128k / 192k），经 ffmpeg 统一输出 m4a / mp3
- 章节自动切分、逐章落盘、断点续转（已存在且非空章节自动跳过）
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

import httpx

from app.core.config import AUDIOBOOK_ROOT, DOWNLOAD_ROOT, PODCAST_CONFIG_DIR, load_global_settings
from app.core.media_meta import sanitize_name

TTS_CONFIG_FILE = PODCAST_CONFIG_DIR / "tts_config.json"
UPLOAD_DIR = PODCAST_CONFIG_DIR / "uploads"
_CFG_LOCK = threading.Lock()

TEXT_EXTS = {".txt", ".md", ".epub", ".pdf"}
MEDIA_EXTS = {".mp4", ".mkv", ".webm", ".avi", ".mov", ".m4v", ".ts", ".flv", ".mp3", ".flac", ".wav", ".m4a", ".ogg", ".opus", ".aac"}
SUPPORTED_EXTS = TEXT_EXTS | MEDIA_EXTS

ALLOWED_BITRATES = {"64k", "96k", "128k", "192k"}

EDGE_VOICES = [
    {"id": "zh-CN-XiaoxiaoNeural", "label": "晓晓（女·自然温暖，推荐）"},
    {"id": "zh-CN-YunxiNeural", "label": "云希（男·年轻旁白，推荐）"},
    {"id": "zh-CN-YunjianNeural", "label": "云健（男·沉稳说书）"},
    {"id": "zh-CN-XiaoyiNeural", "label": "晓伊（女·轻快活泼）"},
    {"id": "zh-CN-YunyangNeural", "label": "云扬（男·新闻播音）"},
    {"id": "zh-CN-liaoning-XiaobeiNeural", "label": "晓北（女·东北幽默）"},
    {"id": "zh-TW-HsiaoChenNeural", "label": "晓臻（女·台湾温柔）"},
    {"id": "en-US-AriaNeural", "label": "Aria（女·英文）"},
    {"id": "en-US-GuyNeural", "label": "Guy（男·英文）"},
]

_CHAPTER_RE = re.compile(
    r"^\s*(?:#{1,3}\s+)?(第\s*[零〇一二两三四五六七八九十百千万\d]+\s*[章回节卷部篇集].{0,40}|Chapter\s+\d+.{0,40}|楔子|序章|序言|引言|尾声|番外.{0,20})\s*$",
    re.IGNORECASE,
)


def _default_tts_config() -> dict[str, Any]:
    return {
        "fallback_to_edge": True,
        "default_node_id": "nas_edge",
        "default_voice": "zh-CN-XiaoxiaoNeural",
        "default_bitrate": "96k",
        "nodes": [],
    }


def load_tts_config() -> dict[str, Any]:
    with _CFG_LOCK:
        if TTS_CONFIG_FILE.exists():
            try:
                raw = json.loads(TTS_CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    cfg = _default_tts_config()
                    cfg["fallback_to_edge"] = bool(raw.get("fallback_to_edge", True))
                    cfg["default_node_id"] = str(raw.get("default_node_id") or "nas_edge")
                    cfg["default_voice"] = str(raw.get("default_voice") or "zh-CN-XiaoxiaoNeural")
                    br = str(raw.get("default_bitrate") or "96k")
                    cfg["default_bitrate"] = br if br in ALLOWED_BITRATES else "96k"
                    nodes = []
                    for n in raw.get("nodes") or []:
                        if not isinstance(n, dict) or not str(n.get("url") or "").strip():
                            continue
                        nodes.append({
                            "id": str(n.get("id") or uuid.uuid4().hex[:8]),
                            "name": str(n.get("name") or "PC 语音节点").strip()[:40],
                            "url": str(n.get("url") or "").strip().rstrip("/"),
                            "model": str(n.get("model") or "tts-1").strip(),
                            "voice": str(n.get("voice") or "").strip(),
                            "api_key": str(n.get("api_key") or "").strip(),
                        })
                    cfg["nodes"] = nodes
                    return cfg
            except Exception:
                pass
    return _default_tts_config()


def save_tts_config(patch: dict[str, Any]) -> dict[str, Any]:
    cur = load_tts_config()
    if "fallback_to_edge" in patch:
        cur["fallback_to_edge"] = bool(patch["fallback_to_edge"])
    if "default_node_id" in patch and patch["default_node_id"]:
        cur["default_node_id"] = str(patch["default_node_id"])
    if "default_voice" in patch and patch["default_voice"]:
        cur["default_voice"] = str(patch["default_voice"])
    if "default_bitrate" in patch:
        br = str(patch["default_bitrate"])
        cur["default_bitrate"] = br if br in ALLOWED_BITRATES else "96k"
    if "nodes" in patch and isinstance(patch["nodes"], list):
        clean_nodes = []
        for n in patch["nodes"]:
            if not isinstance(n, dict) or not str(n.get("url") or "").strip():
                continue
            clean_nodes.append({
                "id": str(n.get("id") or uuid.uuid4().hex[:8]),
                "name": str(n.get("name") or "PC 语音节点").strip()[:40],
                "url": str(n.get("url") or "").strip().rstrip("/"),
                "model": str(n.get("model") or "tts-1").strip(),
                "voice": str(n.get("voice") or "").strip(),
                "api_key": str(n.get("api_key") or "").strip(),
            })
        cur["nodes"] = clean_nodes
    with _CFG_LOCK:
        PODCAST_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = TTS_CONFIG_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(TTS_CONFIG_FILE)
    return cur


def _normalize_speech_url(url: str) -> str:
    u = url.strip().rstrip("/")
    if not u.startswith(("http://", "https://")):
        u = "http://" + u
    if u.endswith("/v1/audio/speech") or u.endswith("/audio/speech"):
        return u
    if u.endswith("/v1"):
        return u + "/audio/speech"
    return u + "/v1/audio/speech"


def probe_tts_node(url: str) -> tuple[bool, str]:
    """2s 快速探测远程 PC / 其他端 TTS 节点是否在线。"""
    target = _normalize_speech_url(url)
    base = re.sub(r"/v1/audio/speech$|/audio/speech$", "", target)
    headers = {"User-Agent": "MediaDownloader-TTSProbe/1.0"}
    for check_url in (base + "/health", base + "/v1/models", base):
        try:
            with httpx.Client(timeout=2.5, trust_env=False) as cli:
                r = cli.get(check_url, headers=headers)
                if r.status_code < 500:
                    return True, f"在线（HTTP {r.status_code}）"
        except Exception:
            continue
    return False, "无法连接（请确认节点已启动且防火墙放行端口）"


def _natural_sort_key(name: str) -> list[Any]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", name)]


def resolve_safe_source_path(raw_path: str, allow_dir: bool = False) -> Path:
    """仅允许读取 DOWNLOAD_ROOT、AUDIOBOOK_ROOT 或 UPLOAD_DIR 下的文件/目录，严防越权路径穿越。"""
    s = (raw_path or "").strip()
    if not s:
        raise ValueError("路径不能为空")
    p = Path(s).resolve()
    allowed = [DOWNLOAD_ROOT.resolve(), AUDIOBOOK_ROOT.resolve(), UPLOAD_DIR.resolve()]
    for root in allowed:
        try:
            p.relative_to(root)
            if p.exists() and (p.is_file() or (allow_dir and p.is_dir())):
                return p
            raise FileNotFoundError(f"路径不存在: {p.name}")
        except ValueError:
            continue
    raise PermissionError("仅允许选择下载目录、有声书目录或上传目录内的路径")


def resolve_safe_source_file(raw_path: str) -> Path:
    """仅允许读取 DOWNLOAD_ROOT、AUDIOBOOK_ROOT 或 UPLOAD_DIR 下的文件，严防越权路径穿越。"""
    return resolve_safe_source_path(raw_path, allow_dir=False)


def _read_text_auto(fp: Path) -> str:
    raw = fp.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _split_long_text(text: str, max_chars: int = 5000) -> list[str]:
    clean = re.sub(r"\r\n?", "\n", text).strip()
    if not clean:
        return []
    if len(clean) <= max_chars:
        return [clean]
    chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for para in clean.split("\n"):
        ps = para.strip()
        if not ps:
            continue
        if buf_len + len(ps) > max_chars and buf:
            chunks.append("\n".join(buf))
            buf = [ps]
            buf_len = len(ps)
        else:
            buf.append(ps)
            buf_len += len(ps) + 1
    if buf:
        chunks.append("\n".join(buf))
    return chunks


def _extract_txt_chapters(fp: Path) -> list[tuple[str, str]]:
    text = _read_text_auto(fp)
    lines = re.sub(r"\r\n?", "\n", text).splitlines()
    chapters: list[tuple[str, str]] = []
    cur_title = ""
    cur_body: list[str] = []
    for ln in lines:
        s = ln.strip()
        if s and len(s) <= 60 and _CHAPTER_RE.match(s):
            body_txt = "\n".join(cur_body).strip()
            if body_txt and len(body_txt) >= 10:
                chapters.append((cur_title or f"第{len(chapters) + 1}部分", body_txt))
            cur_title = s.lstrip("#").strip()
            cur_body = []
        else:
            if s:
                cur_body.append(s)
    tail = "\n".join(cur_body).strip()
    if tail:
        chapters.append((cur_title or f"第{len(chapters) + 1}部分", tail))

    # 若未识别出章节且全文很长，按 5000 字自动切分
    if len(chapters) == 1 and len(chapters[0][1]) > 6000:
        parts = _split_long_text(chapters[0][1], max_chars=5000)
        return [(f"第{i}段", txt) for i, txt in enumerate(parts, 1)]
    return chapters


class _HtmlTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = False
        self.parts: list[str] = []
        self.heading = ""
        self._in_h = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style"):
            self._skip = True
        elif t in ("h1", "h2", "h3"):
            self._in_h = True
        elif t in ("p", "div", "br", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style"):
            self._skip = False
        elif t in ("h1", "h2", "h3"):
            self._in_h = False
            self.parts.append("\n")
        elif t in ("p", "div", "li"):
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._in_h and not self.heading and data.strip():
            self.heading = data.strip()[:48]
        self.parts.append(data)


def _extract_epub_chapters(fp: Path) -> list[tuple[str, str]]:
    """纯标准库解析 EPUB 章节文本（零额外依赖）。"""
    chapters: list[tuple[str, str]] = []
    with zipfile.ZipFile(fp, "r") as zf:
        names = set(zf.namelist())
        opf_path = ""
        if "META-INF/container.xml" in names:
            c_xml = ET.fromstring(zf.read("META-INF/container.xml"))
            for elem in c_xml.iter():
                if elem.tag.endswith("rootfile") and elem.attrib.get("full-path"):
                    opf_path = elem.attrib["full-path"]
                    break
        doc_paths: list[str] = []
        if opf_path and opf_path in names:
            opf_dir = str(Path(opf_path).parent).replace("\\", "/")
            if opf_dir == ".":
                opf_dir = ""
            root = ET.fromstring(zf.read(opf_path))
            manifest: dict[str, str] = {}
            for elem in root.iter():
                if elem.tag.endswith("item") and elem.attrib.get("id") and elem.attrib.get("href"):
                    manifest[elem.attrib["id"]] = unquote(elem.attrib["href"])
            for elem in root.iter():
                if elem.tag.endswith("itemref") and elem.attrib.get("idref"):
                    href = manifest.get(elem.attrib["idref"], "")
                    if href:
                        full = f"{opf_dir}/{href}".lstrip("/") if opf_dir else href
                        if full in names:
                            doc_paths.append(full)
        if not doc_paths:
            doc_paths = sorted(n for n in names if n.lower().endswith((".xhtml", ".html", ".htm")))

        for idx, dp in enumerate(doc_paths, 1):
            try:
                raw_html = zf.read(dp).decode("utf-8", errors="replace")
            except Exception:
                continue
            parser = _HtmlTextExtractor()
            parser.feed(raw_html)
            text = html.unescape("".join(parser.parts))
            text = re.sub(r"\n{2,}", "\n", text).strip()
            if len(text) < 20:
                continue
            title = parser.heading or f"第{len(chapters) + 1}章"
            chapters.append((title, text))
    return chapters


def _extract_pdf_chapters(fp: Path) -> list[tuple[str, str]]:
    """使用 pypdf 提取文字版 PDF 文本，按约 4000 字合并为一章。"""
    try:
        from pypdf import PdfReader  # type: ignore[import-untyped]
    except ImportError as exc:
        raise RuntimeError("容器未安装 pypdf，无法解析 PDF") from exc

    reader = PdfReader(str(fp))
    buf: list[str] = []
    buf_len = 0
    chapters: list[tuple[str, str]] = []
    start_pg = 1
    for pg_idx, page in enumerate(reader.pages, 1):
        try:
            txt = (page.extract_text() or "").strip()
        except Exception:
            txt = ""
        if not txt:
            continue
        if buf_len + len(txt) > 4500 and buf:
            chapters.append((f"第{start_pg}-{pg_idx - 1}页", "\n".join(buf)))
            buf = [txt]
            buf_len = len(txt)
            start_pg = pg_idx
        else:
            buf.append(txt)
            buf_len += len(txt)
    if buf:
        chapters.append((f"第{start_pg}-{len(reader.pages)}页", "\n".join(buf)))
    if not chapters:
        raise RuntimeError("未从 PDF 提取到文字内容（可能是纯扫描图片版 PDF）")
    return chapters


def extract_chapters(fp: Path) -> list[tuple[str, str]]:
    ext = fp.suffix.lower()
    if ext in (".txt", ".md"):
        return _extract_txt_chapters(fp)
    if ext == ".epub":
        return _extract_epub_chapters(fp)
    if ext == ".pdf":
        return _extract_pdf_chapters(fp)
    raise ValueError(f"不支持的电子书格式: {ext}")


def _fmt_rate(rate_pct: int) -> str:
    r = max(-40, min(60, int(rate_pct or 0)))
    return f"+{r}%" if r >= 0 else f"{r}%"


def _synth_edge_tts_to_mp3(text: str, dest_mp3: Path, voice: str, rate_pct: int) -> None:
    import edge_tts  # type: ignore[import-untyped]

    gs = load_global_settings(include_secrets=True)
    proxy_url = str(gs.get("proxy_url") or "").strip() or None
    rate_str = _fmt_rate(rate_pct)

    async def _run() -> None:
        comm = edge_tts.Communicate(text, voice=voice, rate=rate_str, proxy=proxy_url)
        await comm.save(str(dest_mp3))

    asyncio.run(_run())


def _synth_remote_openai_to_mp3(text: str, dest_mp3: Path, node: dict[str, Any], voice: str, rate_pct: int) -> None:
    speech_url = _normalize_speech_url(node["url"])
    speed = round(max(0.5, min(2.0, 1.0 + int(rate_pct or 0) / 100.0)), 2)
    payload: dict[str, Any] = {
        "model": node.get("model") or "tts-1",
        "input": text,
        "voice": voice or node.get("voice") or "alloy",
        "response_format": "mp3",
        "speed": speed,
    }
    headers = {"Content-Type": "application/json"}
    if node.get("api_key"):
        headers["Authorization"] = f"Bearer {node['api_key']}"
    with httpx.Client(timeout=180.0, trust_env=False) as cli:
        r = cli.post(speech_url, json=payload, headers=headers)
        if r.status_code >= 400:
            raise RuntimeError(f"远程节点返回 HTTP {r.status_code}: {r.text[:160]}")
        dest_mp3.write_bytes(r.content)


def _transcode_audio(src: Path, dest: Path, audio_format: str, bitrate: str) -> None:
    fmt = "mp3" if audio_format == "mp3" else "m4a"
    br = bitrate if bitrate in ALLOWED_BITRATES else "96k"
    codec = "libmp3lame" if fmt == "mp3" else "aac"
    muxer = "mp3" if fmt == "mp3" else "ipod"
    tmp = dest.with_name(f"{dest.stem}.tmp.{fmt}")
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-vn", "-c:a", codec, "-b:a", br, "-f", muxer, str(tmp)]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800)
    if proc.returncode != 0 or not tmp.exists():
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg 转码失败: {(proc.stderr or '')[-200:]}")
    tmp.replace(dest)


_PREVIEW_CACHE_LOCK = threading.Lock()
_PREVIEW_CACHE: dict[str, bytes] = {}


def synth_preview_mp3(voice: str, rate_pct: int = 0, node_id: str = "nas_edge") -> bytes:
    """合成一段简短的音色试听音频（带内存缓存，重复切换秒播）。"""
    v = (voice or "zh-CN-XiaoxiaoNeural").strip()
    r = max(-40, min(60, int(rate_pct or 0)))
    nid = (node_id or "nas_edge").strip()
    cache_key = f"{nid}|{v}|{r}"
    with _PREVIEW_CACHE_LOCK:
        hit = _PREVIEW_CACHE.get(cache_key)
        if hit:
            return hit

    is_en = v.lower().startswith("en-")
    sample = "Hello, this is a preview of the selected voice for your audiobook." if is_en else "你好，这是当前音色的有声书试听效果。"

    cfg = load_tts_config()
    remote_node = None
    if nid != "nas_edge":
        remote_node = next((n for n in cfg["nodes"] if n["id"] == nid), None)

    with tempfile.TemporaryDirectory(prefix="md_tts_prev_") as td:
        out_mp3 = Path(td) / "preview.mp3"
        used_remote = False
        if remote_node is not None:
            try:
                _synth_remote_openai_to_mp3(sample, out_mp3, remote_node, v, r)
                used_remote = True
            except Exception:
                if not cfg.get("fallback_to_edge", True):
                    raise
        if not used_remote:
            _synth_edge_tts_to_mp3(sample, out_mp3, v, r)
        data = out_mp3.read_bytes()

    with _PREVIEW_CACHE_LOCK:
        if len(_PREVIEW_CACHE) >= 60:
            _PREVIEW_CACHE.pop(next(iter(_PREVIEW_CACHE)))
        _PREVIEW_CACHE[cache_key] = data
    return data


def run_file_to_audiobook(
    task: dict[str, Any],
    *,
    is_aborted: Callable[[], bool],
    on_progress: Callable[[float, str], None],
    log_fn: Callable[[str, str], None],
    wait_hook: Callable[[Callable[[], bool]], None] | None = None,
) -> tuple[bool, str]:
    """执行单个本地文件或文件夹（多章节合为同一本）转有声书任务。"""
    src_path = resolve_safe_source_path(str(task.get("source_path") or ""), allow_dir=True)
    out_root = Path(str(task.get("output_dir") or ""))
    book_name = sanitize_name(str(task.get("book_name") or (src_path.name if src_path.is_dir() else src_path.stem)), max_len=65, fallback="有声书")
    audio_format = "mp3" if task.get("audio_format") == "mp3" else "m4a"
    bitrate = str(task.get("bitrate") or "96k")
    if bitrate not in ALLOWED_BITRATES:
        bitrate = "96k"
    book_dir = out_root / book_name
    book_dir.mkdir(parents=True, exist_ok=True)

    # 场景 A0：文件夹模式（多章节 TXT/MD/EPUB/PDF 合为同一本有声书，或音视频按自然序批量转码）
    if src_path.is_dir():
        children = sorted((p for p in src_path.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS), key=lambda x: _natural_sort_key(x.name))
        if not children:
            return False, "该文件夹内未找到支持的文本或音视频文件"
        text_files = [p for p in children if p.suffix.lower() in TEXT_EXTS]
        if not text_files:
            # 纯音视频文件夹：按自然序逐个转码归入同一专辑目录
            media_files = [p for p in children if p.suffix.lower() in MEDIA_EXTS]
            done_m = 0
            for idx, mf in enumerate(media_files, 1):
                if is_aborted():
                    return False, f"已中止（已完成 {done_m} 个）"
                dest = book_dir / f"{idx:03d}_{sanitize_name(mf.stem, max_len=50, fallback=f'track{idx}')}.{audio_format}"
                if dest.exists() and dest.stat().st_size > 1024:
                    continue
                on_progress(round(idx / len(media_files) * 100.0, 1), f"转码 [{idx}/{len(media_files)}] {mf.name}")
                _transcode_audio(mf, dest, audio_format, bitrate)
                done_m += 1
            return True, f"完成（文件夹转码 {done_m} 个，音质 {bitrate}）"
        chapters: list[tuple[str, str]] = []
        for tf in text_files:
            if tf.suffix.lower() in (".txt", ".md"):
                body = _read_text_auto(tf).strip()
                if len(body) >= 5:
                    chapters.append((tf.stem, body))
            else:
                chapters.extend(extract_chapters(tf))
    else:
        ext = src_path.suffix.lower()
        # 场景 A：本地音视频直接走 ffmpeg 转码
        if ext in MEDIA_EXTS:
            dest = book_dir / f"{book_name}.{audio_format}"
            on_progress(15.0, f"ffmpeg 转码 ({bitrate}) 中...")
            log_fn("INFO", f"音视频转有声书: {src_path.name} -> {dest.name} ({bitrate})")
            _transcode_audio(src_path, dest, audio_format, bitrate)
            sz_mb = dest.stat().st_size / (1024 * 1024)
            return True, f"已完成（{dest.name}，{sz_mb:.1f} MB，{bitrate}）"
        # 场景 B：电子书 / 文本 TTS 合成
        chapters = extract_chapters(src_path)

    # 场景 B：电子书 / 文本 TTS 合成
    if not chapters:
        return False, "未提取到有效文本内容"
    raw_lim = int(task.get("limit") if task.get("limit") is not None else 30)
    targets = chapters if raw_lim <= 0 else chapters[:min(raw_lim, 5000)]
    voice = str(task.get("voice") or "zh-CN-XiaoxiaoNeural")
    rate_pct = int(task.get("rate") or 0)
    node_id = str(task.get("node_id") or "nas_edge")

    cfg = load_tts_config()
    remote_node = None
    if node_id != "nas_edge":
        remote_node = next((n for n in cfg["nodes"] if n["id"] == node_id), None)
        if remote_node is not None:
            ok, msg = probe_tts_node(remote_node["url"])
            if not ok:
                if cfg.get("fallback_to_edge", True):
                    log_fn("WARN", f"远程节点「{remote_node['name']}」离线 ({msg})，已自动回退 NAS edge-tts")
                    remote_node = None
                else:
                    return False, f"远程节点「{remote_node['name']}」不可用: {msg}"
        elif not cfg.get("fallback_to_edge", True):
            return False, "指定的远程 TTS 节点不存在"

    done_cnt = 0
    skipped_cnt = 0
    chapter_files: list[Path] = []
    total = len(targets)
    combine_single = bool(task.get("combine_single", False))
    log_fn(
        "INFO",
        f"开始 TTS 合成《{book_name}》（共 {total}/{len(chapters)} 章，音质 {bitrate}，节点: {'NAS edge-tts' if not remote_node else remote_node['name']}{'，合并单文件' if combine_single else ''}）",
    )

    for idx, (ch_title, ch_text) in enumerate(targets, 1):
        if is_aborted():
            return False, f"已中止（已完成 {done_cnt} 章）"
        if wait_hook is not None:
            wait_hook(is_aborted)
            if is_aborted():
                return False, f"已中止（已完成 {done_cnt} 章）"
        safe_ch = sanitize_name(ch_title, max_len=50, fallback=f"第{idx}章")
        dest = book_dir / f"{idx:03d}_{safe_ch}.{audio_format}"
        chapter_files.append(dest)
        if dest.exists() and dest.stat().st_size > 1024:
            skipped_cnt += 1
            on_progress(round(idx / total * 100.0, 1), f"跳过已存在 [{idx}/{total}] {safe_ch}")
            continue

        on_progress(round((idx - 0.8) / total * 100.0, 1), f"合成 [{idx}/{total}] {safe_ch}")
        # 长章节自动分小段合成再拼接，防止单次 TTS 超时
        segs = _split_long_text(ch_text, max_chars=2500)
        with tempfile.TemporaryDirectory(prefix="md_tts_") as td:
            seg_files: list[Path] = []
            for s_i, seg_txt in enumerate(segs, 1):
                if is_aborted():
                    return False, f"已中止（已完成 {done_cnt} 章）"
                mp3_p = Path(td) / f"seg_{s_i:03d}.mp3"
                if remote_node is not None:
                    try:
                        _synth_remote_openai_to_mp3(seg_txt, mp3_p, remote_node, voice, rate_pct)
                    except Exception as exc:
                        if cfg.get("fallback_to_edge", True):
                            log_fn("WARN", f"远程合成异常 ({exc})，本段自动回退 edge-tts")
                            _synth_edge_tts_to_mp3(seg_txt, mp3_p, voice, rate_pct)
                        else:
                            raise
                else:
                    _synth_edge_tts_to_mp3(seg_txt, mp3_p, voice, rate_pct)
                seg_files.append(mp3_p)

            if len(seg_files) == 1:
                _transcode_audio(seg_files[0], dest, audio_format, bitrate)
            else:
                list_file = Path(td) / "concat.txt"
                list_file.write_text("\n".join(f"file '{p.as_posix()}'" for p in seg_files), encoding="utf-8")
                merged_mp3 = Path(td) / "merged.mp3"
                subprocess.run(
                    ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(list_file), "-c", "copy", str(merged_mp3)],
                    check=True,
                    timeout=600,
                )
                _transcode_audio(merged_mp3, dest, audio_format, bitrate)
        done_cnt += 1
        on_progress(round(idx / total * 100.0, 1), f"完成 [{idx}/{total}] {safe_ch}")

    if combine_single and chapter_files:
        valid_files = [p for p in chapter_files if p.exists() and p.stat().st_size > 1024]
        if valid_files:
            max_mb = max(0, int(task.get("max_file_mb") if task.get("max_file_mb") is not None else 200))
            max_bytes = max_mb * 1024 * 1024 if max_mb > 0 else 0

            groups: list[list[Path]] = []
            cur_grp: list[Path] = []
            cur_sz = 0
            for p in valid_files:
                fsz = p.stat().st_size
                if max_bytes > 0 and cur_grp and (cur_sz + fsz) > max_bytes:
                    groups.append(cur_grp)
                    cur_grp = [p]
                    cur_sz = fsz
                else:
                    cur_grp.append(p)
                    cur_sz += fsz
            if cur_grp:
                groups.append(cur_grp)

            muxer = "mp3" if audio_format == "mp3" else "ipod"
            out_names: list[str] = []
            total_out_bytes = 0
            for g_idx, grp in enumerate(groups, 1):
                final_name = f"{book_name}.{audio_format}" if len(groups) == 1 else f"{book_name}_Part{g_idx:02d}.{audio_format}"
                final_file = book_dir / final_name
                if len(grp) == 1:
                    grp[0].replace(final_file)
                else:
                    tmp_final = book_dir / f"{book_name}.merge_{g_idx}.tmp.{audio_format}"
                    with tempfile.TemporaryDirectory(prefix="md_merge_") as mtd:
                        lst = Path(mtd) / "chapters.txt"
                        lst.write_text("\n".join(f"file '{p.as_posix()}'" for p in grp), encoding="utf-8")
                        on_progress(95.0 + g_idx / max(len(groups), 1) * 4.0, f"合并卷 [{g_idx}/{len(groups)}] {final_name}...")
                        proc = subprocess.run(
                            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", "-f", muxer, str(tmp_final)],
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900,
                        )
                        if proc.returncode != 0 or not tmp_final.exists():
                            tmp_final.unlink(missing_ok=True)
                            return False, f"合并第 {g_idx} 卷失败: {(proc.stderr or '')[-180:]}"
                    src_sum = sum(p.stat().st_size for p in grp)
                    if tmp_final.stat().st_size >= int(src_sum * 0.85):
                        tmp_final.replace(final_file)
                        for p in grp:
                            p.unlink(missing_ok=True)
                    else:
                        tmp_final.unlink(missing_ok=True)
                        return False, f"第 {g_idx} 卷合并后体积校验未通过，已保留分章文件"
                out_names.append(final_name)
                total_out_bytes += final_file.stat().st_size

            sz_mb = total_out_bytes / (1024 * 1024)
            lim_txt = f"上限 {max_mb}MB" if max_mb > 0 else "不限体积"
            return True, f"完成并合并为 {len(groups)} 个文件（{len(valid_files)} 章，共 {sz_mb:.2f} MB，{bitrate}，{lim_txt}）"

    return True, f"完成（新合成 {done_cnt} 章，跳过 {skipped_cnt} 章，音质 {bitrate}）"
