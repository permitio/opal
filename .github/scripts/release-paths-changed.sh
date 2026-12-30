#!/usr/bin/env bash
# release-paths-changed.sh <base> <head> says whether a pull request changes what the release
# builds or runs (RELEASE_PATHS below). The version job of .github/workflows/on_release.yml runs it
# on a pull request's base and head, on the full history (fetch-depth: 0), and the release's dry
# run builds only when it does. A release never asks it: a release always builds.
#
# It is a script and not a paths filter on the workflow's trigger, because GitHub leaves the
# checks of a workflow that such a filter skips pending for good: the check "Release dry run"
# could then not be required without blocking every other pull request.
#
# It compares head with its merge base with base, as a pull request's diff does, so a change that
# reached base after the branch point is not counted. A file moved away counts as a change.
#
# It prints changed=true or changed=false on stdout, for $GITHUB_OUTPUT, and on stderr the files
# that decided it. git runs with GIT_CONFIG_GLOBAL=/dev/null and GIT_CONFIG_NOSYSTEM=1, so no user
# or system configuration changes what it lists.
#
# Exit codes: 0 with the answer; 2 when it cannot tell: the arguments are wrong, base or head is
# not a commit of the repository, they have no merge base, or git diff failed.
set -euo pipefail

# Paths from the repository root: * matches within one directory, ** across them.
RELEASE_PATHS=(
  'docker/**'
  'scripts/**'
  'packages/*/pyproject.toml'
  'packages/*/hatch_readme.py'
  'pyproject.toml'
  'uv.lock'
  '.python-version'
  'semver2pypi.py'
  '.github/workflows/on_release.yml'
  # Every workflow script, the ones the release runs and the ones they run among them. Their
  # tests under .github/scripts/tests run in tests.yml.
  '.github/scripts/*'
  '.github/image-waivers.toml'
  '.github/binaries.lock'
  '.dockerignore'
)

fail() {
  echo "release-paths-changed: $*" >&2
  exit 2
}

[[ $# -eq 2 ]] || fail "usage: release-paths-changed.sh <base> <head>"
base=$1
head=$2

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
# git reads each path as a glob whose * stops at a /, as if it started with :(glob).
export GIT_GLOB_PATHSPECS=1

for revision in "$base" "$head"; do
  [[ $revision != -* ]] || fail "\"$revision\" is an option, not a commit"
  git rev-parse --quiet --verify "$revision^{commit}" >/dev/null ||
    fail "\"$revision\" is not a commit of this repository; the checkout needs fetch-depth: 0"
done
merge_base=$(git merge-base "$base" "$head") ||
  fail "\"$base\" and \"$head\" have no merge base"

files=$(git diff --no-renames --name-only "$merge_base" "$head" -- "${RELEASE_PATHS[@]}") ||
  fail "git diff of the release's files from $merge_base to $head failed"

if [[ -z $files ]]; then
  echo "release-paths-changed: no file of the release changed from $merge_base to $head" >&2
  echo changed=false
  exit 0
fi
while IFS= read -r path; do
  echo "release-paths-changed: $path changed" >&2
done <<<"$files"
echo changed=true
