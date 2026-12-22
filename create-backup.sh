#!/bin/bash
set -euo pipefail
umask 077

BACKUP_ROOT=${BACKUP_ROOT:-./backups}
TIMESTAMP=$(date -u +%Y%m%dT%H%M%SZ)
BACKUP_DIR="${BACKUP_ROOT}/${TIMESTAMP}"
RELEASE_MANIFEST=${RELEASE_MANIFEST:-./release.env}

mkdir -p "$BACKUP_ROOT"
mkdir "$BACKUP_DIR"

cleanup_failed_backup() {
  rm -rf "$BACKUP_DIR"
}

trap cleanup_failed_backup ERR

docker compose exec -T postgres sh -c \
  'PGPASSWORD="$POSTGRES_PASSWORD" pg_dump --format=custom --create --username="$POSTGRES_USER" --dbname="$POSTGRES_DB"' \
  > "${BACKUP_DIR}/postgres.dump"

docker compose run --pull never --rm --no-deps -T api tar -C /app/static -czf - . \
  > "${BACKUP_DIR}/static-data.tar.gz"

cp docker-compose.yml "$BACKUP_DIR/compose.yml"
if [[ -f release.json ]]; then
  cp release.json "$BACKUP_DIR/"
  python3 -c 'import json; print(json.load(open("release.json"))["root"])' > "$BACKUP_DIR/git-revision.txt"
else
  git rev-parse HEAD > "$BACKUP_DIR/git-revision.txt"
fi
cp "$RELEASE_MANIFEST" "${BACKUP_DIR}/release.env"
(
  cd "$BACKUP_DIR"
  extra=()
  if [[ -f release.json ]]; then extra+=(release.json); fi
  if command -v sha256sum > /dev/null 2>&1; then
    sha256sum postgres.dump static-data.tar.gz release.env compose.yml git-revision.txt ${extra[@]+"${extra[@]}"} > SHA256SUMS
  else
    shasum -a 256 postgres.dump static-data.tar.gz release.env compose.yml git-revision.txt ${extra[@]+"${extra[@]}"} > SHA256SUMS
  fi
)

./verify-backup.sh "$BACKUP_DIR"
trap - ERR
echo "Backup created: ${BACKUP_DIR}"
