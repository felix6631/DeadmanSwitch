"""운영체제 연동: 중복 실행 방지, Windows 시작 시 자동 실행."""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path

LOCK_PORT = 47231
STARTUP_NAME = "DeadmanSwitch.vbs"


def acquire_single_instance() -> socket.socket | None:
    """이미 실행 중이면 None. 반환된 소켓은 프로세스가 끝날 때까지 쥐고 있어야 한다."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if os.name == "nt":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)  # type: ignore[attr-defined]
    try:
        sock.bind(("127.0.0.1", LOCK_PORT))
        sock.listen(1)
    except OSError:
        sock.close()
        return None
    return sock


def _startup_dir() -> Path | None:
    appdata = os.getenv("APPDATA")
    if os.name != "nt" or not appdata:
        return None
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def autostart_supported() -> bool:
    return _startup_dir() is not None


def autostart_enabled() -> bool:
    d = _startup_dir()
    return bool(d and (d / STARTUP_NAME).exists())


def set_autostart(enabled: bool) -> None:
    d = _startup_dir()
    if d is None:
        raise OSError("자동 실행은 Windows에서만 지원합니다.")
    path = d / STARTUP_NAME
    if not enabled:
        path.unlink(missing_ok=True)
        return
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    if pythonw.exists():
        exe = pythonw  # 콘솔 창 없이 실행
    project_root = Path(__file__).resolve().parent.parent
    data_dir = os.getenv("DMS_DATA_DIR", "")
    env_line = (
        f'sh.Environment("PROCESS")("DMS_DATA_DIR") = "{data_dir}"\n' if data_dir else ""
    )
    script = (
        'Set sh = CreateObject("WScript.Shell")\n'
        f'sh.CurrentDirectory = "{project_root}"\n'
        f"{env_line}"
        f'sh.Run """{exe}"" -m deadman", 0, False\n'
    )
    d.mkdir(parents=True, exist_ok=True)
    path.write_text(script, encoding="utf-16")  # VBScript는 UTF-16 LE(BOM)를 읽는다 (한글 경로 대비)
