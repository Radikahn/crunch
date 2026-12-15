"""Content for the demo gateway: a small seed repo and scripted local-model sessions that edit it.

Every edit_file old_string below matches the seed files exactly, so the real ToolExecutor applies them.
"""

SEED_REPO: dict[str, str] = {
    "pyproject.toml": """[project]
name = "shop-api"
version = "0.4.0"
requires-python = ">=3.12"
dependencies = ["fastapi>=0.115", "pydantic>=2"]

[dependency-groups]
dev = ["pytest>=8", "httpx>=0.27"]
""",
    "README.md": """# shop-api

Order and account API for the storefront.

    uv run uvicorn app.main:app --reload
    uv run pytest -q
""",
    "app/__init__.py": "",
    "app/main.py": """from fastapi import FastAPI

from app.auth import router as auth_router
from app.orders import router as orders_router

app = FastAPI(title="shop-api")
app.include_router(auth_router, prefix="/auth")
app.include_router(orders_router, prefix="/orders")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
""",
    "app/auth.py": """from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.db import get_user
from app.security import issue_token, verify_password

router = APIRouter()


class Login(BaseModel):
    email: str
    password: str


@router.post("/login")
def login(body: Login) -> dict[str, str]:
    user = get_user(body.email)
    if user is None or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="invalid credentials")
    return {"token": issue_token(user.id)}
""",
    "app/security.py": """import hashlib
import hmac
import secrets

SECRET = "change-me"


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(8)
    digest = hashlib.sha256(f"{salt}:{password}".encode()).hexdigest()
    return f"sha256${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    _, salt, _ = stored.split("$")
    return hmac.compare_digest(hash_password(password, salt), stored)


def issue_token(user_id: int) -> str:
    return f"{user_id}.{secrets.token_urlsafe(24)}"
""",
    "app/orders.py": """from fastapi import APIRouter

from app.db import list_orders

router = APIRouter()


@router.get("")
def orders(customer_id: int) -> list[dict]:
    return [o.as_dict() for o in list_orders(customer_id)]
""",
    "app/db.py": """import sqlite3
from dataclasses import dataclass

DB_PATH = "shop.db"


@dataclass
class User:
    id: int
    email: str
    password_hash: str


@dataclass
class Order:
    id: int
    customer_id: int
    total_cents: int
    status: str

    def as_dict(self) -> dict:
        return {"id": self.id, "total_cents": self.total_cents, "status": self.status}


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def get_user(email: str) -> User | None:
    conn = connect()
    row = conn.execute("SELECT id, email, password_hash FROM users WHERE email = ?", (email,)).fetchone()
    conn.close()
    return User(**row) if row else None


def list_orders(customer_id: int) -> list[Order]:
    conn = connect()
    rows = conn.execute(
        "SELECT id, customer_id, total_cents, status FROM orders WHERE customer_id = ? ORDER BY id DESC",
        (customer_id,),
    ).fetchall()
    conn.close()
    return [Order(**r) for r in rows]
""",
    "tests/__init__.py": "",
    "tests/conftest.py": """import sqlite3

import pytest

from app import db
from app.security import hash_password


@pytest.fixture(autouse=True)
def seeded_db(tmp_path, monkeypatch):
    path = tmp_path / "shop.db"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, password_hash TEXT);"
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INT, total_cents INT, status TEXT);"
    )
    conn.execute("INSERT INTO users VALUES (1, 'ada@example.com', ?)", (hash_password("correct horse"),))
    conn.executemany("INSERT INTO orders VALUES (?, 7, ?, 'paid')", [(i, i * 1000) for i in range(1, 46)])
    conn.commit()
    conn.close()
    return path
""",
    "tests/test_auth.py": """from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_login_ok():
    r = client.post("/auth/login", json={"email": "ada@example.com", "password": "correct horse"})
    assert r.status_code == 200 and r.json()["token"].startswith("1.")


def test_login_rejects_bad_password():
    r = client.post("/auth/login", json={"email": "ada@example.com", "password": "nope"})
    assert r.status_code == 401
""",
}

# ---------------------------------------------------------------------------------------------------------------
# Scenario 1: rate limiting (plan -> approve -> code with a failing then passing test run -> revise -> done)
# ---------------------------------------------------------------------------------------------------------------

