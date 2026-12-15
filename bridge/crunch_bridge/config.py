import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_FILE = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "crunch" / "config.toml"
STATE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "crunch"
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "crunch"
SRC_DIR = DATA_DIR / "src"


@dataclass(frozen=True)
class Config:
    url: str
    key: str
    context: dict = field(default_factory=dict)   # [context] table, see context.ContextConfig


def load() -> Config:
    """Env vars win over ~/.config/crunch/config.toml (keys: url, key)."""
    data = tomllib.loads(CONFIG_FILE.read_text(encoding="utf-8")) if CONFIG_FILE.exists() else {}
    url = os.environ.get("CRUNCH_URL") or data.get("url")
    key = os.environ.get("CRUNCH_KEY") or data.get("key")
    if not url or not key:
        raise SystemExit(f"crunch: set CRUNCH_URL and CRUNCH_KEY, or write url/key to {CONFIG_FILE}")
    return Config(url=url.rstrip("/"), key=key, context=data.get("context", {}))


def update_url() -> str | None:
    """Return the update URL from env var CRUNCH_UPDATE_URL or config.toml key update_url, or None if unset.
    
    Strips trailing slashes from the URL.
    """
    raw = os.environ.get("CRUNCH_UPDATE_URL")
    if raw:
        return raw.rstrip("/")
    
    try:
        data = tomllib.loads(CONFIG_FILE.read_text(encoding="utf-8")) if CONFIG_FILE.exists() else {}
        raw = data.get("update_url")
        if raw:
            return raw.rstrip("/")
    except (OSError, tomllib.TOMLDecodeError):
        # If we can't read the config file, treat it as unset
        pass
    
    return None