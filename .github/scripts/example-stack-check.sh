#!/usr/bin/env bash
# example-stack-check.sh checks that the example stack (docker/docker-compose-example.yml, run on
# the images under test) works: that OPA, which the OPAL client runs, holds the data the OPAL
# server's data source gives it, so that http://localhost:8181/v1/data/users returns bob's country
# "US". The test-images job of .github/workflows/on_release.yml and the test job of
# .github/workflows/rebuild_images.yml run it once the stack is up.
#
# It asks OPA up to 70 times, one second apart: the 60 seconds the check has always given OPA to
# answer and the 10 more it has given the data. curl -f fails on an HTTP error and jq -e on a value
# that is not true, so neither passes a reply without the data.
#
# Exit codes: 0 when a reply holds the data; 1 when none did, with an error annotation and OPA's
# last reply; 2 when the check did not run: the script was given arguments, or curl or jq is not
# installed.
set -euo pipefail

url=http://localhost:8181/v1/data/users
data='.result.bob.location.country == "US"'
attempts=70

fail() {
  echo "::error title=Example stack::$*"
  exit 2
}

[[ $# -eq 0 ]] || fail "usage: example-stack-check.sh (it takes no arguments)"
for tool in curl jq; do
  command -v "$tool" >/dev/null 2>&1 ||
    fail "$tool is not installed, so OPA's data cannot be checked"
done

reply=''
for ((attempt = 1; attempt <= attempts; attempt++)); do
  if reply=$(curl -fsS --max-time 1 "$url" 2>&1) &&
    jq -e "$data" >/dev/null 2>&1 <<<"$reply"; then
    echo "example-stack-check: OPA returned the example data on request $attempt of $attempts"
    exit 0
  fi
  [[ $attempt -eq $attempts ]] || sleep 1
done

echo "::error title=Example stack::OPA did not return $data from $url in $attempts requests," \
  "one a second, so the stack did not deliver the example data; its last reply is below"
token=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
echo "::stop-commands::$token"
printf '%s\n' "$reply"
echo "::$token::"
exit 1
