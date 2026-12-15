"""Server-side login sessions. The browser only ever holds an opaque token; the crunch key stays here."""

import secrets
import time
from dataclasses import dataclass


@dataclass
class Session:
    key: str
    user: str
    admin: bool
    expires: float


class SessionStore:
    def __init__(self, ttl_seconds: int) -> None:
        self.ttl = ttl_seconds
        self._sessions: dict[str, Session] = {}

    def create(self, key: str, user: str, admin: bool) -> str:
        self._purge()
        token = secrets.token_urlsafe(32)
        self._sessions[token] = Session(key=key, user=user, admin=admin, expires=time.time() + self.ttl)
        return token

    def get(self, token: str | None) -> Session | None:
        if not token:
            return None
        s = self._sessions.get(token)
        if s is None or s.expires < time.time():
            self._sessions.pop(token, None)
            return None
        return s

    def delete(self, token: str | None) -> None:
        if token:
            self._sessions.pop(token, None)

    def _purge(self) -> None:
        now = time.time()
        for t in [t for t, s in self._sessions.items() if s.expires < now]:
            del self._sessions[t]
