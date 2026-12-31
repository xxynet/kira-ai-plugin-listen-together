from aura.protocol import (
    build_command,
    http_to_ws,
    map_netease_song,
    normalize_server_url,
    room_ws_url,
    song_for_queue,
)


def test_normalize_server_url_adds_scheme_and_strips_slash():
    assert normalize_server_url("music.example.com/") == "http://music.example.com"
    assert (
        normalize_server_url("https://music.example.com/")
        == "https://music.example.com"
    )


def test_http_to_ws_uses_wss_for_https():
    assert http_to_ws("https://music.example.com") == "wss://music.example.com"
    assert http_to_ws("http://127.0.0.1:5237") == "ws://127.0.0.1:5237"


def test_room_ws_url_encodes_guest_name_and_token():
    url = room_ws_url(
        "https://music.example.com",
        "night-room",
        display_name="Kira AI",
        token="aura_agt_abc",
    )
    assert url.startswith("wss://music.example.com/ws/rooms/night-room?")
    assert "displayName=Kira%20AI" in url
    assert "token=aura_agt_abc" in url


def test_build_command_includes_optional_request_id():
    plain = build_command("cid", "PLAY", {})
    assert "requestId" not in plain
    tagged = build_command("cid", "SEEK", {"time": 12}, request_id="req-1")
    assert tagged["requestId"] == "req-1"
    assert tagged["payload"]["time"] == 12


def test_map_netease_song_accepts_official_artist_album_fields():
    mapped = map_netease_song(
        {
            "id": 1,
            "name": "Song",
            "artists": [{"name": "A"}, {"name": "B"}],
            "album": {"name": "LP", "picUrl": "http://example.com/a.jpg"},
            "duration": 1000,
        }
    )
    assert mapped["artist"] == "A / B"
    assert mapped["album"] == "LP"
    assert mapped["coverUrl"].startswith("https://")


def test_map_netease_song_builds_queue_payload():
    mapped = map_netease_song(
        {
            "id": 186016,
            "name": "晴天",
            "ar": [{"name": "周杰伦"}],
            "al": {"name": "叶惠美", "picUrl": "http://example.com/cover.jpg"},
            "dt": 269000,
        }
    )
    assert mapped["id"] == "186016"
    assert mapped["artist"] == "周杰伦"
    assert mapped["coverUrl"].startswith("https://")
    queued = song_for_queue(mapped)
    assert queued["fileUrl"].endswith("id=186016")
    assert queued["isNetease"] is True
