"""Verify Aura Music token refresh, identity retention, and reconnect after restart."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aura.manager import ListenTogetherManager  # noqa: E402


class CheckError(RuntimeError):
    pass


def wait_http(url: str, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    last_error = ""
    while time.time() < deadline:
        try:
            response = httpx.get(url, timeout=2.0)
            if response.status_code < 500:
                return
            last_error = f"HTTP {response.status_code}"
        except httpx.HTTPError as err:
            last_error = str(err)
        time.sleep(0.3)
    raise CheckError(f"Timed out waiting for {url}: {last_error}")


def start_aura(args: argparse.Namespace) -> subprocess.Popen:
    env = os.environ.copy()
    env["AURA_DATA_DIR"] = str(args.data_dir)
    env["AURA_JWT_SECRET"] = args.jwt_secret
    env["AURA_ACCESS_TOKEN_MINUTES"] = str(args.token_minutes)
    Path(args.data_dir).mkdir(parents=True, exist_ok=True)
    log_file = Path(args.server_log).open("w", encoding="utf-8")  # noqa: SIM115
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(args.port),
        ],
        cwd=args.backend_dir,
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    process.log_file = log_file
    wait_http(f"http://127.0.0.1:{args.port}/api/auth/status")
    return process


def stop_process(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.send_signal(signal.SIGTERM)
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
    log_file = getattr(process, "log_file", None)
    if log_file:
        log_file.close()


def bootstrap_aura(base: str, room_id: str, username: str, password: str) -> None:
    status = httpx.get(f"{base}/api/auth/status", timeout=10.0).json()
    with httpx.Client(base_url=base, timeout=15.0) as client:
        if not status.get("initialized"):
            response = client.post(
                "/api/auth/init-admin",
                json={
                    "username": "admin",
                    "email": "admin@example.com",
                    "password": "admin-pass",
                },
            )
            if response.status_code >= 400:
                raise CheckError(
                    f"init-admin failed: {response.status_code} {response.text}"
                )
        login = client.post(
            "/api/auth/login",
            json={"usernameOrEmail": "admin", "password": "admin-pass"},
        )
        if login.status_code >= 400:
            raise CheckError(f"admin login failed: {login.status_code} {login.text}")
        token = login.json().get("accessToken")
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        register = client.post(
            "/api/auth/register",
            json={"username": username, "password": password},
        )
        if register.status_code >= 400 and register.status_code != 400:
            raise CheckError(f"register failed: {register.status_code} {register.text}")
        room = client.get(f"/api/rooms/{room_id}", headers=headers)
        if room.status_code == 404:
            created = client.post(
                "/api/rooms", json={"roomId": room_id}, headers=headers
            )
            if created.status_code >= 400:
                raise CheckError(
                    f"create room failed: {created.status_code} {created.text}"
                )


async def assert_logged_in(
    manager: ListenTogetherManager, label: str
) -> dict[str, Any]:
    status = manager.status_payload()
    if not status.get("connected"):
        raise CheckError(f"{label}: plugin is not connected: {status}")
    if status.get("guest") or status.get("degradedGuest"):
        raise CheckError(f"{label}: plugin dropped to guest: {status}")
    user = status.get("user") or {}
    if str(user.get("username") or "") != str(manager.cfg.get("username") or ""):
        raise CheckError(f"{label}: unexpected user identity: {status}")
    now = await manager.now_playing()
    if not now.get("ok"):
        raise CheckError(f"{label}: now_playing failed: {now}")
    playback = await manager.playback("pause")
    if not playback.get("ok") and playback.get("code") in {
        "NOT_CONNECTED",
        "AUTH_EXPIRED",
        "AUTH_INVALID",
    }:
        raise CheckError(f"{label}: playback failed: {playback}")
    return status


async def run_refresh_checks(args: argparse.Namespace) -> None:
    data_dir = Path(args.plugin_data)
    if data_dir.exists():
        for child in data_dir.iterdir():
            if child.is_file():
                child.unlink()
    data_dir.mkdir(parents=True, exist_ok=True)
    manager = ListenTogetherManager(
        data_dir,
        {
            "server_url": args.aura,
            "room_id": args.room,
            "identity": "account",
            "username": args.username,
            "password": args.password,
            "auto_connect": True,
            "command_timeout": 5,
        },
    )
    await manager.start()
    try:
        first = await assert_logged_in(manager, "initial connect")
        first_token = manager.auth.access_token
        first_expiry = manager.auth.expires_at
        print(
            "connected as",
            (first.get("user") or {}).get("username"),
            "expires_in",
            round(first_expiry - time.time(), 1),
        )
        refreshes = 0
        seen_tokens = {first_token}
        deadline = time.time() + args.hold_seconds
        while time.time() < deadline:
            await asyncio.sleep(args.poll_seconds)
            status = await assert_logged_in(
                manager, f"t+{int(args.hold_seconds - (deadline - time.time()))}s"
            )
            token = manager.auth.access_token
            if token and token not in seen_tokens:
                refreshes += 1
                seen_tokens.add(token)
                print(
                    "refreshed token",
                    refreshes,
                    "guest=",
                    status.get("guest"),
                    "expires_in",
                    round(manager.auth.expires_at - time.time(), 1),
                )
        if refreshes < args.min_refreshes:
            raise CheckError(
                f"Expected at least {args.min_refreshes} refreshes, saw {refreshes}"
            )
        if manager.auth.expires_at <= first_expiry and refreshes == 0:
            raise CheckError("Access token expiry did not move after the hold window")
        print(f"held login across {refreshes} refreshes")
    finally:
        await manager.stop()


async def run_reconnect_check(args: argparse.Namespace, restarter) -> None:
    data_dir = Path(args.plugin_data)
    manager = ListenTogetherManager(
        data_dir,
        {
            "server_url": args.aura,
            "room_id": args.room,
            "identity": "account",
            "username": args.username,
            "password": args.password,
            "auto_connect": True,
            "command_timeout": 5,
        },
    )
    await manager.start()
    try:
        await assert_logged_in(manager, "before restart")
        restarter()
        deadline = time.time() + args.reconnect_seconds
        last_error = "not reconnected"
        while time.time() < deadline:
            await asyncio.sleep(1)
            status = manager.status_payload()
            if status.get("connected") and not status.get("guest"):
                now = await manager.now_playing()
                if now.get("ok"):
                    print(
                        "reconnected after server restart as",
                        (status.get("user") or {}).get("username"),
                    )
                    return
                last_error = json.dumps(now, ensure_ascii=False)
            else:
                last_error = json.dumps(status, ensure_ascii=False)
        raise CheckError(
            f"Plugin did not recover after Aura Music restart: {last_error}"
        )
    finally:
        await manager.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--aura", default="http://127.0.0.1:5239")
    parser.add_argument("--port", type=int, default=5239)
    parser.add_argument("--room", default="ttlroom")
    parser.add_argument("--username", default="kira")
    parser.add_argument("--password", default="kira-pass")
    parser.add_argument("--token-minutes", type=int, default=1)
    parser.add_argument("--hold-seconds", type=float, default=150)
    parser.add_argument("--poll-seconds", type=float, default=15)
    parser.add_argument("--min-refreshes", type=int, default=2)
    parser.add_argument("--reconnect-seconds", type=float, default=40)
    parser.add_argument("--jwt-secret", default="aura-e2e-secret")
    parser.add_argument("--data-dir", default="/tmp/aura-short-ttl")
    parser.add_argument("--plugin-data", default="/tmp/listen-together-refresh-data")
    parser.add_argument("--backend-dir", default="/tmp/upstream/aura-music/backend")
    parser.add_argument("--server-log", default="/tmp/aura-short-ttl.log")
    parser.add_argument(
        "--start-server",
        action="store_true",
        help="Start an Aura Music server with a short access-token lifetime",
    )
    args = parser.parse_args()

    process = None
    try:
        if args.start_server:
            process = start_aura(args)
        wait_http(f"{args.aura}/api/auth/status")
        bootstrap_aura(args.aura, args.room, args.username, args.password)
        asyncio.run(run_refresh_checks(args))

        def restarter() -> None:
            nonlocal process
            if process is None:
                raise CheckError(
                    "Restart check needs --start-server so the script owns the process"
                )
            stop_process(process)
            time.sleep(1)
            process = start_aura(args)

        asyncio.run(run_reconnect_check(args, restarter))
        print("token refresh and restart verification passed")
        return 0
    except CheckError as err:
        print(f"verification failed: {err}", file=sys.stderr)
        return 1
    finally:
        if args.start_server:
            stop_process(process)


if __name__ == "__main__":
    raise SystemExit(main())
