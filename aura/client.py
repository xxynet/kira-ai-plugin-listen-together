"""Single-room websocket client with reconnect and command acknowledgements."""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
import uuid
from typing import Any

from .logutil import logger
from .protocol import build_command, room_ws_url
from .state import command_matches

AUTH_CLOSE_CODES = {4401}
STOP_CLOSE_CODES = {4404, 4405}


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class RoomClient:
    def __init__(
        self,
        *,
        server_url: str,
        room_id: str,
        client_id: str,
        display_name: str = "KiraAI",
        command_timeout: float = 5.0,
    ) -> None:
        self.server_url = server_url
        self.room_id = room_id
        self.client_id = client_id
        self.display_name = display_name
        self.command_timeout = command_timeout
        self.state: dict[str, Any] | None = None
        self.viewers: dict[str, Any] | None = None
        self.connected = False
        self.closed_reason = ""
        self.last_error = ""
        self.identity_guest = True
        self.login_name = ""
        self.user_id: int | None = None
        self.ack_supported: bool | None = None
        self._token = ""
        self._ws = None
        self._recv_task: asyncio.Task | None = None
        self._runner: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._ready = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future] = {}
        self._state_event = asyncio.Event()

    def configure(
        self,
        *,
        server_url: str,
        room_id: str,
        display_name: str,
        token: str,
        command_timeout: float,
        login_name: str = "",
        user_id: int | None = None,
    ) -> None:
        self.server_url = server_url
        self.room_id = room_id
        self.display_name = display_name
        self.login_name = login_name or display_name
        self.user_id = user_id
        self._token = token
        self.identity_guest = not bool(token)
        self.command_timeout = command_timeout

    async def start(self) -> None:
        self._stop = asyncio.Event()
        if self._runner and not self._runner.done():
            return
        self._runner = asyncio.create_task(self._run_loop(), name="aura-room-client")

    async def stop(self) -> None:
        self._stop.set()
        self._ready.clear()
        await self._close_socket()
        if self._runner:
            self._runner.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._runner
            self._runner = None
        self.connected = False

    async def wait_ready(self, timeout: float = 8.0) -> bool:
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=timeout)
            return self.connected
        except TimeoutError:
            return False

    async def send_command(
        self, command: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        payload = payload or {}
        if not self.connected or self._ws is None:
            ready = await self.wait_ready(timeout=min(4.0, self.command_timeout + 1))
            if not ready or self._ws is None:
                return {
                    "ok": False,
                    "code": self.closed_reason or "NOT_CONNECTED",
                    "message": self._reason_message(),
                }
        async with self._send_lock:
            return await self._send_locked(command, payload)

    async def _send_locked(
        self, command: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        request_id = uuid.uuid4().hex
        before = dict(self.state) if isinstance(self.state, dict) else None
        message = build_command(self.client_id, command, payload, request_id=request_id)
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._pending[request_id] = future
        self._state_event.clear()
        if self._ws is None:
            self._pending.pop(request_id, None)
            return {
                "ok": False,
                "code": "NOT_CONNECTED",
                "message": self._reason_message(),
            }
        try:
            await self._ws.send(json.dumps(message, ensure_ascii=False))
        except Exception as err:
            self._pending.pop(request_id, None)
            self.connected = False
            return {"ok": False, "code": "SEND_FAILED", "message": str(err)}

        timeout = max(1.0, float(self.command_timeout))
        deadline = loop.time() + timeout
        if self.ack_supported is False:
            result = await self._wait_for_state_match(
                command, payload, before, deadline
            )
            self._pending.pop(request_id, None)
            return result

        # Wait briefly for an ACK before checking the room state.
        ack_window = timeout if self.ack_supported is True else min(1.2, timeout)
        ack_result = await self._wait_future(
            future, min(ack_window, max(0.1, deadline - loop.time()))
        )
        if isinstance(ack_result, dict):
            self._pending.pop(request_id, None)
            self.ack_supported = True
            return ack_result

        result = await self._wait_for_state_match(command, payload, before, deadline)
        if not future.done():
            late_ack = await self._wait_future(future, 0.2)
            if isinstance(late_ack, dict):
                self.ack_supported = True
                self._pending.pop(request_id, None)
                return late_ack
        if self.ack_supported is None and result.get("ok"):
            self.ack_supported = False
            logger.info("Aura Music server did not ACK requestId; using state matching")
        self._pending.pop(request_id, None)
        return result

    async def _wait_future(
        self, future: asyncio.Future, timeout: float
    ) -> dict[str, Any] | None:
        try:
            result = await asyncio.wait_for(
                asyncio.shield(future), timeout=max(0.05, timeout)
            )
        except TimeoutError:
            return None
        return result if isinstance(result, dict) else None

    async def _wait_for_state_match(
        self,
        command: str,
        payload: dict[str, Any],
        before: dict[str, Any] | None,
        deadline: float,
    ) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        after = self.state
        while loop.time() < deadline:
            remaining = max(0.05, deadline - loop.time())
            try:
                await asyncio.wait_for(self._state_event.wait(), timeout=remaining)
            except TimeoutError:
                break
            self._state_event.clear()
            after = self.state
            matched = self._fallback_result(command, payload, before, after)
            if matched is not None:
                return matched
        after = self.state
        matched = self._fallback_result(command, payload, before, after)
        if matched is not None:
            return matched
        if not self.connected:
            return {
                "ok": False,
                "code": self.closed_reason or "DISCONNECTED",
                "message": self._reason_message(),
            }
        return {
            "ok": False,
            "code": "RESULT_UNKNOWN",
            "message": "The server did not confirm the command",
            "state": after,
        }

    def _fallback_result(
        self,
        command: str,
        payload: dict[str, Any],
        before: dict[str, Any] | None,
        after: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if command_matches(command, payload, before, after):
            return {
                "ok": True,
                "fallback": True,
                "revision": (after or {}).get("revision"),
            }
        if self.last_error == "PERMISSION_DENIED":
            return {
                "ok": False,
                "code": "PERMISSION_DENIED",
                "message": "Permission denied",
            }
        return None

    async def _run_loop(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            try:
                await self._connect_once()
                attempt = 0
                if self._recv_task:
                    await self._recv_task
            except asyncio.CancelledError:
                raise
            except Exception as err:
                logger.warning("Aura Music websocket error: %s", err)
                self.last_error = str(err)
            self.connected = False
            self._ready.clear()
            if self._stop.is_set() or self.closed_reason in {
                "ROOM_NOT_FOUND",
                "ROOM_DELETED",
                "AUTH_EXPIRED",
                "AUTH_INVALID",
                "AUTH_REVOKED",
            }:
                break
            delay = min(30.0, (1.6**attempt)) + random.random() * 0.3
            attempt += 1
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except TimeoutError:
                continue

    async def _connect_once(self) -> None:
        import websockets

        url = room_ws_url(
            self.server_url,
            self.room_id,
            display_name="" if self._token else self.display_name,
            token=self._token,
        )
        headers = {}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        connect_kwargs: dict[str, Any] = {"ping_interval": 20, "ping_timeout": 20}
        try:
            ws = await websockets.connect(
                url, additional_headers=headers or None, **connect_kwargs
            )
        except TypeError:
            ws = await websockets.connect(
                url, extra_headers=headers or None, **connect_kwargs
            )
        self._ws = ws
        self.closed_reason = ""
        self._recv_task = asyncio.create_task(
            self._recv_loop(ws), name="aura-room-recv"
        )
        # Wait until SNAPSHOT or an auth/room error arrives.
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=8.0)
        except TimeoutError as err:
            await self._close_socket()
            raise RuntimeError("Timed out waiting for Aura Music SNAPSHOT") from err

    async def _recv_loop(self, ws) -> None:
        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                await self._handle_message(msg)
        except Exception as err:
            close_code = getattr(ws, "close_code", None)
            if close_code in STOP_CLOSE_CODES:
                self.closed_reason = (
                    "ROOM_NOT_FOUND" if close_code == 4404 else "ROOM_DELETED"
                )
            elif close_code in AUTH_CLOSE_CODES and not self.closed_reason:
                self.closed_reason = self.closed_reason or "AUTH_INVALID"
            logger.info("Aura Music receive loop ended: %s", err)
        finally:
            self.connected = False
            self._ready.clear()

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        msg_type = msg.get("type")
        if msg_type in ("SNAPSHOT", "STATE"):
            state = msg.get("state")
            if isinstance(state, dict):
                previous = int((self.state or {}).get("revision") or -1)
                self.state = state
                if int(state.get("revision") or 0) != previous:
                    self._state_event.set()
            if msg_type == "SNAPSHOT":
                self.connected = True
                self._ready.set()
            # Progress broadcasts arrive as STATE; they should not complete a
            # command wait unless the revision actually moved.
            return
        if msg_type == "VIEWERS":
            self.viewers = msg
            self._update_guest_flag()
            return
        if msg_type == "ACK":
            request_id = str(msg.get("requestId") or "")
            future = self._pending.get(request_id)
            if future and not future.done():
                future.set_result(
                    {
                        "ok": bool(msg.get("ok", True)),
                        "revision": msg.get("revision"),
                        "requestId": request_id,
                    }
                )
            return
        if msg_type == "ERROR":
            code = str(msg.get("code") or "ERROR")
            self.last_error = code
            request_id = str(msg.get("requestId") or "")
            if code in {
                "ROOM_NOT_FOUND",
                "ROOM_DELETED",
                "AUTH_EXPIRED",
                "AUTH_INVALID",
                "AUTH_REVOKED",
            }:
                self.closed_reason = code
                self._ready.set()
            future = self._pending.get(request_id) if request_id else None
            if future is None and not request_id and len(self._pending) == 1:
                future = next(iter(self._pending.values()))
            if future and not future.done():
                future.set_result(
                    {
                        "ok": False,
                        "code": code,
                        "message": msg.get("message") or code,
                        "requestId": request_id or None,
                    }
                )

    def _viewer_people(self) -> list[dict[str, Any]]:
        viewers = self.viewers or {}
        people: list[dict[str, Any]] = []
        if isinstance(viewers.get("creator"), dict):
            people.append(viewers["creator"])
        people.extend(
            item for item in (viewers.get("viewers") or []) if isinstance(item, dict)
        )
        return people

    def _update_guest_flag(self) -> None:
        people = self._viewer_people()
        if not self._token:
            self.identity_guest = True
            return
        if self.user_id is not None:
            matched = [
                person
                for person in people
                if _as_int(person.get("userId")) == self.user_id
            ]
            if matched:
                self.identity_guest = all(
                    bool(person.get("isGuest")) for person in matched
                )
                return
        names = {name for name in (self.login_name, self.display_name) if name}
        named = [person for person in people if person.get("displayName") in names]
        if named:
            self.identity_guest = all(bool(person.get("isGuest")) for person in named)
            return
        # Check whether the room actually lists the authenticated member.
        if people:
            self.identity_guest = True

    async def _close_socket(self) -> None:
        ws = self._ws
        self._ws = None
        if self._recv_task:
            self._recv_task.cancel()
            try:
                with contextlib.suppress(asyncio.CancelledError):
                    await self._recv_task
            except Exception as err:
                logger.info("Aura Music receive task ended during close: %s", err)
            self._recv_task = None
        if ws is not None:
            try:
                await ws.close()
            except Exception as err:
                logger.info("Aura Music websocket close failed: %s", err)

    def _reason_message(self) -> str:
        mapping = {
            "ROOM_NOT_FOUND": "The Aura Music room does not exist",
            "ROOM_DELETED": "The Aura Music room was deleted",
            "AUTH_EXPIRED": "Aura Music login expired",
            "AUTH_INVALID": "Aura Music authentication failed",
            "AUTH_REVOKED": "Aura Music agent token was revoked",
            "NOT_CONNECTED": "Not connected to the Aura Music room",
        }
        return mapping.get(self.closed_reason, "Not connected to the Aura Music room")
