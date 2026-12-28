"""PC 端轻量语音合成节点（OpenAI /v1/audio/speech 兼容）。

双击运行即可在局域网提供 TTS 合成服务（默认端口 8880），
内部默认使用 PC 直连 edge-tts（需提前 pip install edge-tts），绕开 NAS 代理。
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST = os.getenv("TTS_HOST", "0.0.0.0")
PORT = int(os.getenv("TTS_PORT", "8880"))
API_KEY = os.getenv("TTS_API_KEY", "").strip()
DEFAULT_VOICE = os.getenv("TTS_DEFAULT_VOICE", "zh-CN-XiaoxiaoNeural")


class SpeechHandler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/health") or self.path == "/":
            self._send_json(200, {"status": "ok", "engine": "pc-edge-tts", "voice": DEFAULT_VOICE})
            return
        if self.path.startswith("/v1/models"):
            self._send_json(200, {"data": [{"id": "tts-1", "object": "model"}]})
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path not in ("/v1/audio/speech", "/audio/speech"):
            self._send_json(404, {"error": "not found"})
            return
        if API_KEY:
            auth = self.headers.get("Authorization", "")
            if auth != f"Bearer {API_KEY}":
                self._send_json(401, {"error": "unauthorized"})
                return
        try:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            text = str(body.get("input") or "").strip()
            voice = str(body.get("voice") or DEFAULT_VOICE).strip() or DEFAULT_VOICE
            speed = float(body.get("speed") or 1.0)
            rate_pct = max(-40, min(60, int(round((speed - 1.0) * 100))))
            rate_str = f"+{rate_pct}%" if rate_pct >= 0 else f"{rate_pct}%"
            if not text:
                self._send_json(400, {"error": "empty input"})
                return

            import edge_tts  # type: ignore[import-untyped]

            with tempfile.TemporaryDirectory(prefix="pc_tts_") as td:
                out_mp3 = Path(td) / "out.mp3"

                async def _go() -> None:
                    await edge_tts.Communicate(text, voice=voice, rate=rate_str).save(str(out_mp3))

                asyncio.run(_go())
                data = out_mp3.read_bytes()

            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})

    def log_message(self, fmt: str, *args) -> None:
        return


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), SpeechHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
