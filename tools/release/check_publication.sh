#!/usr/bin/env bash
set -euo pipefail

: "${GH_REPO:?}"
: "${VERSION:?}"
: "${SOURCE_SHA:?}"
: "${IMAGE_DIGEST:?}"
: "${QUALIFICATION_RUN:?}"
: "${RIGHTS_COMMENT:?}"
: "${IMAGE:?}"

[[ "$GH_REPO" == mk779779/dxScale && "$IMAGE" == ghcr.io/mk779779/dxscale-engine ]]
[[ "$VERSION" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]
[[ "$SOURCE_SHA" =~ ^[a-f0-9]{40}$ && "$IMAGE_DIGEST" =~ ^sha256:[a-f0-9]{64}$ ]]
[[ "$QUALIFICATION_RUN" =~ ^[1-9][0-9]*$ && "$RIGHTS_COMMENT" =~ ^[1-9][0-9]*$ ]]

repo_url="repos/$GH_REPO"
test "$(gh api "$repo_url" --jq '.id')" = 1518660285
test "$(gh api "$repo_url/issues/3" --jq '.state')" = closed

# A repository owner records approval for this exact source and OCI manifest on #3.
approval="Approved for distribution: v$VERSION $SOURCE_SHA $IMAGE_DIGEST"
gh api "$repo_url/issues/comments/$RIGHTS_COMMENT" | jq -e \
  --arg issue "https://api.github.com/$repo_url/issues/3" --arg approval "$approval" \
  '.issue_url == $issue and .author_association == "OWNER" and
   (.body | gsub("\r"; "") | split("\n") | index($approval) != null)' >/dev/null

tag="refs/tags/v$VERSION"
test "$(git cat-file -t "$tag")" = tag
test "$(git rev-parse "$tag^{commit}")" = "$SOURCE_SHA"
test "$(git rev-parse HEAD)" = "$SOURCE_SHA"

gh api "$repo_url/actions/workflows/ci.yml/runs?head_sha=$SOURCE_SHA&event=push&status=success" | jq -e \
  --arg source "$SOURCE_SHA" 'any(.workflow_runs[];
    .head_sha == $source and .head_branch == "main" and .event == "push" and .conclusion == "success")' >/dev/null
gh api "$repo_url/actions/runs/$QUALIFICATION_RUN" | jq -e --arg source "$SOURCE_SHA" \
  '.head_sha == $source and .head_branch == "main" and .event == "workflow_dispatch" and
   .path == ".github/workflows/engine-candidate.yml" and .conclusion == "success" and
   .head_repository.id == 1518660285 ' >/dev/null

# GHCR defaults new packages to private. Confirm this configured package already
# allows anonymous pulls before writing there. Use an empty credential store.
auth_dir=$(mktemp -d)
trap 'rm -rf "$auth_dir"' EXIT
printf '{"auths":{}}\n' > "$auth_dir/auth.json"
if gh api --include "$repo_url/releases/tags/v$VERSION" > "$auth_dir/release-response"; then
  echo "Release v$VERSION is already published." >&2
  exit 1
fi
if ! grep -Eq '^HTTP/[^ ]+ 404([[:space:]]|$)' "$auth_dir/release-response"; then
  echo 'Could not establish that the release version is unused.' >&2
  exit 1
fi
skopeo list-tags --authfile "$auth_dir/auth.json" "docker://$IMAGE" >/dev/null
