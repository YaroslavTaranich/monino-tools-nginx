#!/bin/bash
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
TEST_ROOT=$(mktemp -d)
export COMPOSE_PROJECT_NAME="monino-test-$(python3 -c 'import secrets; print(secrets.token_hex(12))')"
export COMPOSE_FILE="$PWD/docker-compose.yml:$PWD/docker-compose.verify.yml"
if [[ ! -f release.json ]]; then
  export COMPOSE_ENV_FILES="$PWD/tests/local.env"
  export POSTGRES_USER=i2 POSTGRES_PASSWORD=local-test POSTGRES_DB=i2
fi
docker compose config -q
for resource in volume network; do
  existing=$(docker "$resource" ls -q --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME")
  [[ -z "$existing" ]] || exit 1
done
cleanup() {
  docker compose down -v > /dev/null 2>&1 || true
  rm -rf "$TEST_ROOT"
}
trap cleanup EXIT

docker compose up --no-build --pull never -d postgres
for _ in $(seq 1 30); do
  if docker compose exec -T postgres pg_isready -h 127.0.0.1 \
    --username="$POSTGRES_USER" --dbname="$POSTGRES_DB" > /dev/null; then
    break
  fi
  sleep 1
done
docker compose exec -T postgres pg_isready -h 127.0.0.1 \
  --username="$POSTGRES_USER" --dbname="$POSTGRES_DB" > /dev/null

"$SCRIPT_DIR/download-remote-backup.sh" latest "$TEST_ROOT/backups"
BACKUP_DIR=$(find "$TEST_ROOT/backups" -mindepth 1 -maxdepth 1 -type d | head -n 1)
[[ -n "$BACKUP_DIR" ]]

RESTORE_CONFIRM=yes RESTORE_START_SERVICES=no \
  "$SCRIPT_DIR/restore-backup.sh" "$BACKUP_DIR"
docker compose exec -T postgres psql \
  --username="$POSTGRES_USER" --dbname="$POSTGRES_DB" \
  --tuples-only --no-align --command='SELECT 1;' | grep -qx 1
TABLE_COUNT=$(docker compose exec -T postgres psql \
  --username="$POSTGRES_USER" --dbname="$POSTGRES_DB" \
  --tuples-only --no-align \
  --command="SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = 'public';")
(( TABLE_COUNT > 0 ))
docker compose run --pull never --rm --no-deps -T api tar -C /app/static -czf - . > /dev/null

echo "Remote backup restored successfully in isolated Docker volumes."
