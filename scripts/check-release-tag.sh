#!/usr/bin/env bash
# Fail a release PR until its vX.Y.Z tag exists at a commit in the PR (#950).
#
# Usage: scripts/check-release-tag.sh <base-sha> <head-sha>
#
# Compares the add-on `version` in ha_spark_addon/config.yaml at head and at
# the merge base of base and head, so a release merged to the base branch
# after the PR branched never counts as this PR's change.
# Unchanged: prints a skip line and exits 0. Changed: the tag v<head version>
# must exist locally (CI fetches every tag first), point at a commit that is in
# head's history but not base's, and carry the same config.yaml version there.
set -euo pipefail

CONFIG=ha_spark_addon/config.yaml
head=${2:?usage: $0 <base-sha> <head-sha>}
base=$(git merge-base "${1:?usage: $0 <base-sha> <head-sha>}" "$head")

version_at() {
  git show "$1:$CONFIG" 2>/dev/null \
    | sed -n -E 's/^version:[[:space:]]*"?([^"[:space:]]+)"?.*$/\1/p' | head -n 1
}

base_version=$(version_at "$base")
head_version=$(version_at "$head")
if [ -z "$head_version" ]; then
  echo "::error::No version found in $CONFIG at $head."
  exit 1
fi
if [ "$base_version" = "$head_version" ]; then
  echo "Add-on version unchanged ($head_version): no release tag needed."
  exit 0
fi

tag="v$head_version"
echo "Add-on version changes ${base_version:-(none)} -> $head_version: checking tag $tag."
if ! tagged=$(git rev-parse -q --verify "refs/tags/$tag^{commit}"); then
  echo "::error::Tag $tag does not exist. Push it at the release commit before merging" \
    "(docs/releasing.md), then re-run this check."
  exit 1
fi
if ! git merge-base --is-ancestor "$tagged" "$head" \
    || git merge-base --is-ancestor "$tagged" "$base"; then
  echo "::error::Tag $tag points at $tagged, which is not a commit in this PR." \
    "Tag the PR's release commit instead."
  exit 1
fi
if [ "$(version_at "$tagged")" != "$head_version" ]; then
  echo "::error::Tag $tag points at $tagged, where $CONFIG is not version $head_version." \
    "Tag the commit that bumps the version."
  exit 1
fi
echo "Tag $tag is at $tagged, in this PR, with version $head_version."
