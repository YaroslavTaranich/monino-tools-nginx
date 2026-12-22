#!/bin/bash
# Reuse cached Linux runtime dependencies with locally compiled distribution files.
set -euo pipefail
source release.env
out=$1
prefix=$2
[[ $prefix =~ ^monino-i2-[a-z0-9]+$ ]]
apps=(api admin user)
if [[ ${3:-} == --legacy ]]; then apps+=(old); fi
for app in "${apps[@]}"; do
  case $app in
    api) base=monino-tools-api:development; version=$API_VERSION; revision=$API_COMMIT ;;
    admin) base=monino-tools-admin:1.0.0; version=$ADMIN_VERSION; revision=$ADMIN_COMMIT ;;
    old) base=monino-tools-user:1.0.0; version=2.1.0; revision=a85a415cf7b1ec8b12cfdb633ed335b14b08b6ca ;;
    user) base=monino-tools-user:1.0.0; version=$USER_VERSION; revision=$USER_COMMIT ;;
  esac
  id=$(docker create --pull never --network none "$base")
  case $app in
    api) docker cp "$out/api/dist/." "$id:/app/dist"; docker cp "$out/api/package.json" "$id:/app/" ;;
    admin) docker cp "$out/admin/build/." "$id:/usr/share/nginx/html"; docker cp admin/nginx.conf "$id:/etc/nginx/conf.d/default.conf" ;;
    user|old)
      src="$out/$app/.next"
      docker cp "$src/standalone/.next/." "$id:/app/.next"
      docker cp "$src/static/." "$id:/app/.next/static"
      docker cp "$src/standalone/server.js" "$id:/app/"
      docker cp "$out/$app/public/." "$id:/app/public" ;;
  esac
  if [[ $app == old ]]; then
    docker commit -c "LABEL org.opencontainers.image.version=$version org.opencontainers.image.revision=$revision" "$id" "$prefix-user:old"
    docker rm "$id"
    continue
  fi
  docker commit -c "LABEL org.opencontainers.image.version=$version org.opencontainers.image.revision=$revision" "$id" "$prefix-$app:a"
  docker rm "$id"
  id=$(docker create --pull never --network none "$prefix-$app:a")
  docker commit -c 'LABEL test.revision=b' "$id" "$prefix-$app:b"
  docker rm "$id"
done
