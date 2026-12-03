#!/usr/bin/env bash
# Bump every pinned release version in lockstep, then check nothing was missed.
# Usage: scripts/bump-version.sh X.Y.Z[-rcN]   (from anywhere in the repo)
# Folding changelog fragments and tagging stay manual (docs/releasing.md).
set -euo pipefail

new="${1:-}"
if [[ ! "$new" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-rc[0-9]+)?$ ]]; then
    echo "usage: $0 X.Y.Z[-rcN]" >&2
    exit 2
fi

cd "$(git rev-parse --show-toplevel)"
old="$(sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml)"
if [[ -z "$old" || "$old" == "$new" ]]; then
    echo "current version '$old' is missing or already $new" >&2
    exit 1
fi
o="${old//./\\.}"

sed -i "s/^version = \"$o\"$/version = \"$new\"/" pyproject.toml
sed -i "s/^__version__ = \"$o\"$/__version__ = \"$new\"/" ha_spark/__init__.py
sed -i "s/^version: \"$o\"$/version: \"$new\"/" ha_spark_addon/config.yaml
sed -i "s/\"version\": \"$o\"/\"version\": \"$new\"/" custom_components/ha_spark/manifest.json
sed -i "s/== \"$o\"$/== \"$new\"/" tests/test_packaging.py
sed -i "s/\"addon_release\": \"$o\"/\"addon_release\": \"$new\"/" tests_ha/test_versions.py
grep -rlZ "\"release_version\": \"$o\"" tests/fixtures/contract \
    | xargs -0 -r sed -i "s/\"release_version\": \"$o\"/\"release_version\": \"$new\"/"

left="$(grep -rn -F "\"$old\"" --exclude=CHANGELOG.md --exclude-dir=changelog.d \
    pyproject.toml ha_spark custom_components ha_spark_addon tests tests_ha || true)"
if [[ -n "$left" ]]; then
    echo "still pinned to $old (update this script or the file):" >&2
    echo "$left" >&2
    exit 1
fi

python -m pytest -q -p no:warnings tests/test_packaging.py
echo "bumped $old -> $new; run the full gates before tagging v$new"
