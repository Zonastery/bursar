#!/usr/bin/env bash
set -euo pipefail

tarball=${1:?expected npm tarball}
version=${GITHUB_REF_NAME#v}
tar -xOzf "$tarball" package/package.json |
  jq -e --arg version "$version" '.name == "@zonastery/bursar" and .version == $version' >/dev/null

response="${RUNNER_TEMP}/bursar-npm-version.json"
status=$(curl --silent --show-error --connect-timeout 10 --max-time 30 --retry 3 \
  --retry-max-time 90 --output "$response" --write-out '%{http_code}' \
  "https://registry.npmjs.org/@zonastery%2fbursar/${version}")
case "$status" in
  404) echo missing ;;
  200)
    published=$(jq -er '.dist.integrity' "$response")
    local_integrity="sha512-$(openssl dgst -sha512 -binary "$tarball" | openssl base64 -A)"
    if [[ $published != "$local_integrity" ]]; then
      echo "npm @zonastery/bursar@$version already exists with different contents" >&2
      exit 1
    fi
    echo published ;;
  *) echo "npm registry returned HTTP $status for @zonastery/bursar@$version" >&2; exit 1 ;;
esac