RATELIMIT_PY = '''"""In-process sliding-window rate limiter (one instance per worker process)."""

import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable


class RateLimiter:
    def __init__(self, limit: int, window_seconds: float, clock: Callable[[], float] = time.monotonic):
        self.limit = limit
        self.window = window_seconds
        self.clock = clock
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str) -> float | None:
        """Record an attempt. Returns None if allowed, else the seconds until the next attempt is allowed."""
        now = self.clock()
        with self._lock:
            hits = self._hits[key]
            while hits and now - hits[0] >= self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                return self.window - (now - hits[0])
            hits.append(now)
            return None


login_limiter = RateLimiter(limit=5, window_seconds=60)
'''

TEST_RATELIMIT_PY = '''from fastapi.testclient import TestClient

from app.main import app
from app.ratelimit import RateLimiter, login_limiter

client = TestClient(app)
BAD = {"email": "ada@example.com", "password": "nope"}


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_allows_up_to_limit_then_blocks():
    clock = FakeClock()
    rl = RateLimiter(limit=3, window_seconds=60, clock=clock)
    assert [rl.hit("ip") for _ in range(3)] == [None, None, None]
    assert rl.hit("ip") == 60


def test_window_slides():
    clock = FakeClock()
    rl = RateLimiter(limit=2, window_seconds=10, clock=clock)
    rl.hit("ip"), rl.hit("ip")
    clock.now += 10
    assert rl.hit("ip") is None


def test_keys_are_independent():
    rl = RateLimiter(limit=1, window_seconds=60, clock=FakeClock())
    assert rl.hit("a") is None and rl.hit("b") is None


def test_login_returns_429_with_retry_after():
    login_limiter._hits.clear()
    for _ in range(5):
        assert client.post("/auth/login", json=BAD).status_code == 401
    r = client.post("/auth/login", json=BAD)
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) > 0
'''

PYTEST_FAIL = """[exit 1]
...F                                                                     [100%]
=================================== FAILURES ===================================
____________________ test_login_returns_429_with_retry_after ___________________

    def test_login_returns_429_with_retry_after():
        login_limiter._hits.clear()
        for _ in range(5):
            assert client.post("/auth/login", json=BAD).status_code == 401
>       r = client.post("/auth/login", json=BAD)

tests/test_ratelimit.py:41:
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _
.venv/lib/python3.12/site-packages/starlette/responses.py:63: in init_headers
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]
E   AttributeError: 'float' object has no attribute 'encode'
=========================== short test summary info ============================
FAILED tests/test_ratelimit.py::test_login_returns_429_with_retry_after - AttributeError: 'float' object has no attribute 'encode'
1 failed, 3 passed in 0.41s
"""

PYTEST_PASS_6 = """[exit 0]
......                                                                   [100%]
6 passed in 0.38s
"""

PYTEST_PASS_7 = """[exit 0]
.......                                                                  [100%]
7 passed in 0.42s
"""

RATELIMIT_TASK = """## Goal
Protect POST /auth/login against credential stuffing: at most 5 attempts per client IP per 60 seconds.
The 6th attempt gets 429 with a `Retry-After` header (whole seconds).

## Context
- app/auth.py: the login route.
- Keep it in-process (no Redis yet); we run a single worker per container.

## Acceptance criteria
- New module app/ratelimit.py with a RateLimiter(limit, window_seconds, clock) that is unit-testable with a fake clock.
- tests/test_ratelimit.py covering: limit reached, window slides, keys independent, 429 + Retry-After on the route.
- `uv run pytest -q` passes.

## Out of scope
- Other routes, persistence, configuration via env vars."""

