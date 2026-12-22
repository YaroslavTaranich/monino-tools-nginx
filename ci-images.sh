#!/bin/bash
set -euo pipefail
# Bash 3.2 can continue after a failed [[ ... ]] even with errexit.
if [[ ${1:-} == publish ]]; then
  if [[ ${GITHUB_ACTIONS:-} != true || ${GITHUB_REF_TYPE:-} != tag ||
        ${GITHUB_EVENT_NAME:-} != workflow_dispatch || ${GITHUB_REF_PROTECTED:-} != true ||
        ${MONINO_PUBLISH:-} != true || ${PUBLISH_REQUESTED:-} != true ]]; then
    echo "Publication disabled" >&2
    exit 1
  fi
fi
./validate-release.sh
git diff --quiet HEAD -- release.env VERSION api admin user || exit 1
source release.env
platform=linux/amd64
refs=()
for app in api admin user; do
  case $app in
    api) version=$API_VERSION; revision=$API_COMMIT; url= ;;
    admin) version=$ADMIN_VERSION; revision=$ADMIN_COMMIT; url=REACT_APP_API_URL=https://api.moninotools.ru ;;
    user) version=$USER_VERSION; revision=$USER_COMMIT; url=NEXT_PUBLIC_API_URL=https://api.moninotools.ru/ ;;
  esac
  repo=ghcr.io/yaroslavtaranich/monino-tools-$app
  key=$(printf '%s\n' "$revision" "$version" "$url" "$platform" | sha256sum | cut -d' ' -f1)
  args=(--platform "$platform" --build-arg APP_VERSION="$version" --build-arg VCS_REF="$revision" --label "com.moninotools.inputs=$key")
  if [[ -n $url ]]; then args+=(--build-arg "$url"); fi
  if [[ ${1:-} == publish ]]; then
    ref="$repo:inputs-$key"
    if docker buildx imagetools inspect "$ref" >inspect.txt 2>inspect.err; then
      digest=$(awk '/^Digest:/ {print $2; exit}' inspect.txt)
    else
      grep -Eiq 'manifest unknown|not found' inspect.err || exit 1
      git -C "$app" archive "$revision" | docker buildx build "${args[@]}" --push --metadata-file metadata.json -t "$ref" -
      digest=$(jq -er '."containerimage.digest"' metadata.json)
    fi
    [[ $digest =~ ^sha256:[a-f0-9]{64}$ ]] || exit 1
    docker pull --platform "$platform" "$repo@$digest"
    test "$(docker image inspect -f '{{index .Config.Labels "com.moninotools.inputs"}}' "$repo@$digest")" = "$key"
    refs+=("$repo@$digest")
  else
    git -C "$app" archive "$revision" | docker buildx build "${args[@]}" --load -t "monino-ci-$app:test" -
  fi
done
if [[ ${1:-} == publish ]]; then
  python3 -B bundle.py bundle "$platform" "${refs[@]}"
  tar czf monino.tar.gz -C bundle .
  sha256sum monino.tar.gz bundle/release.json
fi
