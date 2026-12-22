#!/bin/bash
set -euo pipefail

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

docker compose exec -T postgres psql \
  --username="$POSTGRES_USER" --dbname="$POSTGRES_DB" > /dev/null <<'SQL'
CREATE TABLE categories (id SERIAL PRIMARY KEY, image VARCHAR(255));
CREATE TABLE tool_images (id SERIAL PRIMARY KEY, storage_key VARCHAR(255) NOT NULL);
INSERT INTO categories (image) VALUES ('image/category.jpg');
INSERT INTO tool_images (storage_key) VALUES ('image/gallery.webp');
SQL

docker compose run --pull never --rm --no-deps -T api sh -c \
  "mkdir -p /app/static/image && touch /app/static/image/category.jpg /app/static/image/gallery.webp /app/static/image/orphan.webp"

docker compose run --pull never --rm --no-deps -T -e IMAGE_CLEANUP_MIN_AGE_HOURS=0 api \
  npm run images:cleanup
docker compose run --pull never --rm --no-deps -T api test -e /app/static/image/orphan.webp

docker compose run --pull never --rm --no-deps -T -e IMAGE_CLEANUP_MIN_AGE_HOURS=0 api \
  npm run images:cleanup -- --delete
docker compose run --pull never --rm --no-deps -T api sh -c \
  "test -e /app/static/image/category.jpg && test -e /app/static/image/gallery.webp && test ! -e /app/static/image/orphan.webp"

echo "Image cleanup test passed."
