#!/usr/bin/env bash
# redis-paths-changed.sh <base> <head> says whether a pull request changes the Redis code. The E2E
# job of .github/workflows/tests.yml runs it on a pull request's base and head, on the full history
# (fetch-depth: 0), and runs the E2E suite on a Redis broadcaster as well when it does; pushes and
# manual runs always run it.
#
# The Redis code, the files and lines that shape the run on Redis:
#   - the Redis broadcaster, the pub/sub code and the broadcast URI check of opal-server, the E2E
#     suite's Redis compose file and the stack it sits on (REDIS_FILES below);
#   - an added or removed line that names redis, in any case, in the E2E suite's own modules
#     (app-tests/*.py, not app-tests/git-leak): the Redis run's readiness check and compose file;
#   - an added or removed line that names redis, in any case, or permit-broadcaster or
#     fastapi-websocket-pubsub, the libraries the Redis broadcaster builds on, in a requirements
#     file (requirements*.txt or requirements*.in), a pyproject.toml, or uv.lock; the images' lock
#     docker/lock/requirements.txt is a requirements file too.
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

REDIS_FILES=(
  packages/opal-server/opal_server/broadcast_redis.py
  packages/opal-server/opal_server/pubsub.py
  packages/opal-server/opal_server/pubsub_resilience.py
  packages/opal-server/opal_server/redis_utils.py
  packages/opal-server/opal_server/publisher.py
  app-tests/docker-compose.yml
  app-tests/docker-compose-redis.yml
)
SUITE=(':(glob)app-tests/*.py')
REQUIREMENTS=('*requirements*.txt' '*requirements*.in' '*pyproject.toml' 'uv.lock')
REDIS_LINE='[Rr][Ee][Dd][Ii][Ss]'
REQUIREMENT_LINE="$REDIS_LINE|broadcaster|websocket.pubsub"

fail() {
  echo "redis-paths-changed: $*" >&2
  exit 2
}

[[ $# -eq 2 ]] || fail "usage: redis-paths-changed.sh <base> <head>"
base=$1
head=$2

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1

for revision in "$base" "$head"; do
  [[ $revision != -* ]] || fail "\"$revision\" is an option, not a commit"
  git rev-parse --quiet --verify "$revision^{commit}" >/dev/null ||
    fail "\"$revision\" is not a commit of this repository; the checkout needs fetch-depth: 0"
done
merge_base=$(git merge-base "$base" "$head") ||
  fail "\"$base\" and \"$head\" have no merge base"

files=$(git diff --no-renames --name-only "$merge_base" "$head" -- "${REDIS_FILES[@]}") ||
  fail "git diff of the Redis files from $merge_base to $head failed"
suite=$(git diff --no-renames --name-only -G "$REDIS_LINE" \
  "$merge_base" "$head" -- "${SUITE[@]}") ||
  fail "git diff of the E2E suite from $merge_base to $head failed"
requirements=$(git diff --no-renames --name-only -G "$REQUIREMENT_LINE" \
  "$merge_base" "$head" -- "${REQUIREMENTS[@]}") ||
  fail "git diff of the dependency files from $merge_base to $head failed"

if [[ -z $files && -z $suite && -z $requirements ]]; then
  echo "redis-paths-changed: no Redis code changed from $merge_base to $head" >&2
  echo changed=false
  exit 0
fi
while IFS= read -r path; do
  [[ -z $path ]] || echo "redis-paths-changed: $path changed" >&2
done <<<"$files"
while IFS= read -r path; do
  [[ -z $path ]] || echo "redis-paths-changed: $path changed a line that names redis" >&2
done <<<"$suite"
while IFS= read -r path; do
  [[ -z $path ]] ||
    echo "redis-paths-changed: $path changed a line that names redis or a library it builds on" >&2
done <<<"$requirements"
echo changed=true
