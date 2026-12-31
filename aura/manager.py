"""Global Aura Music room session shared by every KiraAI conversation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

from .auth import AuthError, AuthSession
from .client import RoomClient
from .logutil import logger
from .netease import SearchError, fetch_song, search_songs
from .protocol import PLAY_MODE_FROM_NAME, normalize_server_url, song_for_queue
from .state import (
    find_song_index,
    format_now_playing_prompt,
    permission_allows,
    resolve_role,
    summarize_state,
)

ROOM_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{3,64}$")
PLUGIN_ID = "kira-ai-plugin-listen-together"


def json_result(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


class ListenTogetherManager:
    """Owns login, the single room connection, search cache, and tool actions."""

    def __init__(self, data_dir: Path, cfg: dict[str, Any]) -> None:
        self.data_dir = data_dir
        self.cfg = cfg
        self.auth = AuthSession(data_dir)
        self.http: httpx.AsyncClient | None = None
        self.client: RoomClient | None = None
        self.search_cache: list[dict[str, Any]] = []
        self.last_error = ""
        self.degraded_guest = False
        self._refresh_task: asyncio.Task | None = None
        self._watch_task: asyncio.Task | None = None
        self._announce = None
        self._last_announced_song = ""
        self._last_announce_at = 0.0
        self._stopped = True

    @property
    def server_url(self) -> str:
        return normalize_server_url(str(self.cfg.get("server_url") or ""))

    @property
    def room_id(self) -> str:
        return str(self.cfg.get("room_id") or "").strip()

    @property
    def identity(self) -> str:
        value = str(self.cfg.get("identity") or "account").strip().lower()
        return value if value in {"account", "guest"} else "account"

    @property
    def display_name(self) -> str:
        name = str(self.cfg.get("display_name") or "KiraAI").strip()
        return name[:64] or "KiraAI"

    @property
    def command_timeout(self) -> float:
        try:
            return max(1.0, float(self.cfg.get("command_timeout") or 5))
        except (TypeError, ValueError):
            return 5.0

    def session_allowed(self, sid: str | None) -> bool:
        allowed = self.cfg.get("allowed_sessions") or []
        if not allowed:
            return True
        if not sid:
            return False
        return sid in {str(item) for item in allowed}

    def http_client(self) -> httpx.AsyncClient:
        if self.http is None:
            self.http = httpx.AsyncClient(timeout=15.0, follow_redirects=True)
        return self.http

    def client_id(self) -> str:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        path = self.data_dir / "client_id.txt"
        if path.exists():
            stored = path.read_text(encoding="utf-8").strip()
            if stored:
                return stored
        value = uuid.uuid4().hex
        path.write_text(value, encoding="utf-8")
        return value

    async def start(self, announce=None) -> None:
        await self.stop()
        self._stopped = False
        self._announce = announce
        self.last_error = ""
        self.degraded_guest = False
        if not self.server_url or not self.room_id:
            logger.info(
                "Listen-together plugin is idle until server_url and room_id are set"
            )
            return
        if not ROOM_ID_RE.match(self.room_id):
            self.last_error = "INVALID_ROOM"
            logger.warning("Configured Aura Music room id is invalid")
            return
        if bool(self.cfg.get("auto_connect", True)):
            await self.connect()
        self._refresh_task = asyncio.create_task(
            self._refresh_loop(), name="aura-auth-refresh"
        )
        self._watch_task = asyncio.create_task(
            self._watch_track_changes(), name="aura-track-watch"
        )

    async def stop(self) -> None:
        self._stopped = True
        for task in (self._refresh_task, self._watch_task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._refresh_task = None
        self._watch_task = None
        if self.client:
            await self.client.stop()
            self.client = None
        if self.http is not None:
            await self.http.aclose()
            self.http = None

    async def connect(self) -> dict[str, Any]:
        if not self.server_url or not self.room_id:
            return self._fail(
                "NOT_CONFIGURED", "请先在插件配置中填写 Aura Music 地址和房间号。"
            )
        token = ""
        if self.identity == "account":
            try:
                await self.auth.ensure_account(
                    self.server_url,
                    str(self.cfg.get("username") or "").strip(),
                    str(self.cfg.get("password") or ""),
                    self.http_client(),
                    agent_token=str(self.cfg.get("agent_token") or ""),
                )
                token = self.auth.current_token()
            except AuthError as err:
                self.last_error = err.code
                return self._fail(
                    err.code,
                    "Aura Music 登录失败，请检查插件配置中的账号、密码或 Agent token。",
                )
        if self.client:
            await self.client.stop()
        self.client = RoomClient(
            server_url=self.server_url,
            room_id=self.room_id,
            client_id=self.client_id(),
            display_name=self.display_name,
            command_timeout=self.command_timeout,
        )
        login_name = ""
        if self.auth.user and token:
            login_name = str(self.auth.user.get("username") or "")
        self.client.configure(
            server_url=self.server_url,
            room_id=self.room_id,
            display_name=login_name or self.display_name,
            token=token,
            command_timeout=self.command_timeout,
            login_name=login_name,
            user_id=None if not token else self.auth.user_id,
        )
        await self.client.start()
        ready = await self.client.wait_ready(timeout=8.0)
        if not ready:
            reason = self.client.closed_reason or "NOT_CONNECTED"
            self.last_error = reason
            return self._fail(reason, self._human_reason(reason))
        await self._wait_for_viewers()
        self._refresh_identity_flags()
        payload = self.status_payload(ok=True)
        if self.identity == "account" and self.degraded_guest:
            payload["code"] = "AUTH_DEGRADED"
            payload["message"] = (
                "已连上房间，但当前实际是游客身份。登录可能已失效，或服务端把无效凭据降级成了游客。"
            )
        return payload

    async def _wait_for_viewers(self) -> None:
        if not self.client:
            return
        for _ in range(20):
            if self.client.viewers:
                return
            await asyncio.sleep(0.05)

    async def disconnect(self) -> dict[str, Any]:
        if self.client:
            await self.client.stop()
        return {"ok": True, "connected": False, "room": self.room_id}

    def status_payload(self, ok: bool = True) -> dict[str, Any]:
        client = self.client
        payload = {
            "ok": ok,
            "configured": bool(self.server_url and self.room_id),
            "serverUrl": self.server_url,
            "room": self.room_id,
            "identity": self.identity,
            "connected": bool(client and client.connected),
            "guest": self._effective_guest(),
            "degradedGuest": self.degraded_guest,
            "ackSupported": None if client is None else client.ack_supported,
            "closedReason": None if client is None else (client.closed_reason or None),
            "user": None if self._effective_guest() else (self.auth.user or None),
        }
        if client and client.state:
            payload["nowPlaying"] = summarize_state(
                client.state, viewers=client.viewers
            )
        if self.degraded_guest:
            payload["warning"] = (
                "当前实际以游客身份连接，登录状态已失效或服务端未接受凭据。"
            )
        return payload

    def now_playing_prompt(self) -> str | None:
        client = self.client
        if not client or not client.connected or not client.state:
            return None
        summary = summarize_state(
            client.state,
            viewers=client.viewers,
            include_queue=True,
            queue_limit=5,
        )
        text = format_now_playing_prompt(self.room_id, summary)
        if self.degraded_guest:
            text += " 注意：插件当前实际是游客身份，权限可能比登录账号更少。"
        elif self.identity == "guest":
            text += " 当前以游客身份加入房间。"
        return text

    async def search(self, query: str, limit: int = 5) -> dict[str, Any]:
        try:
            results = await search_songs(
                self.server_url, query, limit=limit, client=self.http_client()
            )
        except SearchError as err:
            message = (
                "没有找到相关歌曲。"
                if err.code == "INVALID_QUERY"
                else "音乐搜索服务暂时不可用。"
            )
            if err.code == "NOT_CONFIGURED":
                message = "请先配置 Aura Music 地址。"
            return self._fail(err.code, message)
        self.search_cache = results
        if not results:
            return {"ok": True, "results": [], "message": "没有找到相关歌曲。"}
        numbered = []
        for index, song in enumerate(results, start=1):
            numbered.append(
                {
                    "index": index,
                    "id": song["id"],
                    "title": song["title"],
                    "artist": song["artist"],
                    "album": song.get("album"),
                    "durationMs": song.get("duration"),
                }
            )
        return {"ok": True, "results": numbered}

    async def play_song(
        self,
        *,
        song_id: str = "",
        query: str = "",
        index: int = 0,
    ) -> dict[str, Any]:
        track = await self._resolve_track(song_id=song_id, query=query, index=index)
        if isinstance(track, dict) and track.get("ok") is False:
            return track
        ready = await self._ensure_connected()
        if ready:
            return ready
        state = self.client.state if self.client else None
        existing = find_song_index(state, str(track["id"]))
        can_control = self._can("control")
        can_edit = self._can("edit")
        if existing >= 0:
            if not can_control:
                return self._fail(
                    "PERMISSION_DENIED",
                    "这首歌已在队列中，但当前没有切歌权限，无法立即播放。",
                )
            result = await self.client.send_command("PLAY_INDEX", {"index": existing})
            return self._command_result(result, action="play_existing")
        if not can_edit:
            return self._fail(
                "PERMISSION_DENIED", "当前没有点歌权限，请让房主开放添加歌曲权限。"
            )
        payload: dict[str, Any] = {
            "songs": [song_for_queue(track)],
            "autoplayIfEmpty": True,
        }
        if can_control:
            payload["playSongId"] = str(track["id"])
        result = await self.client.send_command("ADD_SONGS", payload)
        response = self._command_result(result, action="play")
        if response.get("ok") and not can_control:
            response["message"] = "已加入队列，但当前没有切歌权限，所以没有立即播放。"
        return response

    async def add_to_queue(
        self,
        *,
        song_id: str = "",
        query: str = "",
        index: int = 0,
    ) -> dict[str, Any]:
        track = await self._resolve_track(song_id=song_id, query=query, index=index)
        if isinstance(track, dict) and track.get("ok") is False:
            return track
        ready = await self._ensure_connected()
        if ready:
            return ready
        if find_song_index(self.client.state, str(track["id"])) >= 0:
            return {
                "ok": True,
                "action": "already_queued",
                "message": "这首歌已经在队列中，没有重复添加。",
                "nowPlaying": self._now_playing(),
            }
        if not self._can("edit"):
            return self._fail("PERMISSION_DENIED", "当前没有添加歌曲的权限。")
        result = await self.client.send_command(
            "ADD_SONGS",
            {"songs": [song_for_queue(track)], "autoplayIfEmpty": True},
        )
        return self._command_result(result, action="queue")

    async def playback(self, action: str) -> dict[str, Any]:
        mapping = {
            "play": "PLAY",
            "pause": "PAUSE",
            "next": "NEXT",
            "previous": "PREV",
            "prev": "PREV",
        }
        command = mapping.get(str(action or "").strip().lower())
        if not command:
            return self._fail(
                "INVALID_PAYLOAD", "action 只能是 play、pause、next 或 previous。"
            )
        return await self._control(command, {})

    async def seek(self, seconds: float) -> dict[str, Any]:
        try:
            value = float(seconds)
        except (TypeError, ValueError):
            return self._fail("INVALID_PAYLOAD", "seconds 必须是数字。")
        if value < 0:
            return self._fail("INVALID_PAYLOAD", "seconds 不能小于 0。")
        return await self._control("SEEK", {"time": value})

    async def set_play_mode(self, mode: str) -> dict[str, Any]:
        key = str(mode or "").strip().lower()
        if key not in PLAY_MODE_FROM_NAME:
            return self._fail(
                "INVALID_PAYLOAD", "mode 只能是 loop_all、loop_one 或 shuffle。"
            )
        return await self._control(
            "SET_PLAYMODE", {"playMode": PLAY_MODE_FROM_NAME[key]}
        )

    async def remove_song(
        self, song_id: str = "", queue_index: int | None = None
    ) -> dict[str, Any]:
        if not bool(self.cfg.get("allow_remove", True)):
            return self._fail("DISABLED", "插件配置已关闭删歌功能。")
        ready = await self._ensure_connected()
        if ready:
            return ready
        target = str(song_id or "").strip()
        if not target and queue_index is not None:
            queue = (self.client.state or {}).get("queue") or []
            try:
                idx = int(queue_index)
            except (TypeError, ValueError):
                return self._fail("INVALID_PAYLOAD", "queue_index 必须是整数。")
            if idx < 0 or idx >= len(queue):
                return self._fail("INDEX_OUT_OF_RANGE", "队列索引超出范围。")
            target = str((queue[idx] or {}).get("id") or "")
        elif target:
            found = find_song_index(self.client.state, target)
            if found >= 0:
                target = str(
                    ((self.client.state or {}).get("queue") or [])[found].get("id")
                    or target
                )
        if not target:
            return self._fail("NOT_FOUND", "没有找到要删除的歌曲。")
        if not self._can("edit"):
            return self._fail("PERMISSION_DENIED", "当前没有删除歌曲的权限。")
        result = await self.client.send_command("REMOVE_SONGS", {"ids": [target]})
        return self._command_result(result, action="remove")

    async def now_playing(self, include_queue: bool = False) -> dict[str, Any]:
        ready = await self._ensure_connected()
        if ready:
            # Still return whatever we know if the room disappeared.
            payload = self.status_payload(ok=False)
            payload.update(ready)
            return payload
        summary = summarize_state(
            self.client.state,
            viewers=self.client.viewers,
            include_queue=include_queue,
            queue_limit=20,
        )
        return {
            "ok": True,
            "room": self.room_id,
            "guest": self._effective_guest(),
            **summary,
        }

    async def room_action(self, action: str, room: str = "") -> dict[str, Any]:
        action = str(action or "status").strip().lower()
        if action == "status":
            if (
                self.client
                and not self.client.connected
                and self.cfg.get("auto_connect", True)
            ):
                await self.connect()
            return self.status_payload(ok=True)
        if action == "leave":
            return await self.disconnect()
        if action == "join":
            target = str(room or self.room_id).strip()
            if target and target != self.room_id:
                # All sessions share one global room; joining another id updates it in memory only.
                self.cfg = dict(self.cfg)
                self.cfg["room_id"] = target
            return await self.connect()
        return self._fail("INVALID_PAYLOAD", "action 只能是 status、join 或 leave。")

    async def _control(self, command: str, payload: dict[str, Any]) -> dict[str, Any]:
        ready = await self._ensure_connected()
        if ready:
            return ready
        if not self._can("control"):
            return self._fail(
                "PERMISSION_DENIED", "当前没有播放控制权限，请让房主开放相应权限。"
            )
        result = await self.client.send_command(command, payload)
        return self._command_result(result, action=command.lower())

    async def _ensure_connected(self) -> dict[str, Any] | None:
        if self.client and self.client.connected:
            self._refresh_identity_flags()
            return None
        result = await self.connect()
        if result.get("ok") and self.client and self.client.connected:
            return None
        return (
            result
            if result.get("ok") is False
            else self._fail("NOT_CONNECTED", "暂时无法连接到 Aura Music 房间。")
        )

    async def _resolve_track(
        self, *, song_id: str, query: str, index: int
    ) -> dict[str, Any]:
        song_id = str(song_id or "").strip()
        if song_id:
            for item in self.search_cache:
                if str(item.get("id")) == song_id:
                    return item
            fetched = await fetch_song(
                self.server_url, song_id, client=self.http_client()
            )
            if fetched:
                return fetched
            return {
                "id": song_id,
                "title": song_id,
                "artist": "",
                "album": "",
                "coverUrl": "",
                "isNetease": True,
                "neteaseId": song_id,
            }
        query = str(query or "").strip()
        if not query:
            return self._fail("INVALID_PAYLOAD", "请提供 song_id 或 query。")
        searched = await self.search(query, limit=max(5, int(index) + 1))
        if not searched.get("ok"):
            return searched
        results = searched.get("results") or []
        if not results:
            return self._fail("NOT_FOUND", "没有找到相关歌曲。")
        try:
            pick = int(index or 0)
        except (TypeError, ValueError):
            pick = 0
        if pick < 0 or pick >= len(self.search_cache):
            return self._fail("INDEX_OUT_OF_RANGE", "搜索结果序号超出范围。")
        return self.search_cache[pick]

    def _command_result(self, result: dict[str, Any], *, action: str) -> dict[str, Any]:
        payload = {
            "ok": bool(result.get("ok")),
            "action": action,
            "code": result.get("code"),
            "nowPlaying": self._now_playing(),
            "guest": self._effective_guest(),
        }
        if result.get("ok"):
            payload["message"] = "操作已完成。"
            return payload
        code = str(result.get("code") or "")
        payload["message"] = self._human_reason(code, result.get("message"))
        return payload

    def _now_playing(self) -> dict[str, Any] | None:
        if not self.client or not self.client.state:
            return None
        return summarize_state(self.client.state, viewers=self.client.viewers)

    def _role(self) -> str:
        user_id = None if self._effective_guest() else self.auth.user_id
        state = self.client.state if self.client else None
        return resolve_role(state, user_id, self._effective_guest())

    def _can(self, category: str) -> bool:
        state = self.client.state if self.client else None
        return permission_allows(state, self._role(), category)

    def _effective_guest(self) -> bool:
        if self.identity == "guest":
            return True
        if self.degraded_guest:
            return True
        return bool(
            self.client and self.client.identity_guest and self.identity == "account"
        )

    def _refresh_identity_flags(self) -> None:
        if self.identity != "account" or not self.client:
            self.degraded_guest = False
            return
        self.degraded_guest = bool(self.client.identity_guest)

    async def _refresh_loop(self) -> None:
        while not self._stopped:
            try:
                await asyncio.sleep(30)
                if self.identity != "account" or self.auth.agent_token:
                    continue
                if not self.auth.access_token_expiring(skew_seconds=180):
                    continue
                await self.auth.refresh(self.server_url, self.http_client())
                logger.info("Refreshed Aura Music access token")
                if self.client:
                    await self.connect()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                logger.warning("Aura Music token refresh failed: %s", err)
                # Keep the current socket until it drops. Marking guest here would
                # under-report permissions while the old login is still connected.
                self.last_error = "AUTH_EXPIRED"

    async def _watch_track_changes(self) -> None:
        while not self._stopped:
            try:
                await asyncio.sleep(2)
                if str(self.cfg.get("announce_track_change") or "off") != "notice":
                    continue
                session = str(self.cfg.get("announce_session") or "").strip()
                if (
                    not session
                    or not self._announce
                    or not self.client
                    or not self.client.state
                ):
                    continue
                song_id = str(self.client.state.get("currentSongId") or "")
                if not song_id or song_id == self._last_announced_song:
                    continue
                now = time.time()
                if now - self._last_announce_at < 8:
                    continue
                summary = summarize_state(self.client.state)
                title = summary.get("title") or song_id
                artist = summary.get("artist") or ""
                text = f"Aura Music 房间正在播放《{title}》" + (
                    f" - {artist}" if artist else ""
                )
                await self._announce(session, text)
                self._last_announced_song = song_id
                self._last_announce_at = now
            except asyncio.CancelledError:
                raise
            except Exception as err:
                logger.warning("Track change announce failed: %s", err)

    def _fail(self, code: str, message: str) -> dict[str, Any]:
        return {
            "ok": False,
            "code": code,
            "message": message,
            "guest": self._effective_guest(),
        }

    def _human_reason(self, code: str, fallback: str | None = None) -> str:
        mapping = {
            "PERMISSION_DENIED": "没有权限执行该操作，需要房主开放相应权限。",
            "ROOM_NOT_FOUND": "房间不存在。",
            "ROOM_DELETED": "房间已被删除。",
            "AUTH_EXPIRED": "Aura Music 登录已过期，请重新登录或更换 Agent token。",
            "AUTH_INVALID": "Aura Music 认证失败。",
            "AUTH_REVOKED": "Aura Music Agent token 已被撤销。",
            "INVALID_PAYLOAD": "命令参数无效。",
            "INDEX_OUT_OF_RANGE": "队列索引超出范围。",
            "NOT_CONNECTED": "暂时无法连接到 Aura Music 房间。",
            "RESULT_UNKNOWN": "命令已发送，但服务端没有确认结果。请根据当前播放状态判断是否生效。",
            "SEND_FAILED": "命令发送失败，房间连接可能已经断开。",
            "DISCONNECTED": "房间连接已断开。",
            "LOGIN_FAILED": "Aura Music 登录失败，请检查插件配置。",
        }
        return mapping.get(code, fallback or "操作没有成功。")
