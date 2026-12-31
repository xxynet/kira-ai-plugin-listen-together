"""KiraAI plugin that joins one Aura Music room and exposes listen-together tools."""

from __future__ import annotations

from html import escape

from core.plugin import BasePlugin, logger, on, register
from core.prompt_manager import Prompt

from .aura.manager import PLUGIN_ID, ListenTogetherManager, json_result


class ListenTogetherPlugin(BasePlugin):
    def __init__(self, ctx, cfg: dict):
        super().__init__(ctx, cfg)
        self.manager: ListenTogetherManager | None = None

    async def initialize(self) -> None:
        # Config reload calls initialize() again; tear down the previous session first.
        await self.terminate()
        data_dir = self.ctx.get_plugin_data_dir()
        if data_dir is None:
            raise RuntimeError("KiraAI did not provide a plugin data directory")
        self.manager = ListenTogetherManager(data_dir, dict(self.plugin_cfg or {}))
        await self.manager.start(announce=self._announce_track)
        logger.info(
            "Listen-together plugin initialized identity=%s room=%s",
            self.manager.identity,
            self.manager.room_id or "(unset)",
        )

    async def terminate(self) -> None:
        if self.manager:
            await self.manager.stop()
            self.manager = None

    def _sid(self, event) -> str:
        return str(getattr(event, "sid", "") or "")

    def _guard(self, event) -> str | None:
        if self.manager is None:
            return json_result(
                {"ok": False, "code": "NOT_READY", "message": "一起听歌插件尚未就绪。"}
            )
        if not self.manager.session_allowed(self._sid(event)):
            return json_result(
                {
                    "ok": False,
                    "code": "SESSION_DENIED",
                    "message": "当前会话不允许使用听歌功能。",
                }
            )
        return None

    async def _announce_track(self, session_id: str, text: str) -> None:
        from core.chat import MessageChain
        from core.chat.message_elements import Text

        await self.ctx.publish_notice(
            session=session_id,
            chain=MessageChain([Text(text)]),
            is_mentioned=True,
        )

    @on.llm_request()
    async def inject_now_playing(self, event, req, tag_set, *args, **kwargs) -> None:
        if self.manager is None:
            return
        if not self.manager.session_allowed(self._sid(event)):
            return
        name = "listen_together_now_playing"
        if any(p.name == name and p.source == PLUGIN_ID for p in req.user_prompt):
            return
        prompt = self.manager.now_playing_prompt()
        if not prompt:
            return
        req.user_prompt.insert(
            0,
            Prompt(
                content=f"<system_reminder>\n{escape(prompt, quote=False)}\n</system_reminder>",
                name=name,
                source=PLUGIN_ID,
                persist=False,
            ),
        )

    @register.tool(
        name="aura_search_song",
        description="Search Netease songs through the configured Aura Music server. Use this before playing a song by name.",
        params={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Song title, artist, or both",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum results, default 5",
                },
            },
            "required": ["query"],
        },
    )
    async def aura_search_song(self, event, *_, query: str, limit: int = 5) -> str:
        denied = self._guard(event)
        if denied:
            return denied
        return json_result(await self.manager.search(query, limit=limit))

    @register.tool(
        name="aura_play_song",
        description="Play a song in the shared Aura Music room. If the song is already queued, jump to it instead of adding a duplicate.",
        params={
            "type": "object",
            "properties": {
                "song_id": {
                    "type": "string",
                    "description": "Netease song id from a previous search",
                },
                "query": {
                    "type": "string",
                    "description": "Search text used when song_id is omitted",
                },
                "index": {
                    "type": "integer",
                    "description": "Zero-based search result to play when using query, default 0",
                },
            },
        },
    )
    async def aura_play_song(
        self,
        event,
        *_,
        song_id: str = "",
        query: str = "",
        index: int = 0,
    ) -> str:
        denied = self._guard(event)
        if denied:
            return denied
        return json_result(
            await self.manager.play_song(song_id=song_id, query=query, index=index)
        )

    @register.tool(
        name="aura_add_to_queue",
        description="Add a song to the Aura Music queue without jumping to it, unless the queue was empty.",
        params={
            "type": "object",
            "properties": {
                "song_id": {
                    "type": "string",
                    "description": "Netease song id from a previous search",
                },
                "query": {
                    "type": "string",
                    "description": "Search text used when song_id is omitted",
                },
                "index": {
                    "type": "integer",
                    "description": "Zero-based search result to add when using query, default 0",
                },
            },
        },
    )
    async def aura_add_to_queue(
        self,
        event,
        *_,
        song_id: str = "",
        query: str = "",
        index: int = 0,
    ) -> str:
        denied = self._guard(event)
        if denied:
            return denied
        return json_result(
            await self.manager.add_to_queue(song_id=song_id, query=query, index=index)
        )

    @register.tool(
        name="aura_playback",
        description="Control playback in the shared Aura Music room: play, pause, next, or previous.",
        params={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "play, pause, next, or previous",
                    "enum": ["play", "pause", "next", "previous"],
                }
            },
            "required": ["action"],
        },
    )
    async def aura_playback(self, event, *_, action: str) -> str:
        denied = self._guard(event)
        if denied:
            return denied
        return json_result(await self.manager.playback(action))

    @register.tool(
        name="aura_seek",
        description="Seek the current Aura Music song to a position in seconds.",
        params={
            "type": "object",
            "properties": {
                "seconds": {
                    "type": "number",
                    "description": "Target position in seconds",
                },
            },
            "required": ["seconds"],
        },
    )
    async def aura_seek(self, event, *_, seconds: float) -> str:
        denied = self._guard(event)
        if denied:
            return denied
        return json_result(await self.manager.seek(seconds))

    @register.tool(
        name="aura_set_play_mode",
        description="Set the Aura Music play mode to loop_all, loop_one, or shuffle.",
        params={
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["loop_all", "loop_one", "shuffle"],
                    "description": "loop_all, loop_one, or shuffle",
                }
            },
            "required": ["mode"],
        },
    )
    async def aura_set_play_mode(self, event, *_, mode: str) -> str:
        denied = self._guard(event)
        if denied:
            return denied
        return json_result(await self.manager.set_play_mode(mode))

    @register.tool(
        name="aura_remove_song",
        description="Remove a song from the Aura Music queue by song id or zero-based queue index.",
        params={
            "type": "object",
            "properties": {
                "song_id": {"type": "string", "description": "Song id to remove"},
                "queue_index": {
                    "type": "integer",
                    "description": "Zero-based queue index to remove",
                },
            },
        },
    )
    async def aura_remove_song(
        self,
        event,
        *_,
        song_id: str = "",
        queue_index: int | None = None,
    ) -> str:
        denied = self._guard(event)
        if denied:
            return denied
        return json_result(
            await self.manager.remove_song(song_id=song_id, queue_index=queue_index)
        )

    @register.tool(
        name="aura_now_playing",
        description="Get the current Aura Music song, playback position, play mode, members, and optionally the queue.",
        params={
            "type": "object",
            "properties": {
                "include_queue": {
                    "type": "boolean",
                    "description": "Whether to include the queue, default false",
                },
            },
        },
    )
    async def aura_now_playing(self, event, *_, include_queue: bool = False) -> str:
        denied = self._guard(event)
        if denied:
            return denied
        return json_result(await self.manager.now_playing(include_queue=include_queue))

    @register.tool(
        name="aura_room",
        description="Check the shared Aura Music room connection, join the configured room, or leave it. All sessions share one room.",
        params={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status", "join", "leave"],
                    "description": "status, join, or leave",
                },
                "room": {
                    "type": "string",
                    "description": "Optional room id used with join",
                },
            },
        },
    )
    async def aura_room(self, event, *_, action: str = "status", room: str = "") -> str:
        denied = self._guard(event)
        if denied:
            return denied
        return json_result(await self.manager.room_action(action, room=room))
