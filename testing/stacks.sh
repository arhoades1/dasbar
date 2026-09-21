#!/usr/bin/env bash
# Brings the dasbar test stacks up/down. Usage: testing/stacks.sh up|down|ps
set -euo pipefail
cd "$(dirname "$0")/stacks"

action="${1:?usage: stacks.sh up|down|ps}"
for stack in cache app sibling; do
  case "$action" in
    up)   docker compose -f "$stack/docker-compose.yml" up -d ;;
    down) docker compose -f "$stack/docker-compose.yml" down ;;
    ps)   docker compose -f "$stack/docker-compose.yml" ps ;;
    *)    echo "unknown action: $action" >&2; exit 2 ;;
  esac
done
