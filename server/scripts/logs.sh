#!/usr/bin/env bash
# Tail gateway + vLLM logs on the server: CRUNCH_HOST=user@gpu-box ./server/scripts/logs.sh
ssh -t "${CRUNCH_HOST:?set CRUNCH_HOST}" "cd ${CRUNCH_DIR:-~/crunch}/server && docker compose logs -f --tail 100"
