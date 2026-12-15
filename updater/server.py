import gzip
import hashlib
import io
import json
import os
import sys
import tarfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def build_tarball(src_root: Path) -> bytes:
    """Build a deterministic tarball with specific exclusions."""
    # Files and directories to include
    include_paths = [
        "bridge",
        "skill", 
        "scripts/install-client.sh",
        "scripts/install-client.ps1"
    ]

    # Build list of files to include, excluding unwanted patterns
    files_to_include = []

    # Process each path to include
    for path in include_paths:
        full_path = src_root / path
        if full_path.exists():
            if full_path.is_dir():
                # Walk directory recursively
                for root, dirs, files in os.walk(full_path):
                    rel_root = Path(root).relative_to(src_root)
                    # Filter out directories to exclude
                    dirs[:] = [d for d in dirs if d not in ("tests", "__pycache__", ".venv", ".pytest_cache")]
                    
                    for file in files:
                        file_path = Path(root) / file
                        # Skip files ending with .pyc
                        if file.endswith(".pyc"):
                            continue
                        # Check if any component of the path contains excluded patterns
                        rel_path = file_path.relative_to(src_root)
                        if any(excluded in str(rel_path).split(os.sep) for excluded in ["tests", "__pycache__", ".venv", ".pytest_cache"]):
                            continue
                        files_to_include.append(file_path)
            else:
                # Single file
                files_to_include.append(full_path)

    # Sort files for deterministic output
    files_to_include.sort()

    # Create the tarball in memory
    tar_buffer = io.BytesIO()
    with tarfile.TarFile(fileobj=tar_buffer, mode="w", format=tarfile.GNU_FORMAT) as tar:
        # Add all files under a top-level 'crunch/' directory
        for file_path in files_to_include:
            rel_path = file_path.relative_to(src_root)
            arcname = f"crunch/{rel_path}"
            
            # Set permissions for executables
            mode = file_path.stat().st_mode
            
            # Create tarinfo with consistent attributes
            tarinfo = tarfile.TarInfo(name=arcname)
            tarinfo.size = file_path.stat().st_size
            tarinfo.mtime = 0
            tarinfo.uid = 0
            tarinfo.gid = 0
            tarinfo.uname = ""
            tarinfo.gname = ""
            tarinfo.mode = mode & 0o777  # Preserve only permission bits, no extra ones
            tarinfo.type = tarfile.REGTYPE  # Regular file type
            
            # Open and add file content
            with file_path.open("rb") as fh:
                tar.addfile(tarinfo, fh)

    tar_bytes = tar_buffer.getvalue()

    # Compress with gzip, ensuring deterministic output
    gz_buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=gz_buffer, mode="wb", mtime=0) as gz:
        gz.write(tar_bytes)
    return gz_buffer.getvalue()


def version_of(data: bytes) -> str:
    """Compute the version (first 12 hex chars of SHA256) of the tarball."""
    return hashlib.sha256(data).hexdigest()[:12]


class Handler(BaseHTTPRequestHandler):
    def __init__(self, tarball: bytes, bootstrap_dir: Path, public_url: str | None, version: str, *args, **kwargs):
        self.tarball = tarball
        self.bootstrap_dir = bootstrap_dir
        self.public_url = public_url
        self.version = version
        super().__init__(*args, **kwargs)

    def do_GET(self):
        # Strip query string
        path = self.path.split('?')[0]
        if path == "/health":
            self._send_json({"ok": True})
        elif path == "/version":
            self._send_json({"version": self.version})
        elif path == "/crunch.tar.gz":
            self._send_tarball()
        elif path == "/install.sh":
            self._send_bootstrap_script("bootstrap.sh")
        elif path == "/install.ps1":
            self._send_bootstrap_script("bootstrap.ps1")
        else:
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()

    def do_POST(self):
        self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
        self.end_headers()

    def do_PUT(self):
        self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
        self.end_headers()

    def do_DELETE(self):
        self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
        self.end_headers()

    def do_PATCH(self):
        self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
        self.end_headers()

    def _send_json(self, data: dict):
        json_str = json.dumps(data)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(json_str)))
        self.end_headers()
        self.wfile.write(json_str.encode("utf-8"))

    def _send_tarball(self):
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/gzip")
        self.send_header("Content-Length", str(len(self.tarball)))
        self.send_header("X-Crunch-Version", self.version)
        self.end_headers()
        self.wfile.write(self.tarball)

    def _send_bootstrap_script(self, script_name: str):
        script_path = self.bootstrap_dir / script_name
        if not script_path.exists():
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()
            return

        # Read the script content
        content = script_path.read_text("utf-8")

        # Determine public URL
        if self.public_url:
            url = self.public_url.rstrip("/")
        else:
            host_header = self.headers.get("Host")
            if host_header:
                url = f"http://{host_header}"
            else:
                # Fallback to localhost if no Host header
                url = "http://localhost:8090"

        # Replace placeholder
        content = content.replace("__UPDATE_URL__", url)

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content.encode("utf-8"))

    def log_message(self, format, *args):
        # Suppress logging for cleaner output
        pass


def make_handler(tarball: bytes, bootstrap_dir: Path, public_url: str | None, version: str):
    """Factory function to create a handler class."""
    class HandlerWithTarball(Handler):
        def __init__(self, *args, **kwargs):
            super().__init__(tarball, bootstrap_dir, public_url, version, *args, **kwargs)
    return HandlerWithTarball


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "--build":
        src_root = Path(sys.argv[2])
        out_dir = Path(sys.argv[3])
        out_dir.mkdir(parents=True, exist_ok=True)
        tarball = build_tarball(src_root)
        (out_dir / "crunch.tar.gz").write_bytes(tarball)
        print(f"Built tarball to {out_dir}/crunch.tar.gz")
        return

    # For server mode
    port = int(os.environ.get("CRUNCH_UPDATER_PORT", 8090))
    dist_dir = Path(os.environ.get("CRUNCH_DIST_DIR", "/app/dist"))
    public_url = os.environ.get("CRUNCH_PUBLIC_URL")

    # Load tarball and bootstrap scripts
    tarball_path = dist_dir / "crunch.tar.gz"
    if not tarball_path.exists():
        raise FileNotFoundError(f"Tarball not found at {tarball_path}")

    tarball = tarball_path.read_bytes()
    bootstrap_dir = Path(__file__).parent / "bootstrap"
    if not bootstrap_dir.exists():
        raise FileNotFoundError(f"Bootstrap directory not found at {bootstrap_dir}")

    version = version_of(tarball)
    handler_class = make_handler(tarball, bootstrap_dir, public_url, version)
    server = ThreadingHTTPServer(("0.0.0.0", port), handler_class)
    print(f"Starting updater server on port {port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...")
        server.shutdown()


if __name__ == "__main__":
    main()