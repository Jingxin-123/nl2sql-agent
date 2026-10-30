"""JWT 鉴权测试：签发、验签、过期、篡改、缺 token、关闭鉴权时的放行。"""
import time

import jwt
import pytest
from fastapi import HTTPException

from app import auth
from app.config import settings


@pytest.fixture()
def enabled_auth(monkeypatch):
    """启用鉴权并固定账号密码。"""
    monkeypatch.setattr(settings, "auth_user", "admin")
    monkeypatch.setattr(settings, "auth_pass", "test-pass-123")
    monkeypatch.setattr(settings, "jwt_secret", "unit-test-secret-0123456789-abcdefghijklmnop")
    monkeypatch.setattr(settings, "jwt_expire_seconds", 3600)
    yield


@pytest.fixture()
def disabled_auth(monkeypatch):
    """关闭鉴权（AUTH_PASS 为空）。"""
    monkeypatch.setattr(settings, "auth_pass", "")
    yield


# ---------- 账号密码 ----------

def test_verify_credentials_ok(enabled_auth) -> None:
    assert auth.verify_credentials("admin", "test-pass-123") is True


@pytest.mark.parametrize("user,pwd", [("admin", "wrong"), ("root", "test-pass-123"), ("", "")])
def test_verify_credentials_reject(enabled_auth, user, pwd) -> None:
    assert auth.verify_credentials(user, pwd) is False


def test_verify_credentials_reject_when_auth_disabled(disabled_auth) -> None:
    """未配置密码时，任何凭据都不应通过（而不是空密码直接放行）。"""
    assert auth.verify_credentials("admin", "") is False


# ---------- token ----------

def test_create_and_verify_roundtrip(enabled_auth) -> None:
    token, expires_at = auth.create_token("admin")
    assert expires_at > time.time()

    payload = auth.verify_token(token)
    assert payload["sub"] == "admin"


def test_expired_token_rejected(enabled_auth) -> None:
    token, _ = auth.create_token("admin", expires_in=-10)
    with pytest.raises(HTTPException) as exc:
        auth.verify_token(token)
    assert exc.value.status_code == 401
    assert "过期" in exc.value.detail


def test_tampered_token_rejected(enabled_auth) -> None:
    token, _ = auth.create_token("admin")
    with pytest.raises(HTTPException) as exc:
        auth.verify_token(token[:-3] + "abc")
    assert exc.value.status_code == 401


def test_token_signed_by_other_secret_rejected(enabled_auth, monkeypatch) -> None:
    forged = jwt.encode({"sub": "admin", "exp": int(time.time()) + 600},
                        "attacker-secret-0123456789-abcdefghijklmnop", algorithm="HS256")
    with pytest.raises(HTTPException) as exc:
        auth.verify_token(forged)
    assert exc.value.status_code == 401


# ---------- 依赖 ----------

def test_missing_header_returns_401(enabled_auth) -> None:
    with pytest.raises(HTTPException) as exc:
        auth.require_user(authorization=None)
    assert exc.value.status_code == 401


def test_wrong_scheme_returns_401(enabled_auth) -> None:
    with pytest.raises(HTTPException) as exc:
        auth.require_user(authorization="Basic abc123")
    assert exc.value.status_code == 401


def test_valid_bearer_header_passes(enabled_auth) -> None:
    token, _ = auth.create_token("admin")
    payload = auth.require_user(authorization=f"Bearer {token}")
    assert payload["sub"] == "admin"


def test_disabled_auth_allows_anonymous(disabled_auth) -> None:
    payload = auth.require_user(authorization=None)
    assert payload["sub"] == "anonymous"
    assert payload["auth_disabled"] is True
