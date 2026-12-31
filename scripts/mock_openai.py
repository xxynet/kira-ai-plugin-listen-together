"""Local OpenAI-compatible mock that returns scripted Aura Music tool calls."""

from __future__ import annotations

import argparse
import json
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

TOOL_SEQUENCE = (
    ("aura_search_song", {"query": "晴天", "limit": 3}),
    ("aura_play_song", {"query": "晴天", "index": 0}),
    ("aura_now_playing", {"include_queue": True}),
)
FINAL_REPLY = "<msg><text>已经按你的要求处理 Aura Music 房间。</text></msg>"
ASK_REPLY = "<msg><text>我看到房间里正在播放的歌曲了。</text></msg>"


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return "" if content is None else str(content)


def _last_user_text(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages):
        if message.get("role") == "user":
            return _message_text(message.get("content"))
    return ""


def _tool_names_since_last_user(messages: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for message in messages:
        if message.get("role") == "user":
            names = []
            continue
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                if name:
                    names.append(name)
    return names


def choose_response(payload: dict[str, Any]) -> dict[str, Any]:
    messages = [
        item for item in (payload.get("messages") or []) if isinstance(item, dict)
    ]
    user_text = _last_user_text(messages)
    used = _tool_names_since_last_user(messages)
    asking = any(token in user_text for token in ("听什么", "正在播放", "现在在听"))
    if asking and not used:
        return {"content": ASK_REPLY, "tool_calls": None}
    if len(used) < len(TOOL_SEQUENCE) and not asking:
        name, arguments = TOOL_SEQUENCE[len(used)]
        call_id = f"call_{uuid.uuid4().hex[:12]}"
        return {
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(arguments, ensure_ascii=False),
                    },
                }
            ],
        }
    return {"content": FINAL_REPLY, "tool_calls": None}


def _completion_body(model: str, choice: dict[str, Any]) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": choice["content"]}
    finish = "stop"
    if choice["tool_calls"]:
        message["tool_calls"] = choice["tool_calls"]
        finish = "tool_calls"
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish,
            }
        ],
        "usage": {"prompt_tokens": 8, "completion_tokens": 8, "total_tokens": 16},
    }


def _stream_chunks(model: str, choice: dict[str, Any]) -> list[dict[str, Any]]:
    created = int(time.time())
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    if choice["tool_calls"]:
        call = choice["tool_calls"][0]
        delta = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "index": 0,
                    "id": call["id"],
                    "type": "function",
                    "function": call["function"],
                }
            ],
        }
        finish = "tool_calls"
    else:
        delta = {"role": "assistant", "content": choice["content"]}
        finish = "stop"
    first = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
    }
    last = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
        "usage": {"prompt_tokens": 8, "completion_tokens": 8, "total_tokens": 16},
    }
    return [first, last]


def create_app(log_path: Path) -> FastAPI:
    app = FastAPI()
    log_path.parent.mkdir(parents=True, exist_ok=True)

    def record(payload: dict[str, Any]) -> None:
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/models")
    async def models() -> dict[str, Any]:
        return {
            "object": "list",
            "data": [{"id": "listen-together-mock", "object": "model"}],
        }

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        payload = await request.json()
        if not isinstance(payload, dict):
            return JSONResponse({"error": "invalid body"}, status_code=400)
        record(payload)
        model = str(payload.get("model") or "listen-together-mock")
        choice = choose_response(payload)
        if payload.get("stream"):

            async def events():
                for chunk in _stream_chunks(model, choice):
                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(events(), media_type="text/event-stream")
        return _completion_body(model, choice)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument(
        "--log",
        default="/tmp/listen-together-mock-llm.jsonl",
        help="JSONL file that stores every chat completion request",
    )
    args = parser.parse_args()
    import uvicorn

    uvicorn.run(
        create_app(Path(args.log)), host=args.host, port=args.port, log_level="info"
    )


if __name__ == "__main__":
    main()
