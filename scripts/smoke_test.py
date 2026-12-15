"""End-to-end check against a live server, using two users' keys.

    uv run --with httpx scripts/smoke_test.py --url http://gpu-box:8080 --key-a crk-... --key-b crk-...

Checks: health, auth, cross-user isolation of sessions/jobs/files/runtimes, and a real
delegated job that returns a patch. Use --skip-job to leave the model out.
"""

import argparse
import io
import secrets
import sys
import tarfile

import httpx

FAILURES = []


def check(cond: bool, msg: str) -> None:
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILURES.append(msg)


def tarball(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--key-a", required=True)
    ap.add_argument("--key-b", required=True)
    ap.add_argument("--skip-job", action="store_true")
    args = ap.parse_args()

    A = httpx.Client(base_url=args.url, headers={"Authorization": f"Bearer {args.key_a}"}, timeout=900)
    B = httpx.Client(base_url=args.url, headers={"Authorization": f"Bearer {args.key_b}"}, timeout=900)
    marker = f"SECRET-{secrets.token_hex(8)}"
    label = f"/smoke/{secrets.token_hex(4)}"

    print("health / auth")
    check(A.get("/health").json().get("vllm") == "ok", "vLLM healthy")
    ua, ub = A.get("/v1/me").json()["user"], B.get("/v1/me").json()["user"]
    check(ua != ub, f"two distinct users ({ua}, {ub})")
    check(httpx.get(f"{args.url}/v1/me").status_code == 401, "no key -> 401")

    print("sessions")
    sa = A.post("/v1/sessions", json={"label": label}).json()["session_id"]
    sb = B.post("/v1/sessions", json={"label": label}).json()["session_id"]
    check(sa != sb, "same label, different users -> different sessions")
    r = A.post(f"/v1/sessions/{sa}/sync", content=tarball({"secret.txt": marker, "src/app.py": "x = 1\n"}))
    check(r.status_code == 200, f"sync: {r.text}")
    check(marker in A.post(f"/v1/sessions/{sa}/exec", json={"command": "cat secret.txt"}).json()["output"],
          "A sees its own file")

    print("isolation")
    for method, path, kw in [("get", f"/v1/sessions/{sa}/patch", {}),
                             ("post", f"/v1/sessions/{sa}/exec", {"json": {"command": "cat secret.txt"}}),
                             ("post", f"/v1/sessions/{sa}/sync", {"content": tarball({"x": "x"})}),
                             ("post", "/v1/jobs", {"json": {"session_id": sa, "task": "t"}})]:
        check(getattr(B, method)(path, **kw).status_code == 404, f"B -> {method.upper()} {path.split('/')[-1]} 404")
    out = B.post(f"/v1/sessions/{sb}/exec", json={"command": f"grep -rs {marker} / --exclude-dir=proc --exclude-dir=sys | head -n 3; ls /workspace"}).json()["output"]
    check(marker not in out, "A's marker not found anywhere in B's sandbox filesystem")
    vols = B.post(f"/v1/sessions/{sb}/exec", json={"command": "cat /proc/mounts | grep -c runtimes; test -S /var/run/docker.sock && echo HAS_SOCK || true"}).json()["output"]
    check("HAS_SOCK" not in vols, "sandbox has no docker socket")

    if not args.skip_job:
        print("delegated job (no plan step; may take a minute)")
        job = A.post("/v1/jobs", json={"session_id": sa, "require_plan": False, "task":
                     "Create src/mathx.py with a function `add(a: int, b: int) -> int` returning a + b. Nothing else."}).json()
        state = job
        for _ in range(10):
            state = A.get(f"/v1/jobs/{job['job_id']}/wait", params={"timeout": 120}).json()
            if state["state"] in ("done", "failed", "cancelled"):
                break
        check(state["state"] == "done", f"job finished: {state['state']} {state.get('error') or ''}")
        patch = A.get(f"/v1/sessions/{sa}/patch").text
        check("src/mathx.py" in patch and "def add" in patch, "patch contains the new file")
        check(B.get(f"/v1/jobs/{job['job_id']}").status_code == 404, "B cannot read A's job")

    A.delete(f"/v1/sessions/{sa}")
    B.delete(f"/v1/sessions/{sb}")
    print(f"\n{'ALL CHECKS PASSED' if not FAILURES else f'{len(FAILURES)} FAILED'}")
    sys.exit(1 if FAILURES else 0)


if __name__ == "__main__":
    main()
