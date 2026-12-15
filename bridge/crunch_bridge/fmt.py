"""Small formatting helpers shared by the MCP server and `crunch watch`."""

import re
from typing import Any

_BULLET = re.compile(r"^([-*•]|\d+[.)])\s+")


def as_list(v: Any) -> list[str]:
    """The model sometimes sends a list field as one string; split it into items instead of characters."""
    if not v:
        return []
    if isinstance(v, str):
        return [_BULLET.sub("", ln.strip()) for ln in v.splitlines() if ln.strip()]
    if isinstance(v, (list, tuple)):
        return [str(x) for x in v if str(x).strip()]
    return [str(v)]


def compact_number(n: float) -> str:
    a = abs(n)
    for size, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "k")):
        if a >= size:
            v = n / size
            s = str(round(v)) if abs(v) >= 100 else f"{v:.1f}".removesuffix(".0")
            return s + suffix
    return str(round(n))


def usd(x: float) -> str:
    return f"${compact_number(x)}" if abs(x) >= 1000 else f"${x:.2f}"


def duration(seconds: float) -> str:
    if seconds < 1:
        return f"{round(seconds * 1000)} ms"
    if seconds < 60:
        return f"{seconds:.1f} s"
    total = round(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m {s:02d}s"
