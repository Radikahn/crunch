import hashlib
import io
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import httpx

from . import config


class UpgradeError(Exception):
    """Raised when an upgrade fails due to invalid data or file system issues."""


def installed_version(src_dir: Path = config.SRC_DIR) -> str | None:
    """Read the installed version from the VERSION file in src_dir, or None if missing."""
    try:
        version_file = src_dir / "VERSION"
        if version_file.exists():
            return version_file.read_text(encoding="utf-8").strip()
    except OSError:
        # If we can't read the file, treat it as if no version is installed
        pass
    return None


def fetch_latest(update_url: str, client: httpx.Client | None = None) -> str:
    """Fetch the latest version from the update server."""
    close_client = False
    if client is None:
        client = httpx.Client()
        close_client = True
    
    try:
        response = client.get(f"{update_url}/version", timeout=30)
        response.raise_for_status()
        data = response.json()
        version = data.get("version")
        if not isinstance(version, str) or not version:
            raise UpgradeError(f"Invalid version format from update server: {version}")
        # Validate that version is a valid hex string
        try:
            int(version, 16)
        except ValueError:
            raise UpgradeError(f"Invalid version format from update server: {version}")
        return version
    except httpx.HTTPError as e:
        raise UpgradeError(f"cannot reach update server {update_url}: {e}")
    except ValueError as e:
        raise UpgradeError(f"invalid JSON from update server: {e}")
    finally:
        if close_client:
            client.close()


def install_tarball(data: bytes, version: str, src_dir: Path) -> None:
    """Install a tarball from bytes, verifying the SHA256 hash and extracting to src_dir."""
    # Verify the hash
    actual_hash = hashlib.sha256(data).hexdigest()[:12]
    if actual_hash != version:
        raise UpgradeError(f"SHA256 mismatch: expected {version}, got {actual_hash}")
    
    temp_dir = src_dir.parent / "src.new"
    extract_dir = src_dir.parent / "src.extract"
    old_src_dir = src_dir.parent / "src.old"
    if temp_dir.exists():
        shutil.rmtree(temp_dir)
    
    # Create parent directories
    temp_dir.parent.mkdir(parents=True, exist_ok=True)
    
    try:
        # Create a temp directory for the extraction
        if extract_dir.exists():
            shutil.rmtree(extract_dir)
        extract_dir.mkdir(parents=True, exist_ok=True)
        
        # Extract to temp directory using BytesIO
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            # Validate members BEFORE extracting anything
            for member in tar.getmembers():
                # Check for absolute paths or paths with .. components
                if member.name.startswith("/") or ".." in member.name.split("/"):
                    raise UpgradeError(f"Invalid file path in tarball: {member.name}")
                
                # Check for symlinks with absolute targets or paths with ..
                if (member.issym() or member.islnk()) and (member.linkname.startswith("/") or ".." in member.linkname.split("/")):
                    raise UpgradeError(f"Invalid symlink in tarball: {member.name} -> {member.linkname}")
                
                # Check top-level directory
                if member.name.split("/")[0] != "crunch":
                    raise UpgradeError(f"Unexpected top-level directory in tarball: {member.name}")
            
            # Extract with filter="data"
            tar.extractall(path=extract_dir, filter="data")
        
        # Move crunch directory to final location
        crunch_dir = extract_dir / "crunch"
        if crunch_dir.exists():
            shutil.move(str(crunch_dir), str(temp_dir))
        else:
            raise UpgradeError("Expected crunch directory not found in tarball")
        
        # Write VERSION file
        (temp_dir / "VERSION").write_text(version, encoding="utf-8")
        
        # Atomic replacement
        if old_src_dir.exists():
            shutil.rmtree(old_src_dir)

        # Rename existing src_dir to src.old
        if src_dir.exists():
            src_dir.rename(old_src_dir)
        
        # Rename temp_dir to src_dir
        try:
            temp_dir.rename(src_dir)
        except OSError:
            # If renaming fails, restore old installation and re-raise
            if old_src_dir.exists():
                old_src_dir.rename(src_dir)
            raise
        
        # Remove old if it exists (should not happen after successful rename)
        if old_src_dir.exists():
            shutil.rmtree(old_src_dir)
            
    except Exception as e:
        # Restore old installation if something went wrong
        if old_src_dir.exists() and not src_dir.exists():
            old_src_dir.rename(src_dir)
        # Clean up temp directories
        if temp_dir.exists():
            shutil.rmtree(temp_dir)
        if extract_dir.exists():
            shutil.rmtree(extract_dir)
        # Wrap OSError/tarfile.TarError into UpgradeError
        if isinstance(e, (OSError, tarfile.TarError)):
            raise UpgradeError(f"Failed to extract tarball: {e}") from e
        raise