RATELIMIT = {
    "label": "shop-api-login-ratelimit",
    "task": RATELIMIT_TASK,
    "plan": [
        {"text": "Let me look at how the project is laid out first.",
         "calls": [("list_files", {})]},
        {"text": "",
         "calls": [("read_file", {"path": "app/auth.py"}), ("read_file", {"path": "tests/test_auth.py"})]},
        {"text": "The route has no `Request` parameter yet. Checking whether anything else already depends on it.",
         "calls": [("search", {"pattern": "Request|Depends", "path": "app"})]},
        {"text": "",
         "calls": [("read_file", {"path": "tests/conftest.py"})]},
        {"text": "I have what I need.",
         "calls": [("submit_plan", {
             "understanding": "Limit POST /auth/login to 5 attempts per client IP per 60 s, returning 429 with a "
                              "Retry-After header in whole seconds on the 6th attempt. In-process state only.",
             "approach": "Add app/ratelimit.py with a thread-safe sliding-window RateLimiter that takes an injectable "
                         "clock. Instantiate login_limiter(limit=5, window=60). In app/auth.py accept the Request, "
                         "call login_limiter.hit(request.client.host) before checking credentials, and raise "
                         "HTTPException(429) with Retry-After when blocked. Unit-test the limiter with a fake clock "
                         "and add one route-level test.",
             "files_to_change": ["app/ratelimit.py", "app/auth.py", "tests/test_ratelimit.py"],
             "questions": ["Should a successful login reset the counter for that IP?"],
             "risks": "- Counters are per process; several uvicorn workers would each allow 5 attempts.\n"
                      "- Behind a proxy request.client.host is the proxy's IP unless --proxy-headers is set.",
         })]},
    ],
    "code": [
        {"text": "Starting with the limiter itself.",
         "calls": [("write_file", {"path": "app/ratelimit.py", "content": RATELIMIT_PY})]},
        {"text": "Now wiring it into the login route.",
         "calls": [("edit_file", {"path": "app/auth.py",
                                  "old_string": "from fastapi import APIRouter, HTTPException\n",
                                  "new_string": "from fastapi import APIRouter, HTTPException, Request\n"}),
                   ("edit_file", {"path": "app/auth.py",
                                  "old_string": "from app.db import get_user\n",
                                  "new_string": "from app.db import get_user\nfrom app.ratelimit import login_limiter\n"}),
                   ("edit_file", {"path": "app/auth.py",
                                  "old_string": "def login(body: Login) -> dict[str, str]:\n    user = get_user(body.email)\n",
                                  "new_string": "def login(body: Login, request: Request) -> dict[str, str]:\n"
                                                "    retry = login_limiter.hit(request.client.host if request.client else \"unknown\")\n"
                                                "    if retry is not None:\n"
                                                "        raise HTTPException(status_code=429, detail=\"too many attempts\",\n"
                                                "                            headers={\"Retry-After\": retry})\n"
                                                "    user = get_user(body.email)\n"})]},
        {"text": "",
         "calls": [("write_file", {"path": "tests/test_ratelimit.py", "content": TEST_RATELIMIT_PY})]},
        {"text": "Running the new tests.",
         "calls": [("run", {"command": "uv run pytest -q tests/test_ratelimit.py"}, PYTEST_FAIL)]},
        {"text": "Starlette needs header values as strings, and I passed the float straight through. Retry-After "
                 "should also be whole seconds, rounded up so clients never retry too early.",
         "calls": [("edit_file", {"path": "app/auth.py",
                                  "old_string": "headers={\"Retry-After\": retry})",
                                  "new_string": "headers={\"Retry-After\": str(math.ceil(retry))})"}),
                   ("edit_file", {"path": "app/auth.py",
                                  "old_string": "from fastapi import APIRouter, HTTPException, Request\n",
                                  "new_string": "import math\n\nfrom fastapi import APIRouter, HTTPException, Request\n"})]},
        {"text": "",
         "calls": [("run", {"command": "uv run pytest -q"}, PYTEST_PASS_6)]},
        {"text": "All green.",
         "calls": [("finish", {
             "summary": "Added an in-process sliding-window RateLimiter (app/ratelimit.py) and applied it to POST "
                        "/auth/login: 5 attempts per IP per 60 s, then 429 with Retry-After rounded up to whole seconds.",
             "files_changed": ["app/ratelimit.py", "app/auth.py", "tests/test_ratelimit.py"],
             "commands_run": ["uv run pytest -q tests/test_ratelimit.py (1 failure: header value was a float; fixed)",
                              "uv run pytest -q (6 passed)"],
             "open_issues": ["Successful logins do not reset the counter yet (my plan question was not answered)."],
         })]},
    ],
    "revise_message": "Looks good. Yes: a successful login should clear that IP's counter. Add a `reset(key)` method "
                      "and a test that 4 failures + 1 success + 5 failures is still allowed.",
    "revise": [
        {"text": "Adding reset() to the limiter.",
         "calls": [("edit_file", {"path": "app/ratelimit.py",
                                  "old_string": "\n\nlogin_limiter = RateLimiter(limit=5, window_seconds=60)\n",
                                  "new_string": "\n    def reset(self, key: str) -> None:\n"
                                                "        with self._lock:\n"
                                                "            self._hits.pop(key, None)\n"
                                                "\n\nlogin_limiter = RateLimiter(limit=5, window_seconds=60)\n"})]},
        {"text": "",
         "calls": [("edit_file", {"path": "app/auth.py",
                                  "old_string": "    return {\"token\": issue_token(user.id)}\n",
                                  "new_string": "    if request.client:\n"
                                                "        login_limiter.reset(request.client.host)\n"
                                                "    return {\"token\": issue_token(user.id)}\n"}),
                   ("edit_file", {"path": "tests/test_ratelimit.py",
                                  "old_string": "def test_login_returns_429_with_retry_after():",
                                  "new_string": "def test_success_resets_counter():\n"
                                                "    login_limiter._hits.clear()\n"
                                                "    good = {\"email\": \"ada@example.com\", \"password\": \"correct horse\"}\n"
                                                "    for _ in range(4):\n"
                                                "        client.post(\"/auth/login\", json=BAD)\n"
                                                "    assert client.post(\"/auth/login\", json=good).status_code == 200\n"
                                                "    assert all(client.post(\"/auth/login\", json=BAD).status_code == 401 for _ in range(5))\n"
                                                "\n\ndef test_login_returns_429_with_retry_after():"})]},
        {"text": "",
         "calls": [("run", {"command": "uv run pytest -q tests"}, PYTEST_PASS_7)]},
        {"text": "",
         "calls": [("finish", {
             "summary": "A successful login now clears that IP's counter (RateLimiter.reset), with a test for it.",
             "files_changed": ["app/ratelimit.py", "app/auth.py", "tests/test_ratelimit.py"],
             "commands_run": ["uv run pytest -q tests (7 passed)"],
             "open_issues": [],
         })]},
    ],
}

