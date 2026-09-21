#!/usr/bin/env bash
# Brings the dasbar test stacks up/down. Usage: testing/stacks.sh up|down|ps
#
# All stack data lives under $DASBAR_TEST_DATA (default: testing/stacks/data).
# On a ZFS host, point it at a directory whose subdirectories are datasets:
#   DASBAR_TEST_DATA=/mnt/tank/dasbar-test testing/stacks.sh up
# (see "Testing on a ZFS host" in the README for the datasets to create).
set -euo pipefail
cd "$(dirname "$0")/stacks"

action="${1:?usage: stacks.sh up|down|ps}"
export DASBAR_TEST_DATA="${DASBAR_TEST_DATA:-$PWD/data}"

if [ "$action" = up ]; then
  # Existing dataset mountpoints are left alone; the rest are created as plain
  # directories (subdir/inner is meant to be one, inside a larger dataset).
  mkdir -p "$DASBAR_TEST_DATA"/{app/html,app/pgdata,app/pgwal,cache/redis,subdir/inner}
fi

for stack in cache app sibling subdir; do
  case "$action" in
    up)   docker compose -f "$stack/docker-compose.yml" up -d ;;
    down) docker compose -f "$stack/docker-compose.yml" down ;;
    ps)   docker compose -f "$stack/docker-compose.yml" ps ;;
    *)    echo "unknown action: $action" >&2; exit 2 ;;
  esac
done
