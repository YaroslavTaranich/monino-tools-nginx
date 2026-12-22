#!/bin/bash
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
cd "$SCRIPT_DIR"
# shellcheck source=release-lib.sh
source ./release-lib.sh

validate_release_source "${1:-release.env}"

if [[ ${GITHUB_REF_TYPE:-} == tag ]]; then
  [[ ${GITHUB_REF_NAME:-} == "v${INFRA_VERSION}" ]] ||
    release_error "tag ${GITHUB_REF_NAME:-} does not match v${INFRA_VERSION}"
  [[ $(git rev-parse "refs/tags/${GITHUB_REF_NAME}^{commit}") == "$(git rev-parse HEAD)" ]] ||
    release_error "root tag does not point to this commit"
fi

for app in api admin user; do
  [[ $(git ls-files -s "$app" | awk '$1 == "160000" {print $2}') == "$(git -C "$app" rev-parse HEAD)" ]] ||
    release_error "gitlink mismatch for $app"
  [[ -z $(git -C "$app" status --porcelain --untracked-files=normal) ]] ||
    release_error "dirty build context for $app"
  python3 - "$app" <<'PY'
import json, sys
from pathlib import Path
app = Path(sys.argv[1])
version = json.loads((app / "package.json").read_text())["version"]
lock = json.loads((app / "package-lock.json").read_text())
if not version == lock["version"] == lock["packages"][""]["version"] == json.loads(
        (app / ".release-please-manifest.json").read_text())["."]:
    sys.exit("Release Please version mismatch")
PY
  if [[ ${GITHUB_REF_TYPE:-} == tag || ${CHECK_COMPONENT_TAGS:-} == true ]]; then
    [[ $(git -C "$app" rev-parse "v$(package_version "$app")^{commit}") == "$(git -C "$app" rev-parse HEAD)" ]] ||
      release_error "$app must point to a released version"
  fi
done