# ---------------------------------------------------------------------------------------------------------------
# Scenario 2: pagination (straightforward, no revision)
# ---------------------------------------------------------------------------------------------------------------

TEST_ORDERS_PY = '''from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_first_page_defaults_to_20_newest_first():
    body = client.get("/orders", params={"customer_id": 7}).json()
    assert [o["id"] for o in body["items"]] == list(range(45, 25, -1))
    assert body["next_cursor"] == 26


def test_cursor_walks_all_pages():
    seen, cursor = [], None
    while True:
        params = {"customer_id": 7, "limit": 20} | ({"cursor": cursor} if cursor else {})
        body = client.get("/orders", params=params).json()
        seen += [o["id"] for o in body["items"]]
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert seen == list(range(45, 0, -1))


def test_limit_is_capped():
    assert client.get("/orders", params={"customer_id": 7, "limit": 500}).status_code == 422
'''

PAGINATION_TASK = """## Goal
GET /orders returns every order for a customer; large customers time out. Add cursor-based pagination.

## Changes
- app/db.py list_orders(customer_id, limit, before_id=None) -> list[Order], newest first, `id < before_id` when given.
- app/orders.py: query params `limit` (default 20, 1..100, 422 outside) and `cursor` (last seen id).
  Response becomes {"items": [...], "next_cursor": int | null}.

## Acceptance criteria
- tests/test_orders.py: default page, walking all pages, limit cap.
- `uv run pytest -q` passes."""

PAGINATION = {
    "label": "shop-api-orders-pagination",
    "task": PAGINATION_TASK,
    "plan": [
        {"text": "", "calls": [("read_file", {"path": "app/orders.py"}), ("read_file", {"path": "app/db.py"})]},
        {"text": "Checking for other callers of list_orders before I change its signature.",
         "calls": [("search", {"pattern": "list_orders", "path": "."})]},
        {"text": "", "calls": [("submit_plan", {
            "understanding": "Paginate GET /orders with a keyset cursor (last seen order id), limit 1..100 "
                             "(default 20), returning {items, next_cursor}.",
            "approach": "Extend db.list_orders with limit and before_id (WHERE id < ? ORDER BY id DESC LIMIT ?). "
                        "Fetch limit+1 rows to know whether another page exists. Validate limit with "
                        "Query(ge=1, le=100) so FastAPI returns 422.",
            "files_to_change": ["app/db.py", "app/orders.py", "tests/test_orders.py"],
            "questions": [],
            "risks": ["This is a breaking response-shape change for existing clients of GET /orders."],
        })]},
    ],
    "code": [
        {"text": "Updating the query first.",
         "calls": [("edit_file", {"path": "app/db.py",
                                  "old_string": "def list_orders(customer_id: int) -> list[Order]:\n    conn = connect()\n"
                                                "    rows = conn.execute(\n"
                                                "        \"SELECT id, customer_id, total_cents, status FROM orders WHERE customer_id = ? ORDER BY id DESC\",\n"
                                                "        (customer_id,),\n    ).fetchall()\n",
                                  "new_string": "def list_orders(customer_id: int, limit: int, before_id: int | None = None) -> list[Order]:\n"
                                                "    conn = connect()\n"
                                                "    rows = conn.execute(\n"
                                                "        \"SELECT id, customer_id, total_cents, status FROM orders \"\n"
                                                "        \"WHERE customer_id = ? AND id < ? ORDER BY id DESC LIMIT ?\",\n"
                                                "        (customer_id, before_id if before_id is not None else 2**63 - 1, limit),\n"
                                                "    ).fetchall()\n"})]},
        {"text": "",
         "calls": [("write_file", {"path": "app/orders.py", "content":
             "from fastapi import APIRouter, Query\n\nfrom app.db import list_orders\n\nrouter = APIRouter()\n\n\n"
             "@router.get(\"\")\n"
             "def orders(customer_id: int, limit: int = Query(20, ge=1, le=100), cursor: int | None = None) -> dict:\n"
             "    rows = list_orders(customer_id, limit + 1, before_id=cursor)\n"
             "    page = rows[:limit]\n"
             "    next_cursor = page[-1].id if len(rows) > limit else None\n"
             "    return {\"items\": [o.as_dict() for o in page], \"next_cursor\": next_cursor}\n"})]},
        {"text": "", "calls": [("write_file", {"path": "tests/test_orders.py", "content": TEST_ORDERS_PY})]},
        {"text": "", "calls": [("run", {"command": "uv run pytest -q tests/test_orders.py tests/test_auth.py"},
                                "[exit 0]\n.....                                                                    [100%]\n5 passed in 0.36s\n")]},
        {"text": "", "calls": [("finish", {
            "summary": "GET /orders is now keyset-paginated: limit (1..100, default 20) and cursor, returning "
                       "{items, next_cursor}. db.list_orders takes limit/before_id; one extra row decides next_cursor.",
            "files_changed": ["app/db.py", "app/orders.py", "tests/test_orders.py"],
            "commands_run": ["uv run pytest -q tests/test_orders.py tests/test_auth.py (5 passed)"],
            "open_issues": "Response shape changed; the storefront client needs updating.",
        })]},
    ],
}

