"""Login, token refresh, and persisted credentials for Aura Music."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx

from .logutil import logger
from .protocol import normalize_server_url


class AuthError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class AuthSession:
    """Holds account or agent credentials and refreshes short-lived access tokens."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.path = data_dir / "auth.json"
        self.access_token = ""
        self.refresh_token = ""
        self.expires_at = 0.0
        self.user: dict[str, Any] | None = None
        self.agent_token = ""
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("Failed to read stored Aura Music credentials")
            return
        if not isinstance(data, dict):
            return
        self.access_token = str(data.get("accessToken") or "")
        self.refresh_token = str(data.get("refreshToken") or "")
        self.expires_at = float(data.get("expiresAt") or 0.0)
        user = data.get("user")
        self.user = user if isinstance(user, dict) else None

    def save(self) -> None:
        payload = {
            "accessToken": self.access_token,
            "refreshToken": self.refresh_token,
            "expiresAt": self.expires_at,
            "user": self.user,
        }
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        try:
            self.path.chmod(0o600)
        except OSError:
            logger.warning(
                "Could not restrict permissions on stored Aura Music credentials"
            )

    def clear(self) -> None:
        self.access_token = ""
        self.refresh_token = ""
        self.expires_at = 0.0
        self.user = None
        if self.path.exists():
            self.path.unlink()

    @property
    def user_id(self) -> int | None:
        if not self.user:
            return None
        try:
            return int(self.user.get("id"))
        except (TypeError, ValueError):
            return None

    def current_token(self) -> str:
        if self.agent_token:
            return self.agent_token
        return self.access_token

    def access_token_expiring(self, skew_seconds: float = 120.0) -> bool:
        if self.agent_token:
            return False
        if not self.access_token:
            return True
        if self.expires_at <= 0:
            return False
        return time.time() >= (self.expires_at - skew_seconds)

    async def login(
        self,
        server_url: str,
        username: str,
        password: str,
        client: httpx.AsyncClient,
    ) -> dict[str, Any]:
        base = normalize_server_url(server_url)
        response = await client.post(
            f"{base}/api/auth/login",
            json={"usernameOrEmail": username, "password": password},
        )
        if response.status_code >= 400:
            raise AuthError("LOGIN_FAILED", "Aura Music login failed")
        body = response.json()
        self._apply_login_body(body, response)
        self.save()
        return self.user or {}

    async def refresh(
        self, server_url: str, client: httpx.AsyncClient
    ) -> dict[str, Any]:
        if not self.refresh_token:
            raise AuthError("AUTH_EXPIRED", "Aura Music refresh token is missing")
        base = normalize_server_url(server_url)
        response = await client.post(
            f"{base}/api/auth/refresh",
            json={"refreshToken": self.refresh_token},
        )
        if response.status_code >= 400:
            # Retry using the refresh cookie.
            response = await client.post(f"{base}/api/auth/refresh")
        if response.status_code >= 400:
            raise AuthError("AUTH_EXPIRED", "Aura Music session expired")
        body = response.json()
        self._apply_login_body(body, response)
        self.save()
        return self.user or {}

    async def ensure_account(
        self,
        server_url: str,
        username: str,
        password: str,
        client: httpx.AsyncClient,
        agent_token: str = "",
    ) -> dict[str, Any]:
        self.agent_token = (agent_token or "").strip()
        if self.agent_token:
            user = await self.fetch_me(server_url, client)
            if not user:
                raise AuthError(
                    "AUTH_INVALID", "Aura Music agent token is invalid or revoked"
                )
            return user
        if self.access_token and not self.access_token_expiring():
            user = await self.fetch_me(server_url, client)
            if user:
                return user
        if self.refresh_token:
            try:
                return await self.refresh(server_url, client)
            except AuthError:
                logger.info("Aura Music refresh failed; logging in again")
        if not username or not password:
            raise AuthError(
                "LOGIN_FAILED", "Aura Music username or password is missing"
            )
        return await self.login(server_url, username, password, client)

    async def fetch_me(
        self, server_url: str, client: httpx.AsyncClient
    ) -> dict[str, Any] | None:
        token = self.current_token()
        if not token:
            return None
        base = normalize_server_url(server_url)
        response = await client.get(
            f"{base}/api/auth/me",
            headers={"Authorization": f"Bearer {token}"},
        )
        if response.status_code >= 400:
            return None
        body = response.json()
        user = body.get("user") if isinstance(body, dict) else None
        if isinstance(user, dict):
            self.user = user
            return user
        return None

    def _apply_login_body(self, body: Any, response: httpx.Response) -> None:
        if not isinstance(body, dict):
            raise AuthError(
                "LOGIN_FAILED", "Aura Music login returned an unexpected body"
            )
        user = body.get("user")
        if isinstance(user, dict):
            self.user = user
        access = str(body.get("accessToken") or "")
        refresh = str(body.get("refreshToken") or "")
        if not access:
            access = response.cookies.get("access_token") or ""
        if not refresh:
            refresh = response.cookies.get("refresh_token") or ""
        if access:
            self.access_token = access
        if refresh:
            self.refresh_token = refresh
        expires_in = body.get("expiresIn")
        try:
            expires_in = float(expires_in)
        except (TypeError, ValueError):
            expires_in = 30 * 60
        self.expires_at = time.time() + max(60.0, expires_in)
