"""Netease search helpers that talk to the Aura Music backend proxy."""

from __future__ import annotations

from typing import Any

import httpx

from .protocol import map_netease_song, normalize_server_url


class SearchError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


async def search_songs(
    server_url: str,
    query: str,
    *,
    limit: int = 5,
    client: httpx.AsyncClient | None = None,
    retries: int = 1,
) -> list[dict[str, Any]]:
    base = normalize_server_url(server_url)
    if not base:
        raise SearchError("NOT_CONFIGURED", "Aura Music server URL is empty")
    keywords = (query or "").strip()
    if not keywords:
        raise SearchError("INVALID_QUERY", "Search query is empty")
    limit = max(1, min(int(limit or 5), 20))
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=15.0)
    try:
        response = await http.get(
            f"{base}/api/netease/search",
            params={"keywords": keywords, "limit": limit, "offset": 0},
        )
        if response.status_code in (502, 504):
            raise SearchError(
                "SEARCH_UNAVAILABLE", "Music search service is unavailable"
            )
        response.raise_for_status()
        data = response.json()
    except SearchError:
        raise
    except httpx.HTTPError as err:
        raise SearchError("SEARCH_UNAVAILABLE", "Music search request failed") from err
    finally:
        if owns_client:
            await http.aclose()

    songs = ((data or {}).get("result") or {}).get("songs") or []
    mapped = [map_netease_song(song) for song in songs if isinstance(song, dict)]
    found = [song for song in mapped if song.get("id")]
    if not found and retries > 0:
        return await search_songs(
            server_url,
            query,
            limit=limit,
            client=client,
            retries=retries - 1,
        )
    return found


async def fetch_song(
    server_url: str,
    song_id: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any] | None:
    base = normalize_server_url(server_url)
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=15.0)
    try:
        response = await http.get(f"{base}/api/netease/song", params={"id": song_id})
        if response.status_code >= 400:
            return None
        data = response.json()
    except httpx.HTTPError:
        return None
    finally:
        if owns_client:
            await http.aclose()
    songs = (data or {}).get("songs") or []
    if not songs or not isinstance(songs[0], dict):
        return None
    mapped = map_netease_song(songs[0])
    return mapped if mapped.get("id") else None
