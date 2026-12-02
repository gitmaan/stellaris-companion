#!/usr/bin/env python3
"""Smoke-test that the bundled Electron HTTP backend can boot."""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _stop_process(proc: subprocess.Popen[str]) -> str:
    if proc.poll() is None:
        if os.name == "nt":
            proc.terminate()
        else:
            proc.send_signal(signal.SIGTERM)
    try:
        output, _ = proc.communicate(timeout=5)
        return output
    except subprocess.TimeoutExpired:
        proc.kill()
        output, _ = proc.communicate(timeout=5)
        return output


def _wait_for_ready_payload(proc: subprocess.Popen[str], *, deadline: float) -> dict[str, object]:
    """Read stdout until STELLARIS_BACKEND_READY is emitted or deadline/exit occurs."""
    lines: list[str] = []
    ready_payload: dict[str, object] | None = None
    if proc.stdout is None:
        raise RuntimeError("Backend process stdout pipe is missing")

    def _read_stdout() -> None:
        nonlocal ready_payload
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            lines.append(raw_line)
            trimmed = raw_line.strip()
            if not trimmed.startswith("STELLARIS_BACKEND_READY "):
                continue
            try:
                parsed = json.loads(trimmed[len("STELLARIS_BACKEND_READY ") :])
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                ready_payload = parsed
                return

    reader = threading.Thread(target=_read_stdout, daemon=True)
    reader.start()

    while time.monotonic() < deadline:
        if ready_payload is not None:
            return ready_payload
        if proc.poll() is not None:
            reader.join(timeout=1.0)
            if ready_payload is not None:
                return ready_payload
            raise RuntimeError(
                f"Electron backend exited early ({proc.returncode}).\n" + "".join(lines[-120:])
            )
        time.sleep(0.05)

    raise TimeoutError("Timed out waiting for STELLARIS_BACKEND_READY.\n" + "".join(lines[-80:]))


def _check_health(port: int, *, token: str, expected_nonce: str, deadline: float) -> None:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/health",
        headers={"Authorization": f"Bearer {token}"},
    )
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"/api/health returned HTTP {resp.status}")
                payload = json.loads(resp.read().decode("utf-8"))
                if payload.get("status") != "ok":
                    raise RuntimeError(f"Unexpected /api/health status: {payload}")
                if payload.get("instance_nonce") != expected_nonce:
                    raise RuntimeError(
                        f"Mismatched instance_nonce: expected {expected_nonce!r}, got {payload.get('instance_nonce')!r}"
                    )
                return
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            last_error = exc
            time.sleep(0.05)

    raise TimeoutError(f"Timed out checking authenticated /api/health: {last_error}")


def smoke_backend_boot(executable: Path, *, timeout: int = 25) -> None:
    if not executable.is_file():
        raise SystemExit(f"Backend executable not found: {executable}")

    port = _free_local_port()
    token = "smoke-test-token"
    instance_nonce = "smoke-nonce-1"
    deadline = time.monotonic() + timeout

    with tempfile.TemporaryDirectory(prefix="stellaris-electron-smoke-") as tmp:
        tmp_path = Path(tmp)
        home_dir = tmp_path / "home"
        home_dir.mkdir()
        save_dir = tmp_path / "saves"
        save_dir.mkdir()
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        env = os.environ.copy()
        env.update(
            {
                "STELLARIS_API_TOKEN": token,
                "STELLARIS_BACKEND_INSTANCE_NONCE": instance_nonce,
                "STELLARIS_DB_PATH": str(tmp_path / "history.db"),
                "STELLARIS_SAVE_DIR": str(save_dir),
                "STELLARIS_LOG_DIR": str(log_dir),
                "HOME": str(home_dir),
                "USERPROFILE": str(home_dir),
            }
        )
        env.pop("GOOGLE_API_KEY", None)
        env.pop("STELLARIS_ADVISOR_API_KEY", None)
        env.pop("STELLARIS_ADVISOR_MODEL", None)
        env.pop("STELLARIS_SAVE_PATH", None)

        proc = subprocess.Popen(
            [str(executable), "--host", "127.0.0.1", "--port", str(port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
        )

        try:
            ready = _wait_for_ready_payload(proc, deadline=deadline)
            if ready.get("port") != port or ready.get("instance_nonce") != instance_nonce:
                raise SystemExit(f"Unexpected ready payload: {ready}")
            _check_health(port, token=token, expected_nonce=instance_nonce, deadline=deadline)
            print(f"Electron backend boot smoke passed on port {port}")
            return
        except Exception as exc:
            output = _stop_process(proc)
            tail = "\n".join(output.splitlines()[-80:])
            raise SystemExit(f"Electron backend boot smoke failed: {exc}\n{tail}") from exc
        finally:
            if proc.poll() is None:
                _stop_process(proc)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path, help="Path to the bundled backend executable.")
    parser.add_argument("--timeout", type=int, default=25, help="Timeout in seconds.")
    args = parser.parse_args()
    smoke_backend_boot(args.executable, timeout=args.timeout)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit(130)
