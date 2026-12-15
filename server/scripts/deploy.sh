#!/usr/bin/env bash
# Deploy/update the stack on the model server over SSH. The host's ~/crunch is a git checkout:
# push your changes to the branch first; this pulls it there and rebuilds.
#   CRUNCH_HOST=user@gpu-box ./server/scripts/deploy.sh
# First run: clone the repo to $CRUNCH_DIR and create server/.env and server/keys.yaml (see README).
set -euo pipefail
HOST="${CRUNCH_HOST:?set CRUNCH_HOST=user@host}"
DIR="${CRUNCH_DIR:-~/crunch}"
BRANCH="${CRUNCH_BRANCH:-main}"

ssh "$HOST" "set -e; cd $DIR \
  && git fetch -q origin $BRANCH && git checkout -q $BRANCH && git merge -q --ff-only origin/$BRANCH \
  && git log --oneline -1 \
  && cd server && test -f .env && test -f keys.yaml \
  && docker compose --profile build build sandbox \
  && docker compose up -d --build \
  && docker compose ps \
  && if test -f ../dashboard/.env; then cd ../dashboard && docker compose up -d --build && docker compose ps; fi \
  && cd $DIR/updater && docker compose up -d --build && docker compose ps"