# ---------------------------------------------------------------------------------------------------------------
# Scenario 3: the model gets stuck and the job fails after nudges
# ---------------------------------------------------------------------------------------------------------------

ARGON_TASK = """## Goal
Move password hashing from salted SHA-256 to argon2id (argon2-cffi). Existing sha256$ hashes must keep working
and be upgraded transparently on the next successful login.

## Context
- app/security.py: hash_password / verify_password.

## Acceptance criteria
- New hashes start with $argon2id$.
- Legacy hashes verify, and login rehashes them.
- `uv run pytest -q` passes."""

PIP_FAIL = """[exit 1]
  × Failed to download `argon2-cffi==23.1.0`
  ├─▶ Request failed after 3 retries
  ╰─▶ error sending request for url (https://pypi.org/simple/argon2-cffi/)
      dns error: failed to lookup address information: Temporary failure in name resolution
"""

ARGON = {
    "label": "shop-api-argon2",
    "task": ARGON_TASK,
    "plan": [
        {"text": "", "calls": [("read_file", {"path": "app/security.py"})]},
        {"text": "", "calls": [("search", {"pattern": "verify_password|hash_password", "path": "."})]},
        {"text": "", "calls": [("submit_plan", {
            "understanding": "Switch to argon2id via argon2-cffi while still verifying legacy sha256$ hashes, "
                             "and rehash on successful login.",
            "approach": "Add argon2-cffi to pyproject. hash_password uses PasswordHasher(). verify_password "
                        "dispatches on the prefix. Add needs_rehash() and call it from the login route.",
            "files_to_change": ["pyproject.toml", "app/security.py", "app/auth.py", "tests/test_security.py"],
            "questions": [],
            "risks": ["Needs network access to install argon2-cffi in the sandbox."],
        })]},
    ],
    "code": [
        {"text": "Installing the dependency first.",
         "calls": [("run", {"command": "uv add argon2-cffi"}, PIP_FAIL)]},
        {"text": "The sandbox can't reach PyPI, so I can't install argon2-cffi. I'll wait for the dependency.",
         "calls": []},
        {"text": "I still can't proceed without argon2-cffi being installed.", "calls": []},
        {"text": "Without the package, any implementation I write can't be tested.", "calls": []},
        {"text": "Blocked on the network.", "calls": []},
    ],
}

SCENARIOS = {"ratelimit": RATELIMIT, "pagination": PAGINATION, "argon": ARGON}

# Canned results for the commands the scripted model runs that the in-memory sandbox can't execute.
RUNTIMES = """project asks for: python 3.12 (pyproject.toml), uv (uv.lock)
installed: python 3.12.8, uv 0.9.4, node 22.12.0
"""
