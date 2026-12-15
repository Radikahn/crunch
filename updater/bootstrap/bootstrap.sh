#!/usr/bin/env bash
# Install crunch with: curl -fsSL __UPDATE_URL__/install.sh | CRUNCH_KEY=crk-... bash
set -euo pipefail

if [ -z "${CRUNCH_KEY:-}" ]; then
  echo "Usage: CRUNCH_KEY=crk-... curl -fsSL __UPDATE_URL__/install.sh | bash"
  exit 1
fi

# Check prerequisites
for cmd in uv git curl tar; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Missing required command: $cmd"
    if [ "$cmd" = "uv" ]; then
      echo "Install uv from https://docs.astral.sh/uv/"
    fi
    exit 1
  fi
done

# Determine data directory
if [ -n "${XDG_DATA_HOME:-}" ]; then
  DATA_DIR="$XDG_DATA_HOME/crunch"
else
  DATA_DIR="$HOME/.local/share/crunch"
fi

# Get version info
VERSION_URL="__UPDATE_URL__/version"
VERSION=$(curl -fsSL "$VERSION_URL" | sed -n 's/.*"version": *"\([0-9a-f]*\)".*/\1/p')
if [ -z "$VERSION" ]; then
  echo "Failed to fetch version"
  exit 1
fi

# Download tarball to temporary location
TMP_DIR=$(mktemp -d)
trap 'rm -rf "$TMP_DIR"' EXIT

TARBALL_PATH="$TMP_DIR/crunch.tar.gz"
curl -fsSL "__UPDATE_URL__/crunch.tar.gz" -o "$TARBALL_PATH"

# Verify integrity
if command -v sha256sum >/dev/null 2>&1; then
  CALCULATED_VERSION=$(sha256sum "$TARBALL_PATH" | cut -d' ' -f1 | cut -c1-12)
elif command -v shasum >/dev/null 2>&1; then
  CALCULATED_VERSION=$(shasum -a 256 "$TARBALL_PATH" | cut -d' ' -f1 | cut -c1-12)
else
  echo "No SHA256 utility found"
  exit 1
fi

if [ "$CALCULATED_VERSION" != "$VERSION" ]; then
  echo "Version mismatch: expected $VERSION, got $CALCULATED_VERSION"
  exit 1
fi

# Extract to data directory using a temporary directory first
EXTRACT_DIR_NEW="$DATA_DIR/src.new"
EXTRACT_DIR="$DATA_DIR/src"
rm -rf "$EXTRACT_DIR_NEW"
mkdir -p "$EXTRACT_DIR_NEW"
tar -xzf "$TARBALL_PATH" -C "$EXTRACT_DIR_NEW" --strip-components=1

# Move to final location atomically
rm -rf "$EXTRACT_DIR"
mv "$EXTRACT_DIR_NEW" "$EXTRACT_DIR"

# Write version file
echo "$VERSION" > "$EXTRACT_DIR/VERSION"

# Determine default CRUNCH_URL
UPDATE_URL="__UPDATE_URL__"
if [[ "$UPDATE_URL" =~ :[0-9]+$ ]]; then
  # Strip port from URL
  BASE_URL=$(printf '%s' "$UPDATE_URL" | sed -E 's#^(https?://[^/:]+).*#\1#')
else
  BASE_URL="$UPDATE_URL"
fi
CRUNCH_URL="${CRUNCH_URL:-$BASE_URL:8080}"

# Run install script
CRUNCH_UPDATE_URL="__UPDATE_URL__" "$EXTRACT_DIR/scripts/install-client.sh" "$CRUNCH_URL" "$CRUNCH_KEY"

echo "Installation complete! Run 'crunch doctor' to verify."