import asyncio
from pathlib import Path

from aura.manager import ListenTogetherManager


class DummyClient:
    def __init__(self):
        self.connected = True
        self.state = {
            "revision": 1,
            "queue": [
                {
                    "id": "186016",
                    "title": "晴天",
                    "artist": "周杰伦",
                    "neteaseId": "186016",
                }
            ],
            "currentSongId": "186016",
            "isPlaying": True,
            "currentTime": 3,
            "timeUpdatedAt": 0,
            "playMode": 0,
            "permissions": {
                "guest": {"control": False, "edit": False},
                "member": {"control": True, "edit": True},
            },
        }
        self.viewers = {
            "creator": None,
            "viewers": [{"displayName": "KiraAI", "isGuest": True}],
        }
        self.identity_guest = True
        self.ack_supported = True
        self.closed_reason = ""
        self.commands = []

    async def send_command(self, command, payload=None):
        self.commands.append((command, payload or {}))
        return {"ok": True}

    async def stop(self):
        self.connected = False


def test_session_allowlist(tmp_path: Path):
    manager = ListenTogetherManager(tmp_path, {"allowed_sessions": ["qq:gm:1"]})
    open_manager = ListenTogetherManager(tmp_path, {"allowed_sessions": []})
    assert manager.session_allowed("qq:gm:1") is True
    assert manager.session_allowed("qq:gm:2") is False
    assert open_manager.session_allowed("anything") is True


def test_guest_play_without_control_permission(tmp_path: Path):
    manager = ListenTogetherManager(
        tmp_path,
        {
            "server_url": "http://127.0.0.1:5237",
            "room_id": "room1",
            "identity": "guest",
        },
    )
    manager.client = DummyClient()
    manager.search_cache = [
        {
            "id": "99",
            "title": "New",
            "artist": "B",
            "album": "",
            "coverUrl": "",
            "neteaseId": "99",
        }
    ]

    async def run():
        try:
            denied_play = await manager.play_song(song_id="186016")
            denied_add = await manager.add_to_queue(song_id="99")
            return denied_play, denied_add
        finally:
            await manager.stop()

    denied_play, denied_add = asyncio.run(run())
    assert denied_play["ok"] is False
    assert denied_play["code"] == "PERMISSION_DENIED"
    assert denied_add["ok"] is False
    assert "权限" in denied_add["message"]


def test_existing_song_uses_play_index(tmp_path: Path):
    manager = ListenTogetherManager(
        tmp_path,
        {
            "server_url": "http://127.0.0.1:5237",
            "room_id": "room1",
            "identity": "guest",
        },
    )
    client = DummyClient()
    client.state["permissions"]["guest"]["control"] = True
    client.state["permissions"]["guest"]["edit"] = True
    manager.client = client

    async def run():
        try:
            return await manager.play_song(song_id="186016")
        finally:
            await manager.stop()

    result = asyncio.run(run())
    assert result["ok"] is True
    assert client.commands == [("PLAY_INDEX", {"index": 0})]
