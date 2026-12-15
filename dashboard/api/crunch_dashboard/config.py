import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    crunch_url: str = field(default_factory=lambda: _env("CRUNCH_URL", "http://localhost:8080").rstrip("/"))
    static_dir: Path = field(default_factory=lambda: Path(_env("DASHBOARD_STATIC_DIR", "../web/dist")))
    session_ttl_seconds: int = field(default_factory=lambda: int(_env("DASHBOARD_SESSION_TTL_SECONDS", "43200")))
    cookie_secure: bool = field(default_factory=lambda: _env("DASHBOARD_COOKIE_SECURE", "false").lower() == "true")
