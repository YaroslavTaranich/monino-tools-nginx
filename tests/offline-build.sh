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

# The legacy transition needs the actual published frontend, not a relabelled build.
if [[ ${2:-} == --legacy ]]; then
  [[ $(git -C user rev-parse 'v2.1.0^{commit}') == a85a415cf7b1ec8b12cfdb633ed335b14b08b6ca ]]
  mkdir "$out/old"
  git -C user archive v2.1.0 | tar -C "$out/old" -xf -
  (cd "$out/old" && npm ci --offline --no-audit --no-fund && npm run build)
fi
