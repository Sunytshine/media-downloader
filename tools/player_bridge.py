"""外部播放器 URL 协议桥接器（剥离 potplayer:// 与 vlc:// 前缀并修正转义后拉起播放器）。"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path

PLAYER_PATHS = {
    "potplayer": [
        r"D:\Program Files\DAUM\PotPlayer\PotPlayerMini64.exe",
        r"C:\Program Files\DAUM\PotPlayer\PotPlayerMini64.exe",
        r"D:\Program Files\DAUM\PotPlayer\PotPlayerMini.exe",
        r"C:\Program Files\DAUM\PotPlayer\PotPlayerMini.exe",
    ],
    "vlc": [
        r"D:\Program Files\VideoLAN\VLC\vlc.exe",
        r"C:\Program Files\VideoLAN\VLC\vlc.exe",
        r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe",
    ],
}


def find_player(kind: str) -> str:
    for p in PLAYER_PATHS.get(kind, []):
        if Path(p).exists():
            return p
    return ""


def normalize_target(raw_uri: str) -> tuple[str, str, int]:
    """返回 (player_kind, clean_target_url_or_path, seek_sec)。"""
    s = (raw_uri or "").strip().strip('"')
    m = re.match(r"^(potplayer|vlc)://(.*)", s, re.IGNORECASE)
    if not m:
        return "", s, 0
    kind = m.group(1).lower()
    rest = m.group(2).strip()

    # 若整个 http URL 被浏览器 urlencode，还原一次
    if re.match(r"^https?%3A", rest, re.IGNORECASE):
        rest = urllib.parse.unquote(rest)

    # 修正 Chrome/Edge 偶尔吃掉冒号的 http// 或 https//
    rest = re.sub(r"^(https?)//", r"\1://", rest, flags=re.IGNORECASE)

    # 提取可选的 #t=秒数 续播标记（不在传给播放器的路径里残留 #t=）
    seek_sec = 0
    mt = re.search(r"#t=(\d+)$", rest)
    if mt:
        seek_sec = max(0, int(mt.group(1)))
        rest = rest[: mt.start()]

    # 还原被转义的 SMB 路径（如 %5C%5C192.168.x.x... 或 //192.168.x.x/...）
    if rest.startswith("%5C%5C") or rest.startswith("%5c%5c"):
        rest = urllib.parse.unquote(rest)
    elif rest.startswith("\\\\"):
        rest = urllib.parse.unquote(rest)
    elif rest.startswith("//") and re.match(r"^//\d+\.\d+\.\d+\.\d+/", rest):
        rest = urllib.parse.unquote(rest).replace("/", "\\")

    return kind, rest, seek_sec


def _fmt_pot_seek(sec: int) -> str:
    h, rem = divmod(max(0, int(sec)), 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def main() -> None:
    if len(sys.argv) < 2:
        return
    raw_uri = sys.argv[1]
    kind, target, seek_sec = normalize_target(raw_uri)
    if not kind or not target:
        return
    exe = find_player(kind)
    if not exe:
        return
    cmd = [exe, target]
    if seek_sec > 2:
        if kind == "potplayer":
            cmd.append(f"/seek={_fmt_pot_seek(seek_sec)}")
        elif kind == "vlc":
            cmd.append(f"--start-time={seek_sec}")
    if os.name == "nt":
        subprocess.Popen(cmd, creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
    else:
        subprocess.Popen(cmd)


if __name__ == "__main__":
    main()
