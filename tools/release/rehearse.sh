#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 3 && $# != 4 ]]; then
  echo 'Usage: rehearse.sh BASELINE_COMMIT RELEASE_DIRECTORY RECEIPT_PATH [PUBLISHED_BASELINE_IMAGE]' >&2
  exit 2
fi
baseline=$(git rev-parse --verify "$1^{commit}")
candidate=$(git rev-parse HEAD)
git merge-base --is-ancestor "$baseline" "$candidate"
if [[ "$baseline" == "$candidate" ]]; then
  echo 'Choose a baseline commit preceding the candidate.' >&2
  exit 2
fi
release_dir=$(cd "$2" && pwd)
receipt=$3
published_baseline=${4:-}
if [[ -n "$published_baseline" && ! "$published_baseline" =~ ^ghcr\.io/mk779779/dxscale-engine@sha256:[a-f0-9]{64}$ ]]; then
  echo 'Use a published dxScale engine digest for the predecessor.' >&2
  exit 2
fi
scratch=$(mktemp -d)
registry_container=
cleanup() {
  if [[ -n "$registry_container" ]]; then
    docker rm -f "$registry_container" >/dev/null
  fi
  rm -rf "$scratch"
}
trap cleanup EXIT

registry_container=$(docker run -d -p 127.0.0.1::5000 \
  registry:3.0.0@sha256:6c5666b861f3505b116bb9aa9b25175e71210414bd010d92035ff64018f9457e)
registry=$(docker port "$registry_container" 5000/tcp)
for _ in {1..30}; do
  if curl --fail --silent --max-time 2 "http://$registry/v2/" >/dev/null; then
    break
  fi
  sleep 1
done
curl --fail --silent --show-error --max-time 3 "http://$registry/v2/" >/dev/null

repository="$registry/dxscale/engine"
skopeo copy --preserve-digests --dest-tls-verify=false \
  "oci-archive:$release_dir/engine.oci.tar" "docker://$repository:candidate"

registry_digest() {
  skopeo inspect --raw --tls-verify=false "docker://$repository:$1" > "$scratch/manifest.json"
  skopeo manifest-digest "$scratch/manifest.json"
}
candidate_digest=$(registry_digest candidate)
expected_digest=$(jq -er '.image.digest' "$release_dir/release.json")
test "$candidate_digest" = "$expected_digest"

migration_head() {
  local image=$1
  local heads
  heads=$(docker run --rm --network none --entrypoint alembic "$image" heads)
  if [[ ! "$heads" =~ ^([a-zA-Z0-9_]+)\ \(head\)$ ]]; then
    echo 'Expected a single Alembic head in the engine image.' >&2
    return 1
  fi
  printf '%s\n' "${BASH_REMATCH[1]}"
}
if [[ -n "$published_baseline" ]]; then
  baseline_image=$published_baseline
else
  PYTHONPATH=tools python3 - "$baseline" "$scratch/context" <<'PY'
from pathlib import Path
import sys

from stage_context import stage

stage("platform", Path(sys.argv[2]), revision=sys.argv[1])
PY
  docker build --platform linux/amd64 --target headless \
    --label "org.opencontainers.image.revision=$baseline" --tag "$repository:baseline" "$scratch/context"
  docker push "$repository:baseline"
  baseline_image="$repository@$(registry_digest baseline)"
fi
candidate_image="$repository@$candidate_digest"
baseline_migration=$(migration_head "$baseline_image")
candidate_migration=$(migration_head "$candidate_image")

python3 -B tools/qualification/release.py --confirm-disposable \
  --baseline-source "$baseline" --baseline-image "$baseline_image" --baseline-migration "$baseline_migration" \
  --candidate-source "$candidate" --candidate-image "$candidate_image" --candidate-migration "$candidate_migration" \
  --receipt "$receipt"
