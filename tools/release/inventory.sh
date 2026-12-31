#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 || ( "$2" != report && "$2" != enforce ) ]]; then
  echo 'Usage: inventory.sh RELEASE_DIRECTORY report|enforce' >&2
  exit 2
fi
release_dir=$(cd "$1" && pwd)
mode=$2
test "$(uname -sm)" = 'Linux x86_64'
test -f "$release_dir/engine.oci.tar"
skopeo inspect --raw "oci-archive:$release_dir/engine.oci.tar" > "$release_dir/manifest.oci.json"
test "$(skopeo manifest-digest "$release_dir/manifest.oci.json")" = \
  "$(jq -er '.image.digest' "$release_dir/release.json")"

tools_dir=$(mktemp -d)
trap 'rm -rf "$tools_dir"' EXIT

install_tool() {
  local name=$1 version=$2 checksum=$3
  local archive="${name}_${version}_linux_amd64.tar.gz"
  curl --fail --silent --show-error --location --retry 3 --max-time 180 \
    "https://github.com/anchore/$name/releases/download/v$version/$archive" \
    --output "$tools_dir/$archive"
  printf '%s  %s\n' "$checksum" "$tools_dir/$archive" | sha256sum --check
  tar -xzf "$tools_dir/$archive" -C "$tools_dir" "$name"
}

install_tool syft 1.58.0 8bf6b1b9f1cd0b9eaca595f8f4b45f5d2815850a5b0f78d31fac0023772d24e8
"$tools_dir/syft" scan "oci-archive:$release_dir/engine.oci.tar" \
  -o "spdx-json=$release_dir/sbom.spdx.json" -o "syft-json=$tools_dir/sbom.syft.json"
jq -e '.spdxVersion == "SPDX-2.3" and (.packages | length > 0)' "$release_dir/sbom.spdx.json" >/dev/null

install_tool grype 0.124.0 eac3d7bfde660dcf286c32da3e470e1dd957fe5fe31bf4b32967587b35fb28fe
# A DB update or scanning error fails both modes. Report mode records findings for
# contributor CI. Enforce mode protects the distribution boundary.
"$tools_dir/grype" "sbom:$tools_dir/sbom.syft.json" -o json > "$release_dir/vulnerabilities.json"
jq -e '.matches | type == "array"' \
  "$release_dir/vulnerabilities.json" >/dev/null
high_or_critical=$(jq '[.matches[] | select(.vulnerability.severity | ascii_downcase | . == "high" or . == "critical")] | length' \
  "$release_dir/vulnerabilities.json")
printf 'SPDX packages: %s\nHigh or critical vulnerability matches: %s\n' \
  "$(jq '.packages | length' "$release_dir/sbom.spdx.json")" "$high_or_critical"
if [[ "$mode" == enforce && "$high_or_critical" != 0 ]]; then
  echo 'Vulnerability gate failed. Review vulnerabilities.json before distribution.' >&2
  exit 1
fi
