"""JWT 鉴权：登录签发 token，/api/query 通过依赖校验 token。

设计要点（面试可讲）：
1. 密钥只从配置读，绝不硬编码；未配置时启动生成临时密钥并告警，
   保证「不配置也能跑」，同时重启即失效（不会留下长期弱密钥）。
2. 账号密码比对用 hmac.compare_digest 常量时间比较，避免时序侧信道。
3. 鉴权做成 FastAPI 依赖（require_user），而不是在每个接口里写一遍，
   新增受保护接口只要加 Depends(require_user) 即可。
4. token 只放 sub + 过期时间，不放权限等易变信息（避免过期前无法收回）。
"""
import hmac
import secrets
import time
from typing import Optional

import jwt
from fastapi import Header, HTTPException, status

from app.config import settings

ALGORITHM = "HS256"

# 未配置 JWT_SECRET 时的临时密钥：进程内随机，重启失效
_EPHEMERAL_SECRET = secrets.token_urlsafe(48)


def _secret() -> str:
    return settings.jwt_secret or _EPHEMERAL_SECRET


def auth_enabled() -> bool:
    """是否启用鉴权：配置了 AUTH_PASS 才启用，否则本地开发免登录。"""
    return bool(settings.auth_pass)


def verify_credentials(username: str, password: str) -> bool:
    """校验用户名密码。未配置账号时一律拒绝。"""
    if not auth_enabled():
        return False
    ok_user = hmac.compare_digest(username.encode(), settings.auth_user.encode())
    ok_pass = hmac.compare_digest(password.encode(), settings.auth_pass.encode())
    return ok_user and ok_pass


def create_token(user_id: str, expires_in: Optional[int] = None) -> tuple[str, int]:
    """签发 JWT。返回 (token, 过期时间戳)。"""
    now = int(time.time())
    ttl = expires_in if expires_in is not None else settings.jwt_expire_seconds
    payload = {"sub": user_id, "iat": now, "exp": now + ttl}
    token = jwt.encode(payload, _secret(), algorithm=ALGORITHM)
    return token, now + ttl


def verify_token(token: str) -> dict:
    """验签并返回 payload，失败抛 401。"""
    try:
        payload = jwt.decode(token, _secret(), algorithms=[ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="token 已过期，请重新登录",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except jwt.InvalidTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="token 无效",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not payload.get("sub"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="token 缺少身份信息"
        )
    return payload


def require_user(authorization: Optional[str] = Header(default=None)) -> dict:
    """FastAPI 依赖：从 Authorization: Bearer <token> 解析并校验用户。

    未启用鉴权（本地开发未配 AUTH_PASS）时直接放行，返回匿名用户。
    """
    if not auth_enabled():
        return {"sub": "anonymous", "auth_disabled": True}

    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="缺少 Authorization: Bearer <token>",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return verify_token(authorization.split(" ", 1)[1].strip())
