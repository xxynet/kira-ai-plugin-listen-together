from aura.state import (
    command_matches,
    compute_effective_time,
    current_song,
    find_song_index,
    format_now_playing_prompt,
    permission_allows,
    resolve_role,
    summarize_state,
)


def _state(**overrides):
    state = {
        "revision": 1,
        "queue": [
            {
                "id": "186016",
                "title": "晴天",
                "artist": "周杰伦",
                "neteaseId": "186016",
            },
            {"id": "2", "title": "Other", "artist": "A", "neteaseId": "2"},
        ],
        "playMode": 0,
        "currentSongId": "186016",
        "isPlaying": True,
        "currentTime": 10.0,
        "timeUpdatedAt": 1_000_000,
        "duration": 269.0,
        "creatorUserId": 7,
        "permissions": {
            "guest": {"control": False, "edit": True},
            "member": {"control": True, "edit": True},
        },
    }
    state.update(overrides)
    return state


def test_compute_effective_time_advances_only_while_playing():
    playing = _state(isPlaying=True, currentTime=10.0, timeUpdatedAt=1_000)
    paused = _state(isPlaying=False, currentTime=10.0, timeUpdatedAt=1_000)
    assert compute_effective_time(playing, at_ms=3_000) == 12.0
    assert compute_effective_time(paused, at_ms=3_000) == 10.0


def test_find_song_index_matches_netease_id():
    assert find_song_index(_state(), "186016") == 0
    assert find_song_index(_state(), "missing") == -1


def test_guest_permissions_follow_room_flags():
    state = _state()
    assert resolve_role(state, None, True) == "guest"
    assert permission_allows(state, "guest", "edit") is True
    assert permission_allows(state, "guest", "control") is False
    assert permission_allows(state, "creator", "control") is True
    assert resolve_role(_state(creatorUserId="7"), 7, False) == "creator"
    assert current_song(_state(currentSongId=186016))["title"] == "晴天"


def test_command_matches_pause_add_and_seek():
    before = _state(isPlaying=True)
    paused = _state(isPlaying=False, revision=2)
    assert command_matches("PAUSE", {}, before, paused) is True
    added = _state(queue=before["queue"] + [{"id": "9", "title": "N"}], revision=3)
    assert command_matches("ADD_SONGS", {"songs": [{"id": "9"}]}, before, added) is True
    seeked = _state(currentTime=42.0, isPlaying=False, timeUpdatedAt=5_000)
    assert command_matches("SEEK", {"time": 42}, before, seeked) is True


def test_now_playing_prompt_mentions_room_and_song():
    summary = summarize_state(_state(), include_queue=True)
    text = format_now_playing_prompt("night-room", summary)
    assert "night-room" in text
    assert "晴天" in text
    assert "周杰伦" in text
