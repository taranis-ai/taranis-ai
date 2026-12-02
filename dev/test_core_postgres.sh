#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/../src/core"
container=$(docker run --detach --rm --publish 127.0.0.1::5432 --tmpfs /var/lib/postgresql \
  --env POSTGRES_USER=core_test --env POSTGRES_PASSWORD=core_test postgres:18-alpine)
trap 'docker rm -f "$container" >/dev/null' EXIT

# The entrypoint's temporary initialization server accepts socket connections only.
for _ in {1..60}; do
  if docker exec "$container" pg_isready -h 127.0.0.1 -U core_test -d core_test >/dev/null; then
    port=$(docker port "$container" 5432/tcp)
    CORE_TEST_POSTGRES_PORT="${port##*:}" uv run --frozen --no-sync pytest \
      tests/application/user_workspace/assessment/test_story_search_updates.py::test_partial_move_updates_both_searchable_stories
    exit 0
  fi
  sleep 1
done

echo "PostgreSQL did not become ready" >&2
exit 1
