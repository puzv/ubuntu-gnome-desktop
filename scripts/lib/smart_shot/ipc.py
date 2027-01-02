"""Secure private Unix-domain socket IPC and ephemeral screenshot handoff.

Enforces:
- $XDG_RUNTIME_DIR/desktopctl-shot/ directory mode 0700 owned by current UID (non-symlink)
- Socket mode 0600 with SO_PEERCRED peer-UID verification
- Strict session ID validation (no arbitrary filesystem paths accepted over IPC)
- O_NOFOLLOW exclusive read + immediate unlink of ephemeral shot-<session>.png
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import re
import socket
import stat
import struct
import time
from pathlib import Path
from typing import Callable

RUNTIME_SUBDIR = "desktopctl-shot"
SOCKET_NAME = "control.sock"
MAX_PAYLOAD_BYTES = 65536
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
STALE_SHOT_MAX_AGE_SEC = 60.0


@dataclasses.dataclass(frozen=True)
class CapturePayload:
    action: str  # "capture" | "cancel"
    session: str = ""
    monitor_index: int = 0
    logical_bounds: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    pixel_size: tuple[int, int] = (0, 0)
    scale: float = 1.0
    windows_topmost_first: tuple[dict, ...] = ()


def get_runtime_dir(base_runtime_dir: Path | None = None) -> Path:
    if base_runtime_dir is not None:
        base = base_runtime_dir
    else:
        xdg = os.environ.get("XDG_RUNTIME_DIR")
        if xdg:
            base = Path(xdg)
        else:
            base = Path(f"/run/user/{os.getuid()}")
    runtime_dir = base / RUNTIME_SUBDIR
    ensure_secure_runtime_dir(runtime_dir)
    return runtime_dir


def ensure_secure_runtime_dir(runtime_dir: Path) -> None:
    if runtime_dir.is_symlink():
        raise PermissionError(f"Refusing symlink runtime directory: {runtime_dir}")
    if not runtime_dir.exists():
        runtime_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    st = os.lstat(runtime_dir)
    if not stat.S_ISDIR(st.st_mode):
        raise PermissionError(f"Runtime path is not a directory: {runtime_dir}")
    if st.st_uid != os.getuid():
        raise PermissionError(f"Runtime dir owned by UID {st.st_uid}, expected {os.getuid()}")
    if stat.S_IMODE(st.st_mode) & 0o077:
        os.chmod(runtime_dir, 0o700)


def cleanup_stale_captures(runtime_dir: Path, max_age_sec: float = 0.0) -> int:
    """Remove leftover shot-*.png files inside runtime_dir."""
    removed = 0
    if not runtime_dir.is_dir() or runtime_dir.is_symlink():
        return 0
    now = time.time()
    for entry in runtime_dir.iterdir():
        name = entry.name
        if not (name.startswith("shot-") and name.endswith(".png")):
            continue
        try:
            st = os.lstat(entry)
            if max_age_sec > 0.0 and (now - st.st_mtime) < max_age_sec:
                continue
            entry.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def parse_ipc_payload(raw_bytes: bytes) -> CapturePayload:
    if len(raw_bytes) > MAX_PAYLOAD_BYTES:
        raise ValueError("IPC payload exceeds size limit")
    data = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("IPC payload must be a JSON object")
    if data.get("version") != 1:
        raise ValueError(f"Unsupported payload version: {data.get('version')!r}")

    action = data.get("action")
    if action == "cancel":
        return CapturePayload(action="cancel")
    if action != "capture":
        raise ValueError(f"Unsupported action: {action!r}")

    session = data.get("session")
    if not isinstance(session, str) or not SESSION_ID_RE.fullmatch(session):
        raise ValueError(f"Invalid session identifier: {session!r}")

    bounds = data.get("logical_bounds")
    if not isinstance(bounds, list) or len(bounds) != 4:
        raise ValueError("logical_bounds must be a 4-element list")
    lb = (float(bounds[0]), float(bounds[1]), float(bounds[2]), float(bounds[3]))
    if not all(math.isfinite(v) for v in lb) or lb[2] <= 0 or lb[3] <= 0:
        raise ValueError("logical_bounds must be finite with positive width/height")

    psize = data.get("pixel_size")
    if not isinstance(psize, list) or len(psize) != 2:
        raise ValueError("pixel_size must be a 2-element list")
    ps = (int(psize[0]), int(psize[1]))
    if ps[0] <= 0 or ps[1] <= 0:
        raise ValueError("pixel_size must be positive")

    scale = float(data.get("scale", 1.0))
    if not math.isfinite(scale) or scale <= 0:
        raise ValueError("scale must be finite and positive")

    raw_windows = data.get("windows_topmost_first", [])
    if not isinstance(raw_windows, list):
        raise ValueError("windows_topmost_first must be a list")
    valid_windows: list[dict] = []
    for w in raw_windows[:200]:
        if isinstance(w, dict) and isinstance(w.get("rect"), list) and len(w["rect"]) == 4:
            valid_windows.append(w)

    monitor_index = int(data.get("monitor_index", 0))
    return CapturePayload(
        action="capture",
        session=session,
        monitor_index=monitor_index,
        logical_bounds=lb,
        pixel_size=ps,
        scale=scale,
        windows_topmost_first=tuple(valid_windows),
    )


def consume_capture_png(runtime_dir: Path, session: str) -> bytes:
    """Safely read shot-<session>.png using O_NOFOLLOW and immediately unlink it."""
    if not SESSION_ID_RE.fullmatch(session):
        raise ValueError(f"Invalid session identifier: {session!r}")
    ensure_secure_runtime_dir(runtime_dir)
    shot_path = runtime_dir / f"shot-{session}.png"
    # Verify path stays strictly inside runtime_dir
    if shot_path.parent != runtime_dir:
        raise PermissionError("Path escape detected")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(shot_path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError("Capture target is not a regular file")
        if st.st_uid != os.getuid():
            raise PermissionError("Capture file UID mismatch")
        if st.st_size > 64 * 1024 * 1024:
            raise ValueError("Capture file exceeds 64 MiB safety limit")
        with os.fdopen(fd, "rb") as fh:
            fd = -1  # Ownership transferred to fh
            return fh.read()
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            shot_path.unlink()
        except OSError:
            pass


def verify_peer_uid(conn: socket.socket) -> bool:
    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is None:
        return True
    creds = conn.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("iII"))
    _pid, uid, _gid = struct.unpack("iII", creds)
    return uid == os.getuid()


class ControlSocketServer:
    """Non-blocking Unix socket listener designed for GLib.io_add_watch integration."""

    def __init__(
        self,
        runtime_dir: Path,
        on_capture: Callable[[CapturePayload, bytes], None],
        on_cancel: Callable[[], None],
    ) -> None:
        self.runtime_dir = runtime_dir
        self.sock_path = runtime_dir / SOCKET_NAME
        self.on_capture = on_capture
        self.on_cancel = on_cancel
        self._sock: socket.socket | None = None

    def start(self) -> int:
        ensure_secure_runtime_dir(self.runtime_dir)
        cleanup_stale_captures(self.runtime_dir, max_age_sec=0.0)
        if self.sock_path.exists() or self.sock_path.is_symlink():
            self.sock_path.unlink()

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old_umask = os.umask(0o177)
        try:
            sock.bind(str(self.sock_path))
        finally:
            os.umask(old_umask)
        os.chmod(self.sock_path, 0o600)
        sock.listen(8)
        sock.setblocking(False)
        self._sock = sock
        return sock.fileno()

    def handle_incoming(self) -> None:
        if self._sock is None:
            return
        while True:
            try:
                conn, _addr = self._sock.accept()
            except BlockingIOError:
                break
            except OSError:
                break
            self._handle_connection(conn)

    def _handle_connection(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(1.0)
            if not verify_peer_uid(conn):
                return
            chunks: list[bytes] = []
            total = 0
            while total <= MAX_PAYLOAD_BYTES:
                try:
                    chunk = conn.recv(4096)
                except OSError:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if b"\n" in chunk:
                    break
            raw = b"".join(chunks).strip()
            if not raw:
                return
            try:
                payload = parse_ipc_payload(raw)
            except (ValueError, json.JSONDecodeError):
                return

            if payload.action == "cancel":
                self.on_cancel()
            elif payload.action == "capture":
                try:
                    png_bytes = consume_capture_png(self.runtime_dir, payload.session)
                except (OSError, ValueError, PermissionError):
                    return
                self.on_capture(payload, png_bytes)

    def stop(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        try:
            if self.sock_path.exists() or self.sock_path.is_symlink():
                self.sock_path.unlink()
        except OSError:
            pass
        cleanup_stale_captures(self.runtime_dir, max_age_sec=0.0)
