import asyncio
import json
from typing import Any

from websockets.asyncio.server import serve

from aura.client import RoomClient


def _room_state(**overrides: Any) -> dict[str, Any]:
    state = {
        "revision": 1,
        "queue": [{"id": "186016", "title": "晴天", "artist": "周杰伦"}],
        "currentSongId": "186016",
        "isPlaying": True,
        "currentTime": 3,
        "timeUpdatedAt": 0,
        "playMode": 0,
        "permissions": {
            "guest": {"control": True, "edit": True},
            "member": {"control": True, "edit": True},
        },
    }
    state.update(overrides)
    return state


class FakeRoom:
    def __init__(self, *, ack: bool, viewers: dict[str, Any] | None = None) -> None:
        self.ack = ack
        self.state = _room_state()
        self.viewers = viewers or {
            "type": "VIEWERS",
            "creator": None,
            "viewers": [{"userId": None, "displayName": "KiraAI", "isGuest": True}],
        }

    async def handler(self, websocket) -> None:
        await websocket.send(json.dumps({"type": "SNAPSHOT", "state": self.state}))
        await websocket.send(json.dumps(self.viewers))
        async for raw in websocket:
            msg = json.loads(raw)
            if msg.get("command") == "PAUSE":
                self.state = dict(self.state)
                self.state["isPlaying"] = False
                self.state["revision"] = int(self.state["revision"]) + 1
                await websocket.send(json.dumps({"type": "STATE", "state": self.state}))
                if self.ack and msg.get("requestId"):
                    await websocket.send(
                        json.dumps(
                            {
                                "type": "ACK",
                                "requestId": msg["requestId"],
                                "ok": True,
                                "revision": self.state["revision"],
                            }
                        )
                    )
            elif msg.get("command") == "PLAY":
                await websocket.send(
                    json.dumps(
                        {
                            "type": "ERROR",
                            "code": "PERMISSION_DENIED",
                            "requestId": msg.get("requestId"),
                        }
                    )
                )


async def _with_client(room: FakeRoom, **kwargs):
    async with serve(room.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = RoomClient(
            server_url=f"http://127.0.0.1:{port}",
            room_id="room1",
            client_id="client-1",
            command_timeout=2.0,
        )
        client.configure(
            server_url=f"http://127.0.0.1:{port}",
            room_id="room1",
            display_name=kwargs.get("display_name", "KiraAI"),
            token=kwargs.get("token", ""),
            command_timeout=2.0,
            login_name=kwargs.get("login_name", ""),
            user_id=kwargs.get("user_id"),
        )
        await client.start()
        assert await client.wait_ready(timeout=3.0)
        try:
            yield client
        finally:
            await client.stop()


def test_client_uses_ack_when_server_supports_request_id():
    async def run():
        room = FakeRoom(ack=True)
        async for client in _with_client(room):
            result = await client.send_command("PAUSE", {})
            assert result["ok"] is True
            assert client.ack_supported is True
            assert client.state["isPlaying"] is False

    asyncio.run(run())


def test_client_falls_back_to_state_matching_without_ack():
    async def run():
        room = FakeRoom(ack=False)
        async for client in _with_client(room):
            result = await client.send_command("PAUSE", {})
            assert result["ok"] is True
            assert result.get("fallback") is True
            assert client.ack_supported is False

    asyncio.run(run())


def test_client_reports_permission_denied():
    async def run():
        room = FakeRoom(ack=True)
        async for client in _with_client(room):
            result = await client.send_command("PLAY", {})
            assert result["ok"] is False
            assert result["code"] == "PERMISSION_DENIED"

    asyncio.run(run())


def test_client_detects_silent_guest_downgrade():
    async def run():
        room = FakeRoom(
            ack=True,
            viewers={
                "type": "VIEWERS",
                "creator": {
                    "userId": 1,
                    "displayName": "host",
                    "isGuest": False,
                    "isCreator": True,
                },
                "viewers": [
                    {"userId": None, "displayName": "Guest AB12", "isGuest": True}
                ],
            },
        )
        async for client in _with_client(
            room, token="expired-token", login_name="kira", user_id=2
        ):
            for _ in range(20):
                if client.viewers:
                    break
                await asyncio.sleep(0.05)
            assert client.identity_guest is True

    asyncio.run(run())
