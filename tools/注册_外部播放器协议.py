"""一键注册 Windows 当前用户 potplayer:// 与 vlc:// 外部播放器协议（免管理员权限）。"""
from __future__ import annotations

import shutil
import sys
import winreg
from pathlib import Path

from player_bridge import find_player


def register_scheme(scheme: str, pythonw_exe: str, bridge_py: str) -> None:
    base = rf"Software\Classes\{scheme}"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base) as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, f"URL:{scheme} Protocol")
        winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"{base}\shell\open\command") as k:
        cmd = f'"{pythonw_exe}" "{bridge_py}" "%1"'
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, cmd)


def main() -> None:
    bridge_py = str(Path(__file__).resolve().parent / "player_bridge.py")
    pythonw = shutil.which("pythonw") or str(Path(sys.executable).with_name("pythonw.exe"))
    if not Path(pythonw).exists():
        pythonw = sys.executable

    for scheme in ("potplayer", "vlc"):
        exe = find_player(scheme)
        if not exe:
            print(f"[跳过] 未检测到 {scheme} 安装路径")
            continue
        register_scheme(scheme, pythonw, bridge_py)
        print(f"[已注册] {scheme}:// -> {exe}")

    print("\n注册完成！现在可以直接在浏览器里点 PotPlayer / VLC 唤起播放（无需重启浏览器）。")


if __name__ == "__main__":
    main()
