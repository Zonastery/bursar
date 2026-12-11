#!/usr/bin/env bash
set -euo pipefail

mode=${1:?expected check or publish}
case "$mode" in check|publish) ;; *) exit 2 ;; esac
commit=$(git rev-parse 'HEAD^{commit}')
root_ref="refs/tags/${GITHUB_REF_NAME}"
go_refs=("refs/tags/golang/${GITHUB_REF_NAME}" "refs/tags/golang/integrations/googleadk/${GITHUB_REF_NAME}")

read_remote_tags() {
  # ls-remote returns both a tag object and its peeled commit for annotated tags.
  tags=$(git ls-remote --tags origin "*${GITHUB_REF_NAME}" "*${GITHUB_REF_NAME}^{}")
}

commit_at() {
  awk -v ref="$1" '$2 == ref {object = $1} $2 == ref "^{}" {peeled = $1}
    END {print peeled ? peeled : object}' <<<"$tags"
}

check_tags() {
  if [[ $(commit_at "$root_ref") != "$commit" ]]; then
    echo "$root_ref no longer points to the tested commit $commit" >&2
    exit 1
  fi
  missing=()
  for ref in "${go_refs[@]}"; do
    current=$(commit_at "$ref")
    if [[ -z $current ]]; then
      missing+=("$commit:$ref")
    elif [[ $current != "$commit" ]]; then
      echo "$ref points to $current, expected $commit" >&2
      exit 1
    fi
  done
}

read_remote_tags
check_tags
if [[ $mode == publish && ${#missing[@]} -gt 0 ]]; then
  # Create missing tags together. A concurrent identical publication is safe.
  git push --atomic origin "${missing[@]}" || echo "Checking whether the tags already landed" >&2
  read_remote_tags
  check_tags
  if [[ ${#missing[@]} -gt 0 ]]; then
    echo "Go module tags are still missing: ${missing[*]}" >&2
    exit 1
  fi
fi
