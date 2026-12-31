"""Aura Music room protocol helpers."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, urlparse, urlunparse

NETEASE_AUDIO_URL = "https://api.qijieya.cn/meting/?type=url&id={song_id}"

CONTROL_COMMANDS = frozenset(
    {
        "PLAY",
        "PAUSE",
        "TOGGLE_PLAY",
        "SEEK",
        "PLAY_INDEX",
        "SET_PLAYMODE",
        "NEXT",
        "PREV",
    }
)
EDIT_COMMANDS = frozenset({"ADD_SONGS", "REMOVE_SONGS"})

PLAY_MODE_TO_NAME = {0: "loop_all", 1: "loop_one", 2: "shuffle"}
PLAY_MODE_FROM_NAME = {
    "loop_all": 0,
    "loop_one": 1,
    "shuffle": 2,
    "0": 0,
    "1": 1,
    "2": 2,
}


def normalize_server_url(raw: str) -> str:
    text = (raw or "").strip().rstrip("/")
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    return text.rstrip("/")


def http_to_ws(server_url: str) -> str:
    parsed = urlparse(normalize_server_url(server_url))
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urlunparse((scheme, parsed.netloc, "", "", "", ""))


def room_ws_url(
    server_url: str,
    room_id: str,
    *,
    display_name: str = "",
    token: str = "",
) -> str:
    base = http_to_ws(server_url)
    query = []
    if display_name:
        query.append("displayName=" + quote(display_name, safe=""))
    if token:
        query.append("token=" + quote(token, safe=""))
    suffix = ("?" + "&".join(query)) if query else ""
    return f"{base}/ws/rooms/{quote(room_id, safe='')}{suffix}"


def netease_audio_url(song_id: str) -> str:
    return NETEASE_AUDIO_URL.format(song_id=song_id)


def build_command(
    client_id: str,
    command: str,
    payload: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "type": "COMMAND",
        "clientId": client_id,
        "command": command,
        "payload": payload or {},
    }
    if request_id:
        message["requestId"] = request_id
    return message


def map_netease_song(song: dict[str, Any]) -> dict[str, Any]:
    song_id = str(song.get("id") or song.get("neteaseId") or "").strip()
    artists = song.get("ar") or song.get("artists") or []
    artist_names = []
    if isinstance(artists, list):
        for item in artists:
            if isinstance(item, dict) and item.get("name"):
                artist_names.append(str(item["name"]))
            elif isinstance(item, str):
                artist_names.append(item)
    album = song.get("al") or song.get("album") or {}
    album_name = ""
    cover = song.get("coverUrl") or ""
    if isinstance(album, dict):
        album_name = str(album.get("name") or "")
        cover = cover or str(album.get("picUrl") or "")
    elif isinstance(album, str):
        album_name = album
    duration_ms = song.get("dt") or song.get("duration") or 0
    try:
        duration_ms = int(duration_ms)
    except (TypeError, ValueError):
        duration_ms = 0
    cover = cover.replace("http://", "https://") if cover else ""
    title = str(song.get("name") or song.get("title") or "").strip()
    artist = str(song.get("artist") or " / ".join(artist_names)).strip()
    return {
        "id": song_id,
        "title": title,
        "artist": artist,
        "album": album_name or str(song.get("album") or ""),
        "coverUrl": cover,
        "duration": duration_ms,
        "isNetease": True,
        "neteaseId": song_id,
        "fileUrl": netease_audio_url(song_id) if song_id else "",
    }


def song_for_queue(track: dict[str, Any]) -> dict[str, Any]:
    song_id = str(track.get("id") or track.get("neteaseId") or "")
    return {
        "id": song_id,
        "title": track.get("title") or "",
        "artist": track.get("artist") or "",
        "album": track.get("album") or "",
        "coverUrl": track.get("coverUrl") or "",
        "fileUrl": track.get("fileUrl") or netease_audio_url(song_id),
        "isNetease": True,
        "neteaseId": str(track.get("neteaseId") or song_id),
    }
