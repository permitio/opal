#!/usr/bin/env bash
# vuln.sh [--prepare <directory>] scans the published packages' dependency ranges for known
# vulnerabilities with Trivy. .github/scripts/security-scan.sh runs it with --prepare; without
# it, vuln.sh scans and decides on its own, and runs the same way on any clone. It needs the
# network: it downloads uv, Trivy, the package metadata and the vulnerability database.
#
# opal-common, opal-client and opal-server declare their dependency ranges in their pyproject.toml
# files, and those ranges are what every downstream install resolves. package_ranges.py gathers
# them, and uv pip compile resolves them together for each Python the packages and images support
# (CPython 3.14) on manylinux x86_64, from wheels only, into two trees of exact pins, each the union
# of its Pythons' pins:
#
#   floor    every direct requirement at the lowest version its range admits (lowest-direct)
#   ceiling  every requirement at the newest version its range admits
#
# With --prepare, it only installs uv and Trivy with fetch-tool.sh and writes the trees as
# <directory>/floor/requirements.txt, <directory>/ceiling/requirements.txt and
# <directory>/lock/requirements.txt, the pins of uv.lock; the directory must
# not exist. Without it, it writes them to a temporary directory and runs trivy.sh block on each,
# which fails on a vulnerability of HIGH or CRITICAL severity that has a fixed version.
#
# Everything it prints is inside a stop-commands block, so that no tool output can issue a
# workflow command. uv and Trivy run without GH_TOKEN and GITHUB_TOKEN.
#
# Exit codes: 0 when both scans passed, or the trees were prepared; 1 when a scan found such a
# vulnerability and both scans ran; 2 when a scan did not run, the arguments are wrong, or the
# tools could not be installed or the trees resolved.
set -euo pipefail

token=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
echo "::stop-commands::$token"
trap 'echo "::$token::"' EXIT

fail() {
  echo "vuln: $*"
  echo "vuln: DID NOT RUN"
  exit 2
}

prepare=''
if [[ $# -eq 2 && $1 == --prepare && -n $2 ]]; then
  prepare=$2
elif [[ $# -ne 0 ]]; then
  fail "usage: vuln.sh [--prepare <directory>]"
fi
root=$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
cd -- "$root"
unset GH_TOKEN GITHUB_TOKEN

echo "vuln: installing uv and Trivy with fetch-tool.sh"
.github/scripts/fetch-tool.sh uv >/dev/null || fail "installing uv failed"
.github/scripts/fetch-tool.sh trivy >/dev/null || fail "installing Trivy failed"

if [[ -n $prepare ]]; then
  trees=$prepare
  mkdir -- "$trees" || fail "creating $trees failed; it must not exist"
else
  trees=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/vuln.XXXXXX") ||
    fail "creating a temporary directory failed"
fi
mkdir -- "$trees/floor" "$trees/ceiling" "$trees/lock" || fail "creating the tree directories failed"

ranges="$trees/ranges.in"
python3 .github/scripts/package_ranges.py packages/opal-common/pyproject.toml \
  packages/opal-client/pyproject.toml packages/opal-server/pyproject.toml >"$ranges" ||
  fail "reading the dependency ranges of the packages failed"
files=("$ranges")
pythons=(3.14)
compile=(bin/uv pip compile --no-config --no-header --quiet --no-build
  --index-url https://pypi.org/simple --python-platform x86_64-manylinux_2_28)
resolved="$trees/resolved"
mkdir -- "$resolved" || fail "creating the resolution directory failed"
echo "vuln: resolving the floor and the ceiling of the packages' ranges for Python ${pythons[*]}"
for tree in floor ceiling; do
  options=()
  [[ $tree != floor ]] || options=(--resolution lowest-direct)
  for python in "${pythons[@]}"; do
    "${compile[@]}" --python-version "$python" ${options[@]+"${options[@]}"} "${files[@]}" \
      -o "$resolved/$tree-$python.txt" || fail "resolving the $tree for Python $python failed"
  done
  sort -u -- "$resolved/$tree"-*.txt >"$trees/$tree/requirements.txt" ||
    fail "writing the $tree failed"
done
# The lockfile: every pin uv.lock holds, for every group, which is what the repository's own
# installs resolve. Its pins are exact, so it is scanned as it is.
bin/uv export --locked --all-packages --all-groups --no-emit-workspace --no-hashes \
  --format requirements-txt -o "$trees/lock/requirements.txt" || fail "exporting uv.lock failed"
if [[ -n $prepare ]]; then
  echo "vuln: prepared uv, Trivy and the trees in $trees"
  exit 0
fi

worst=0
for tree in floor ceiling lock; do
  echo "vuln: $tree"
  code=0
  .github/scripts/trivy.sh block "$trees/$tree/requirements.txt" || code=$?
  case $code in
  0) ;;
  1) [[ $worst -eq 2 ]] || worst=1 ;;
  *) worst=2 ;;
  esac
done
case $worst in
0) echo "vuln: PASS" ;;
1) echo "vuln: FAIL" ;;
*) echo "vuln: DID NOT RUN" ;;
esac
exit "$worst"
