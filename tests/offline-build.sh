#!/bin/bash
set -euo pipefail
out=$1
mkdir "$out"
for app in user admin api; do
  mkdir "$out/$app"
  git -C "$app" archive HEAD | tar -C "$out/$app" -xf -
  cp -R "$app/node_modules" "$out/$app/"
done
export NEXT_TELEMETRY_DISABLED=1 NEXT_PUBLIC_API_URL=http://api:3000/ INTERNAL_API_URL=http://127.0.0.1:1/ REACT_APP_API_URL=http://api:3000
(cd "$out/user" && npm run build)
(cd "$out/admin" && npm run build)
(cd "$out/api" && npm run build)
