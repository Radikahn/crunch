#!/usr/bin/env bash
# Run on the server: ./scripts/add-user.sh alice   -> appends a key to keys.yaml and prints it.
# The gateway picks up keys.yaml changes without a restart.
set -euo pipefail
cd "$(dirname "$0")/.."
user="${1:?usage: add-user.sh <name>}"
[[ "$user" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || { echo "name must be lowercase letters, digits, dashes"; exit 1; }
[ -f keys.yaml ] || echo "users:" > keys.yaml
grep -qE "^users:" keys.yaml || echo "users:" >> keys.yaml
grep -qE "^  $user:" keys.yaml && { echo "$user already exists"; exit 1; }
key="crk-$(openssl rand -hex 24)"
# Insert right under `users:` so other top-level keys (e.g. `admins:`) can sit anywhere in the file.
awk -v line="  $user: \"$key\"" '{ print } /^users:/ { print line }' keys.yaml > keys.yaml.tmp
cat keys.yaml.tmp > keys.yaml && rm keys.yaml.tmp   # keep keys.yaml's permissions
echo "$key"
