#!/usr/bin/env bash
set -euo pipefail

: "${IMAGE:?}"
: "${IMAGE_DIGEST:?}"
: "${RELEASE_DIR:?}"
: "${VERSION:?}"
if [[ $# != 1 || ( "$1" != stage && "$1" != promote ) ]]; then
  echo 'Usage: publish_image.sh stage|promote' >&2
  exit 2
fi

test "$(jq -er '.image.digest' "$RELEASE_DIR/release.json")" = "$IMAGE_DIGEST"
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

verify_manifest() {
  local reference=$1
  skopeo inspect --raw "docker://$reference" > "$scratch/manifest.json"
  test "$(skopeo manifest-digest "$scratch/manifest.json")" = "$IMAGE_DIGEST"
}

# The workflow serializes writers per repository. If the tag already exists
# accept retries of that digest only, and stop on registry lookup errors.
tags=$(skopeo list-tags "docker://$IMAGE")
tag="v$VERSION"
if jq -e --arg tag "$tag" '.Tags | index($tag) != null' <<<"$tags" >/dev/null; then
  verify_manifest "$IMAGE:$tag"
elif [[ "$1" == promote ]]; then
  skopeo copy --preserve-digests "docker://$IMAGE@$IMAGE_DIGEST" "docker://$IMAGE:$tag"
  verify_manifest "$IMAGE:$tag"
fi

if [[ "$1" == stage ]]; then
  staging_tag="sha-${IMAGE_DIGEST#sha256:}"
  if jq -e --arg tag "$staging_tag" '.Tags | index($tag) != null' <<<"$tags" >/dev/null; then
    verify_manifest "$IMAGE:$staging_tag"
  else
    skopeo copy --preserve-digests "oci-archive:$RELEASE_DIR/engine.oci.tar" "docker://$IMAGE:$staging_tag"
  fi
fi
verify_manifest "$IMAGE@$IMAGE_DIGEST"
