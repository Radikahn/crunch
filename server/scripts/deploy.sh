#!/usr/bin/env bash
# Deploy/update the stack on the model server. Copies a clean export of a git ref (default: main) with rsync,
# then rebuilds the sandbox image, gateway, dashboard and update server. The server holds plain files, no git.
#   CRUNCH_HOST=user@gpu-box ./server/scripts/deploy.sh
#   CRUNCH_JUMP=user@laptop CRUNCH_HOST=user@gpu-box ./server/scripts/deploy.sh   # when the server is only
#                                                                                  # reachable through another machine
# Server-only files (server/.env, server/keys.yaml, dashboard/.env, updater/.env) are never overwritten or
# deleted: the sync adds and updates files but removes nothing. Create them on the first deploy (see README).
set -euo pipefail
HOST="${CRUNCH_HOST:?set CRUNCH_HOST=user@host}"
JUMP="${CRUNCH_JUMP:-}"
DIR="${CRUNCH_DIR:-crunch}"           # on the server, relative to the login user's home
REF="${CRUNCH_REF:-main}"
STAGE="${CRUNCH_STAGE:-crunch-deploy}" # staging dir on the jump host, relative to its home

cd "$(git rev-parse --show-toplevel)"
git fetch -q origin "$REF" 2>/dev/null || true
if git rev-parse -q --verify "origin/$REF" >/dev/null; then SRC="origin/$REF"; else SRC="$REF"; fi
echo "deploying $(git log --oneline -1 "$SRC")"

EXPORT="$(mktemp -d)"
trap 'rm -rf "$EXPORT"' EXIT
git archive "$SRC" | tar -x -C "$EXPORT"

REBUILD="set -e; cd ~/$DIR/server && test -f .env && test -f keys.yaml \
  && docker compose --profile build build sandbox \
  && docker compose up -d --build \
  && docker compose ps \
  && if test -f ../dashboard/.env; then cd ../dashboard && docker compose up -d --build && docker compose ps; fi \
  && cd ~/$DIR/updater && docker compose up -d --build && docker compose ps"

if [ -z "$JUMP" ]; then
  rsync -a "$EXPORT/" "$HOST:$DIR/"
  ssh "$HOST" "$REBUILD"
else
  # The jump host stages an exact copy (--delete only touches the staging dir), then syncs it on to the server.
  rsync -a --delete "$EXPORT/" "$JUMP:$STAGE/"
  ssh "$JUMP" "rsync -a $STAGE/ $HOST:$DIR/ && ssh $HOST $(printf '%q' "$REBUILD")"
fi