def run(check_only: bool = False, force: bool = False) -> int:
    """Main entry point for the upgrade command.

    Returns exit code (0 for success, 1 for error).
    """
    from . import ui

    update_url = config.update_url()
    if update_url is None:
        ui.error("no update server configured.",
                 detail=f"Set update_url in {ui.esc(config.CONFIG_FILE)}, or CRUNCH_UPDATE_URL.")
        return 1

    if not config.SRC_DIR.exists():
        ui.error("this install is not managed by the update server.",
                 detail=f"Update from source with {ui.cmd('git pull')}, or reinstall with the install script.")
        return 1

    try:
        with ui.status("Checking for updates…"):
            latest = fetch_latest(update_url)
    except UpgradeError as e:
        ui.error(ui.esc(e))
        return 1

    installed = installed_version(config.SRC_DIR)

    if latest == installed and not force:
        ui.success(f"crunch is up to date [muted]({ui.esc(installed)})[/]")
        return 0

    if check_only:
        ui.out().print(f"[accent]↑[/] update available: [muted]{ui.esc(installed or 'unknown')}[/] {ui.ARROW} "
                       f"[heading]{ui.esc(latest)}[/]")
        ui.hint(f"Install it with {ui.cmd('crunch upgrade')}")
        return 0

    try:
        with ui.status(f"Downloading {latest}…"), httpx.Client(timeout=120, follow_redirects=True) as client:
            response = client.get(f"{update_url}/crunch.tar.gz")
            response.raise_for_status()
            data = response.content
    except httpx.HTTPError as e:
        ui.error(f"failed to download the update from {ui.esc(update_url)}", detail=ui.esc(e))
        return 1

    try:
        with ui.status("Installing…"):
            install_tarball(data, latest, config.SRC_DIR)
    except UpgradeError as e:
        ui.error(f"upgrade failed: {ui.esc(e)}")
        return 1

    bridge_dir = config.SRC_DIR / "bridge"
    manual = f"Run it yourself: {ui.cmd(f'uv tool install --force --editable {bridge_dir}')}"
    try:
        with ui.status("Refreshing the CLI…"):
            result = subprocess.run([
                "uv", "tool", "install", "--force", "--editable", str(config.SRC_DIR / "bridge")
            ], check=False, capture_output=True, text=True)
        if result.returncode != 0:
            ui.error(f"files updated, but the CLI refresh failed: {ui.esc(result.stderr.strip())}", detail=manual)
            return 1
    except FileNotFoundError:
        ui.error("uv not found: files updated, but the CLI refresh failed.", detail=manual)
        return 1

    # The new CLI re-registers the hook and rewrites any installed completion scripts.
    crunch_bin = shutil.which("crunch") or sys.argv[0]
    for args, what in ((["install-hook"], "reinstall the SessionStart hook"),
                       (["completions", "--refresh"], "refresh shell completions")):
        try:
            result = subprocess.run([crunch_bin, *args], check=False, capture_output=True, text=True)
            if result.returncode != 0:
                ui.warn(f"failed to {what}: {ui.esc(result.stderr.strip())}")
        except Exception:
            ui.warn(f"failed to {what}")

    ui.success(f"upgraded [muted]{ui.esc(installed or 'unknown')}[/] {ui.ARROW} [heading]{ui.esc(latest)}[/]",
               detail="Restart Claude Code to pick up the new skill and MCP server.")
    return 0
