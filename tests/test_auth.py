import time
from pathlib import Path

from aura.auth import AuthSession


def test_auth_session_persists_tokens_with_restricted_permissions(tmp_path: Path):
    session = AuthSession(tmp_path)
    session.access_token = "access"
    session.refresh_token = "refresh"
    session.expires_at = time.time() + 600
    session.user = {"id": 2, "username": "kira"}
    session.save()

    loaded = AuthSession(tmp_path)
    assert loaded.access_token == "access"
    assert loaded.refresh_token == "refresh"
    assert loaded.user_id == 2
    assert loaded.current_token() == "access"
    mode = (tmp_path / "auth.json").stat().st_mode & 0o777
    assert mode == 0o600


def test_access_token_expiring_respects_skew_and_agent_token(tmp_path: Path):
    session = AuthSession(tmp_path)
    session.access_token = "access"
    session.expires_at = time.time() + 30
    assert session.access_token_expiring(skew_seconds=60) is True
    session.agent_token = "aura_agt_demo"
    assert session.access_token_expiring(skew_seconds=60) is False
    assert session.current_token() == "aura_agt_demo"
