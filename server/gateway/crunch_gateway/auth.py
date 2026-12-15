import hashlib
import hmac
import re
from dataclasses import dataclass
from pathlib import Path

import yaml
from fastapi import Depends, Header, HTTPException, Request

USER_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


@dataclass
class Viewer:
    user: str
    admin: bool


class KeyStore:
    """Maps API keys to user names. Re-reads the file when it changes, so users can be added live."""

    def __init__(self, path: Path):
        self.path = path
        self._mtime: float | None = None
        self._by_digest: dict[str, str] = {}
        self._admins: set[str] = set()
        self._users: list[str] = []

    def _reload(self) -> None:
        mtime = self.path.stat().st_mtime
        if mtime == self._mtime:
            return
        data = yaml.safe_load(self.path.read_text()) or {}
        by_digest = {}
        for user, key in (data.get("users") or {}).items():
            if not USER_NAME.match(str(user)):
                raise ValueError(f"invalid user name in {self.path}: {user!r}")
            by_digest[_digest(str(key))] = str(user)
        self._by_digest = by_digest
        self._admins = {str(u) for u in (data.get("admins") or [])}
        self._users = sorted(set(by_digest.values()))
        self._mtime = mtime

    def user_for(self, key: str) -> str | None:
        self._reload()
        return self._by_digest.get(_digest(key))

    def is_admin(self, user: str) -> bool:
        """Admins are listed under `admins:` in keys.yaml. They may read (never act on) every user's threads."""
        self._reload()
        return user in self._admins

    def users(self) -> list[str]:
        self._reload()
        return list(self._users)


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


async def current_user(request: Request, authorization: str = Header(default="")) -> str:
    scheme, _, key = authorization.partition(" ")
    if scheme.lower() != "bearer" or not key:
        raise HTTPException(401, "missing bearer key")
    user = request.app.state.keys.user_for(key.strip())
    if user is None:
        raise HTTPException(401, "unknown key")
    return user


async def current_admin(request: Request, user: str = Depends(current_user)) -> str:
    if not request.app.state.keys.is_admin(user):
        raise HTTPException(403, "admin only")
    return user


async def viewer(request: Request, user: str = Depends(current_user)) -> Viewer:
    return Viewer(user=user, admin=request.app.state.keys.is_admin(user))


def cache_salt(secret: str, user: str) -> str:
    """Per-user salt so vLLM never shares prefix-cache entries between users."""
    return hmac.new(secret.encode(), user.encode(), hashlib.sha256).hexdigest()
