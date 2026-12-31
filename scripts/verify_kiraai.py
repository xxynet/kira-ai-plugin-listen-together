"""Load the plugin in a real KiraAI process and walk a WebChat tool-call turn."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

PLUGIN_ID = "kira-ai-plugin-listen-together"
EXPECTED_TOOLS = {
    "aura_search_song",
    "aura_play_song",
    "aura_add_to_queue",
    "aura_playback",
    "aura_seek",
    "aura_set_play_mode",
    "aura_remove_song",
    "aura_now_playing",
    "aura_room",
}


class CheckError(RuntimeError):
    pass


def wait_http(url: str, timeout: float = 60.0) -> None:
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
        time.sleep(0.4)
    raise CheckError(f"Timed out waiting for {url}: {last_error}")


def read_access_token(log_path: Path, webui_json: Path) -> str:
    if webui_json.exists():
        data = json.loads(webui_json.read_text(encoding="utf-8"))
        token = str(data.get("access_token") or "").strip()
        if token and token != "disabled":
            return token
    if log_path.exists():
        match = re.search(
            r"Access Token:\s+(\S+)", log_path.read_text(encoding="utf-8")
        )
        if match:
            return match.group(1)
    raise CheckError("Could not find the KiraAI WebUI access token")


def login(client: httpx.Client, token: str) -> None:
    response = client.post("/api/auth/login", json={"access_token": token})
    if response.status_code >= 400:
        raise CheckError(f"KiraAI login failed: {response.status_code} {response.text}")
    jwt = response.json().get("access_token")
    if not jwt:
        raise CheckError("KiraAI login did not return a session token")
    client.headers["Authorization"] = f"Bearer {jwt}"


def require_ok(response: httpx.Response, label: str) -> Any:
    if response.status_code >= 400:
        raise CheckError(f"{label} failed: {response.status_code} {response.text}")
    if not response.content:
        return None
    try:
        return response.json()
    except json.JSONDecodeError:
        return response.text


def plugin_entry(plugins: list[dict[str, Any]]) -> dict[str, Any]:
    for item in plugins:
        if item.get("id") == PLUGIN_ID:
            return item
    raise CheckError(f"{PLUGIN_ID} was not discovered by KiraAI")


def flatten_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(flatten_text(item) for item in value)
    if isinstance(value, dict):
        return "\n".join(flatten_text(item) for item in value.values())
    return "" if value is None else str(value)


def now_playing_reminder(messages: list[dict[str, Any]]) -> str:
    marker = "你可以调用 aura_* 工具搜索、点歌或控制播放。"
    latest = next((m for m in reversed(messages) if m.get("role") == "user"), None)
    for message in messages:
        if message is not latest and marker in flatten_text(message.get("content")):
            raise CheckError(
                "Now-playing context leaked outside the latest user message"
            )
    if latest is None:
        return ""
    content = flatten_text(latest.get("content"))
    blocks = re.findall(r"<system_reminder>(.*?)</system_reminder>", content, re.S)
    matches = [block for block in blocks if marker in block]
    if content.count(marker) != len(matches) or len(matches) > 1:
        raise CheckError("Expected a single wrapped now-playing reminder")
    return matches[0] if matches else ""


def load_mock_requests(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def wait_for_reply(
    client: httpx.Client, previous_count: int, timeout: float = 60.0
) -> list:
    deadline = time.time() + timeout
    while time.time() < deadline:
        payload = require_ok(
            client.get("/api/webchat/messages"), "list webchat messages"
        )
        messages = payload.get("messages") if isinstance(payload, dict) else payload
        if not isinstance(messages, list):
            messages = payload if isinstance(payload, list) else []
        outgoing = [
            item
            for item in messages
            if isinstance(item, dict) and item.get("direction") == "outgoing"
        ]
        if len(messages) > previous_count and outgoing:
            return messages
        latest = None
        try:
            state = require_ok(client.get("/api/webchat"), "webchat state")
            latest = (state or {}).get("request") if isinstance(state, dict) else None
        except CheckError:
            latest = None
        if isinstance(latest, dict) and latest.get("status") in {"error", "failed"}:
            raise CheckError(f"WebChat request failed: {latest}")
        time.sleep(0.5)
    raise CheckError("Timed out waiting for the KiraAI WebChat reply")


def configure_llm(client: httpx.Client, mock_base_url: str) -> None:
    provider = require_ok(
        client.post(
            "/api/providers",
            json={
                "name": "listen-together-mock",
                "type": "OpenAI",
                "status": "active",
                "config": {
                    "api_key": "sk-listen-together",
                    "base_url": mock_base_url,
                },
            },
        ),
        "create provider",
    )
    provider_id = provider["id"]
    model = require_ok(
        client.post(
            f"/api/providers/{provider_id}/models",
            json={"model_type": "llm", "model_name": "listen-together-mock"},
        ),
        "create model",
    )
    model_id = model["model_id"]
    current = require_ok(client.get("/api/configuration"), "read configuration")
    configuration = (current or {}).get("configuration") or {}
    bot_config = dict(configuration.get("bot_config") or {})
    bot_section = dict(bot_config.get("bot") or {})
    bot_section.update(
        {
            "max_message_interval": 1,
            "min_message_delay": 0,
            "max_message_delay": 0,
        }
    )
    agent_section = dict(bot_config.get("agent") or {})
    agent_section.update({"max_tool_loop": 6, "max_tool_calls_per_turn": 5})
    bot_config["bot"] = bot_section
    bot_config["agent"] = agent_section
    models = dict(configuration.get("models") or {})
    models["default_llm"] = f"{provider_id}:{model_id}"
    require_ok(
        client.post(
            "/api/configuration",
            json={"models": models, "bot_config": bot_config},
        ),
        "set default llm",
    )


def send_webchat(client: httpx.Client, text: str) -> None:
    require_ok(
        client.post(
            "/api/webchat/messages",
            json={"request_id": str(uuid.uuid4()), "text": text},
        ),
        "send webchat message",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kiraai", default="http://127.0.0.1:5267")
    parser.add_argument("--aura", default="http://127.0.0.1:5237")
    parser.add_argument("--room", default="listen1")
    parser.add_argument("--username", default="kira")
    parser.add_argument("--password", default="kira-pass")
    parser.add_argument("--mock-log", default="/tmp/listen-together-mock-llm.jsonl")
    parser.add_argument("--kiraai-log", default="/tmp/kiraai-runtime.log")
    parser.add_argument("--webui-json", default="/tmp/kiraai-runtime/data/webui.json")
    parser.add_argument("--mock-base-url", default="http://127.0.0.1:18080/v1")
    args = parser.parse_args()

    wait_http(f"{args.kiraai}/api/health")
    token = read_access_token(Path(args.kiraai_log), Path(args.webui_json))
    mock_log = Path(args.mock_log)
    if mock_log.exists():
        mock_log.unlink()

    with httpx.Client(base_url=args.kiraai, timeout=30.0) as client:
        login(client, token)
        plugins = require_ok(client.get("/api/plugins"), "list plugins")
        if not isinstance(plugins, list):
            raise CheckError(f"Unexpected plugin list: {plugins}")
        plugin = plugin_entry(plugins)
        if plugin.get("error"):
            raise CheckError(f"Plugin failed to load: {plugin}")
        if plugin.get("enabled") is False:
            require_ok(
                client.post(
                    f"/api/plugins/{PLUGIN_ID}/enabled", json={"enabled": True}
                ),
                "enable plugin",
            )
        print(
            f"discovered plugin status={plugin.get('status')} enabled={plugin.get('enabled')}"
        )

        config_payload = require_ok(
            client.get(f"/api/plugins/{PLUGIN_ID}/config"), "read plugin config"
        )
        schema = (config_payload or {}).get("schema") or {}
        for key in ("server_url", "room_id", "identity", "username", "password"):
            if key not in schema:
                raise CheckError(f"Plugin schema is missing {key}")
        saved = require_ok(
            client.put(
                f"/api/plugins/{PLUGIN_ID}/config",
                json={
                    "config": {
                        "server_url": args.aura,
                        "room_id": args.room,
                        "identity": "account",
                        "username": args.username,
                        "password": args.password,
                        "auto_connect": True,
                        "display_name": "KiraAI",
                    }
                },
            ),
            "save plugin config",
        )
        saved_config = (saved or {}).get("config") or {}
        if (
            saved_config.get("room_id") != args.room
            or saved_config.get("username") != args.username
        ):
            raise CheckError(f"Saved plugin config did not round-trip: {saved_config}")
        reread = require_ok(
            client.get(f"/api/plugins/{PLUGIN_ID}/config"), "reread plugin config"
        )
        if ((reread or {}).get("config") or {}).get("server_url") != args.aura:
            raise CheckError("Plugin config was not persisted")
        print("plugin schema read/save succeeded")
        time.sleep(3)

        components = require_ok(
            client.get(f"/api/plugins/{PLUGIN_ID}/components"), "list plugin components"
        )
        tool_names = {
            item.get("name")
            for item in components
            if isinstance(item, dict) and item.get("type") == "tool"
        }
        missing = EXPECTED_TOOLS - tool_names
        if missing:
            raise CheckError(
                f"Plugin tools were not registered: missing {sorted(missing)}"
            )
        print(f"registered tools: {sorted(tool_names)}")

        configure_llm(client, args.mock_base_url)
        profile = require_ok(client.get("/api/webchat"), "webchat state")
        if not (profile or {}).get("profile"):
            require_ok(
                client.put(
                    "/api/webchat/profile",
                    json={
                        "nickname": "admin",
                        "peer_nickname": "KiraAI",
                        "description": "listen-together verification",
                    },
                ),
                "save webchat profile",
            )

        before = require_ok(
            client.get("/api/webchat/messages"), "list webchat messages"
        )
        before_messages = before.get("messages") if isinstance(before, dict) else before
        previous_count = (
            len(before_messages) if isinstance(before_messages, list) else 0
        )
        send_webchat(client, "请在 Aura Music 房间播放晴天")
        wait_for_reply(client, previous_count)
        print("webchat tool-call turn finished")

    requests = load_mock_requests(mock_log)
    if not requests:
        raise CheckError("Mock LLM did not receive any chat completion requests")
    offered_tools = set()
    called_tools = []
    injected = False
    for payload in requests:
        for tool in payload.get("tools") or []:
            function = (tool or {}).get("function") or {}
            name = function.get("name")
            if name:
                offered_tools.add(name)
        blob = now_playing_reminder(payload.get("messages") or [])
        if "Aura Music 房间" in blob and (
            "正在播放" in blob or "已暂停" in blob or "队列为空" in blob
        ):
            injected = True
        for message in payload.get("messages") or []:
            if message.get("role") == "assistant":
                for call in message.get("tool_calls") or []:
                    name = (call.get("function") or {}).get("name")
                    if name:
                        called_tools.append(name)
    missing_tools = EXPECTED_TOOLS - offered_tools
    if missing_tools:
        raise CheckError(
            f"LLM request did not include plugin tools: {sorted(missing_tools)}"
        )
    for expected in ("aura_search_song", "aura_play_song", "aura_now_playing"):
        if expected not in called_tools:
            raise CheckError(f"Mock LLM never issued {expected}; saw {called_tools}")
    print(f"mock LLM tool calls: {called_tools}")

    room = httpx.get(f"{args.aura}/api/rooms/{args.room}", timeout=10.0)
    if room.status_code >= 400:
        raise CheckError(
            f"Could not read Aura Music room: {room.status_code} {room.text}"
        )
    state = room.json()
    title = ""
    current_id = str(state.get("currentSongId") or "")
    for song in state.get("queue") or []:
        if (
            str(song.get("id") or "") == current_id
            or str(song.get("neteaseId") or "") == current_id
        ):
            title = str(song.get("title") or "")
            break
    if not current_id:
        raise CheckError(
            f"Aura Music room has no current song after the tool calls: {state}"
        )
    print(f"aura room now playing id={current_id} title={title or '?'}")

    with httpx.Client(base_url=args.kiraai, timeout=30.0) as client:
        login(client, token)
        before = require_ok(
            client.get("/api/webchat/messages"), "list webchat messages"
        )
        before_messages = before.get("messages") if isinstance(before, dict) else before
        previous_count = (
            len(before_messages) if isinstance(before_messages, list) else 0
        )
        send_webchat(client, "现在在听什么？")
        wait_for_reply(client, previous_count)

    requests = load_mock_requests(mock_log)
    injected = False
    injected_blob = ""
    for payload in requests:
        blob = now_playing_reminder(payload.get("messages") or [])
        song_mentioned = (not title) or title[:2] in blob or title in blob
        playing_mentioned = (
            "正在播放" in blob
            or "已暂停" in blob
            or current_id in blob
            or (title and title in blob)
        )
        if "Aura Music 房间" in blob and song_mentioned and playing_mentioned:
            injected = True
            injected_blob = blob
            break
    if not injected:
        raise CheckError(
            "llm_request now-playing context was not present in the model request"
        )
    print("now-playing context was injected into the model request")
    if title and title not in injected_blob and current_id not in injected_blob:
        print("warning: injected prompt did not include the exact song title")
    print("KiraAI verification passed")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except CheckError as err:
        print(f"verification failed: {err}", file=sys.stderr)
        raise SystemExit(1) from err
