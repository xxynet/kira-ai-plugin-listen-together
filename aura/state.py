"""Local room state cache, playback estimates, and command result checks."""

from __future__ import annotations

import time
from typing import Any

from .protocol import PLAY_MODE_TO_NAME


def now_ms() -> int:
    return int(time.time() * 1000)


def compute_effective_time(state: dict[str, Any], at_ms: int | None = None) -> float:
    at = at_ms if at_ms is not None else now_ms()
    base = float(state.get("currentTime") or 0.0)
    updated = int(state.get("timeUpdatedAt") or at)
    if not state.get("isPlaying"):
        return max(0.0, base)
    delta = max(0, at - updated) / 1000.0
    return max(0.0, base + delta)


def format_clock(seconds: float) -> str:
    total = max(0, int(seconds))
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def queue_songs(state: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not state:
        return []
    queue = state.get("queue") or []
    return [song for song in queue if isinstance(song, dict)]


def find_song_index(state: dict[str, Any] | None, song_id: str) -> int:
    target = str(song_id or "")
    if not target:
        return -1
    for index, song in enumerate(queue_songs(state)):
        if str(song.get("id") or "") == target:
            return index
        if str(song.get("neteaseId") or "") == target:
            return index
    return -1


def as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def current_song(state: dict[str, Any] | None) -> dict[str, Any] | None:
    if not state:
        return None
    current_id = str(state.get("currentSongId") or "")
    if not current_id:
        return None
    for song in queue_songs(state):
        if (
            str(song.get("id") or "") == current_id
            or str(song.get("neteaseId") or "") == current_id
        ):
            return song
    return None


def resolve_role(
    state: dict[str, Any] | None, user_id: int | None, is_guest: bool
) -> str:
    if is_guest or user_id is None:
        return "guest"
    creator_id = as_int((state or {}).get("creatorUserId"))
    if creator_id is not None and creator_id == user_id:
        return "creator"
    return "member"


def permission_allows(state: dict[str, Any] | None, role: str, category: str) -> bool:
    if role == "creator":
        return True
    perms = (state or {}).get("permissions")
    if not isinstance(perms, dict):
        return True
    section = perms.get(role)
    if not isinstance(section, dict):
        return True
    return bool(section.get(category, True))


def summarize_state(
    state: dict[str, Any] | None,
    *,
    viewers: dict[str, Any] | None = None,
    include_queue: bool = False,
    queue_limit: int = 5,
) -> dict[str, Any]:
    state = state or {}
    song = current_song(state)
    duration = float(state.get("duration") or 0.0)
    position = compute_effective_time(state)
    play_mode = int(state.get("playMode") or 0)
    summary: dict[str, Any] = {
        "playing": bool(state.get("isPlaying")),
        "currentSongId": state.get("currentSongId"),
        "title": (song or {}).get("title"),
        "artist": (song or {}).get("artist"),
        "album": (song or {}).get("album"),
        "position": round(position, 1),
        "positionText": format_clock(position),
        "duration": duration,
        "durationText": format_clock(duration) if duration else None,
        "playMode": PLAY_MODE_TO_NAME.get(play_mode, str(play_mode)),
        "queueLength": len(queue_songs(state)),
        "revision": state.get("revision"),
        "permissions": state.get("permissions"),
    }
    if include_queue:
        summary["queue"] = [
            {
                "index": index,
                "id": item.get("id"),
                "title": item.get("title"),
                "artist": item.get("artist"),
            }
            for index, item in enumerate(queue_songs(state)[: max(0, queue_limit)])
        ]
    if viewers:
        names = []
        creator = viewers.get("creator")
        if isinstance(creator, dict) and creator.get("displayName"):
            names.append(str(creator["displayName"]))
        names.extend(
            str(item["displayName"])
            for item in viewers.get("viewers") or []
            if isinstance(item, dict) and item.get("displayName")
        )
        summary["members"] = names
    return summary


def format_now_playing_prompt(room_id: str, summary: dict[str, Any]) -> str:
    if not summary.get("currentSongId") and not summary.get("title"):
        status = "队列为空，当前没有正在播放的歌曲"
    else:
        title = summary.get("title") or "未知歌曲"
        artist = summary.get("artist") or "未知歌手"
        play = "正在播放" if summary.get("playing") else "已暂停"
        progress = summary.get("positionText") or "0:00"
        duration = summary.get("durationText")
        clock = f"{progress}/{duration}" if duration else progress
        status = (
            f"{play}《{title}》- {artist}，进度 {clock}，模式 {summary.get('playMode')}"
        )
    members = summary.get("members") or []
    member_text = "、".join(members[:8]) if members else "暂无成员信息"
    queue_items = summary.get("queue") or []
    queue_text = ""
    if queue_items:
        parts = [
            f"{item.get('index')}. {item.get('title') or item.get('id')}"
            for item in queue_items
        ]
        queue_text = " 队列：" + "；".join(parts)
    return (
        f"Aura Music 房间 {room_id}：{status}。房间成员：{member_text}。"
        f"{queue_text} 你可以调用 aura_* 工具搜索、点歌或控制播放。"
        "如果权限不足，请如实告诉用户，不要声称操作已经成功。"
    )


def command_matches(
    command: str,
    payload: dict[str, Any],
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> bool:
    """Return True when the observed state matches the command's expected effect."""
    if after is None:
        return False
    before = before or {}
    if command == "PAUSE":
        return after.get("isPlaying") is False
    if command == "PLAY":
        return after.get("isPlaying") is True
    if command == "TOGGLE_PLAY":
        return bool(after.get("isPlaying")) != bool(before.get("isPlaying"))
    if command == "SEEK":
        target = float(payload.get("time") or 0.0)
        return abs(compute_effective_time(after) - target) <= 2.5
    if command == "SET_PLAYMODE":
        return int(after.get("playMode") or 0) == int(payload.get("playMode") or 0)
    if command == "PLAY_INDEX":
        queue = queue_songs(after)
        index = int(payload.get("index") or 0)
        if 0 <= index < len(queue):
            return after.get("currentSongId") == queue[index].get("id")
        return False
    if command == "ADD_SONGS":
        songs = payload.get("songs") or []
        ids = [
            str(song.get("id"))
            for song in songs
            if isinstance(song, dict) and song.get("id")
        ]
        after_ids = {str(song.get("id")) for song in queue_songs(after)}
        before_ids = {str(song.get("id")) for song in queue_songs(before)}
        added = all(song_id in after_ids or song_id in before_ids for song_id in ids)
        play_song_id = payload.get("playSongId")
        if play_song_id:
            return added and str(after.get("currentSongId") or "") == str(play_song_id)
        return added and (len(queue_songs(after)) >= len(queue_songs(before)))
    if command == "REMOVE_SONGS":
        ids = {str(item) for item in (payload.get("ids") or [])}
        remaining = {str(song.get("id")) for song in queue_songs(after)}
        return ids.isdisjoint(remaining)
    if command in ("NEXT", "PREV"):
        if int(after.get("playMode") or 0) == 1:
            return float(after.get("currentTime") or 0.0) <= 1.5
        return after.get("currentSongId") != before.get("currentSongId") or (
            after.get("currentSongId") == before.get("currentSongId")
            and len(queue_songs(after)) <= 1
        )
    return int(after.get("revision") or 0) != int(before.get("revision") or 0)
