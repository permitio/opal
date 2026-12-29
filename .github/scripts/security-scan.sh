#!/usr/bin/env bash
# security-scan.sh --trufflehog run|skip runs the scheduled security scan and leaves its results
# for the Slack messages. The security-scan job in .github/workflows/security.yml runs it with
# --trufflehog run twice a week and on a manual run, so TruffleHog checks the history's
# credentials with their providers on every run, and then posts the results. --trufflehog skip is
# for a local run that should not reach the providers. It runs the same way on any clone with the
# full history. It needs the network, jq, gh, curl and python3 at Python 3.14 (vuln.sh runs
# package_ranges.py), and reads these variables:
#
#   GITHUB_REPOSITORY               owner/name of the repository whose Dependabot alerts it
#                                   reads; required
#   DEPENDABOT_ALERTS_TOKEN         a token that can read the repository's Dependabot alerts
#                                   and its releases (security.yml passes the job's
#                                   GITHUB_TOKEN: vulnerability-alerts: read allows it the alerts,
#                                   and contents: read the releases); without it the alerts
#                                   source is skipped, and the message says so, the images are
#                                   scanned at latest only, and the cedar-agent lock is the one
#                                   this checkout's docker/cedar-agent/source.toml names
#   GITLEAKS_HISTORY_ACCEPT_SHA256  the sha256 digests of the accepted history findings' gitleaks
#                                   fingerprints, one per line
#   RESULTS_DIR                     the directory for the results, which it creates; without it
#                                   they stay in the temporary directory of the work files
#   GITHUB_OUTPUT, which CI sets: the file for the outputs; without it they are in the file
#   outputs of the results
#
# It reads each secret, unsets it, and passes it to the one command that needs it: the token to
# gh and the digests to its own comparison. No scanner gets any of them.
#
# Each source below is one scan of the report, with a result of its own: 0 when it completed and
# found nothing, 1 when it completed with findings, 2 when it did not complete, and 3 when it was
# skipped because a secret it needs is not set.
#
#   floor              trivy.sh report on the lowest versions the published packages' ranges
#                      admit (vuln.sh --prepare resolves them)
#   ceiling            the same on the newest versions they admit
#   pypi-latest        the same on the latest opal-client and opal-server releases on PyPI, as
#                      pip resolves them for an application on the Python they require (3.14)
#   image-opal-server  trivy.sh report on permitio/opal-server:latest, the latest GA image, and,
#                      when the newest release is a pre-release, which latest does not name, on
#                      its image too, for linux/amd64 and linux/arm64; a pre-release whose image
#                      Docker Hub does not have yet (its release run has not published it) is
#                      left out, and the source's state says so
#   image-opal-client  the same on permitio/opal-client
#   image-opal-client-standalone  the same on permitio/opal-client-standalone
#   image-opal-client-cedar       the same on permitio/opal-client-cedar
#   cedar-agent-crates trivy.sh report on the Cargo.lock that the cedar-agent binary of
#                      permitio/opal-client-cedar:latest was built from, which had no crate list
#                      inside it before 0.3.0. The docker/cedar-agent/source.toml of the latest
#                      GA release, whose images latest names, read at that release's tag in the
#                      clone, names the binary's tag and commit; git ls-remote checks that the tag
#                      points to that commit, and the lock is fetched at that commit from
#                      raw.githubusercontent.com, as image_gate.py fetches it. A pre-release's
#                      binary, cedar-agent 0.3.0 or later, carries its crate list, which the image
#                      scan reads
#   dependabot-alerts  the open Dependabot alerts, read with gh api and DEPENDABOT_ALERTS_TOKEN;
#                      the log prints their count only, and the Slack message lists them
#   history-secrets    gitleaks over the full history of a bare mirror of the repository
#   verified-secrets   with --trufflehog run only: TruffleHog --results=verified over the mirror
#
# The history scan gives gitleaks .gitleaks.toml by path and runs it from an empty directory with
# an empty ignore file, without any GITLEAKS_ variable or git configuration of the user or the
# system, with --redact and --text. Its log prints counts only: "history: N findings, M accepted,
# K new". A finding is accepted when the sha256 of its fingerprint is in
# GITLEAKS_HISTORY_ACCEPT_SHA256; the new ones are listed in Slack only. Every accepted digest must
# match a finding: one that matches none makes the source exit 2, since the scan may have missed
# part of the history. Without the variable, every finding is new, and the source's state says so.
# TruffleHog's output and log are never printed: a verified secret is counted in the log and
# listed, redacted, in Slack only. TruffleHog's log must count a scan that read something and
# verified as many secrets as it printed, or the source exits 2. A value that a scanner or GitHub
# reports is cut to fit the message, so that no finding is lost.
#
# scan-facts.sh turns the sources' results into the files and the outputs that the job's Slack
# messages read. The output code is 2 when a source did not complete, 1 when TruffleHog verified a
# secret, and 0 otherwise. The script ends with 0 all the same, so that the job posts the messages
# first and then ends with that code. Everything is printed with workflow commands stopped. The
# work files stay in a temporary directory under RUNNER_TEMP (or TMPDIR), which the runner or the
# system clears.
#
# security-scan.sh --history-digests <file> runs only the history scan, on a local clone, and
# writes the sha256 digest of each finding's fingerprint to the file, one per line, for the
# maintainer who sets GITLEAKS_HISTORY_ACCEPT_SHA256; it prints each digest with its finding. It
# refuses to run in GitHub Actions, whose log is public, and to write the file inside the
# repository, where it could be committed.
#
# Exit codes: 0 when the results were written, whatever they are; 2 when the arguments are wrong,
# jq, gh, curl or python3 is missing, GITHUB_REPOSITORY is not owner/name, the results directory
# exists or cannot be made, or the results cannot be written.
# shellcheck disable=SC2329 # run_source runs each source's function by name.
set -euo pipefail

token=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
echo "::stop-commands::$token"
trap 'echo "::$token::"' EXIT

fail() {
  echo "security-scan: $*"
  echo "security-scan: DID NOT RUN"
  exit 2
}

usage="usage: security-scan.sh --trufflehog run|skip | --history-digests <file>"
trufflehog=''
digests_file=''
if [[ $# -eq 2 && $1 == --trufflehog && ($2 == run || $2 == skip) ]]; then
  trufflehog=$2
elif [[ $# -eq 2 && $1 == --history-digests && -n $2 ]]; then
  [[ ${GITHUB_ACTIONS:-} != true ]] || fail "--history-digests prints where each finding is," \
    "and the log of GitHub Actions is public; run it on your own clone"
  digests_file=$2
  [[ $digests_file == /* ]] || digests_file=$PWD/$digests_file
else
  fail "$usage"
fi
for tool in jq gh curl python3; do
  command -v "$tool" >/dev/null 2>&1 || fail "$tool is not installed"
done
root=$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
if [[ -n $digests_file ]]; then
  # The digests belong in the secret only: a file in the clone could be committed.
  digests_dir=$(CDPATH='' cd -- "$(dirname -- "$digests_file")" && pwd -P) ||
    fail "the directory of $digests_file does not exist"
  physical_root=$(cd -- "$root" && pwd -P) || fail "reading the path of $root failed"
  [[ $digests_dir != "$physical_root" && $digests_dir != "$physical_root"/* ]] ||
    fail "$digests_file is inside the repository; write the digests to a file outside the clone"
fi
cd -- "$root"

alerts_token=${DEPENDABOT_ALERTS_TOKEN:-}
accept_list=${GITLEAKS_HISTORY_ACCEPT_SHA256:-}
unset DEPENDABOT_ALERTS_TOKEN GH_TOKEN GITHUB_TOKEN
for var in $(compgen -e); do
  [[ $var != GITLEAKS_* && $var != TRUFFLEHOG_* ]] || unset "$var"
done
repo=${GITHUB_REPOSITORY:-}
repo_re='^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$'
if [[ -z $digests_file ]]; then
  [[ $repo =~ $repo_re ]] || fail "GITHUB_REPOSITORY \"$repo\" is not owner/name; set it to" \
    "the repository whose alerts to read, as CI does"
fi

work=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/security-scan.XXXXXX") ||
  fail "creating a temporary directory failed"
results=${RESULTS_DIR:-$work/results}
mkdir -- "$results" "$work/empty" || fail "creating the results directory $results failed"

# lock_version <name> prints the version .github/binaries.lock pins for name, read the way
# fetch-tool.sh reads it.
lock_version() {
  awk -v entry="[$1]" '/^\[/ { found = ($0 == entry); next }
    found && /^version[[:space:]]*=/ {
      sub(/^version[[:space:]]*=[[:space:]]*/, ""); sub(/[[:space:]]+$/, ""); print; exit
    }' .github/binaries.lock
}

# install_tool <name> <version flag> <prefix> installs bin/<name> with fetch-tool.sh and checks
# that <name> <version flag> prints <prefix> and the version the lock pins.
install_tool() {
  local name=$1 want have
  want=$(lock_version "$name") || return 1
  if [[ -z $want ]]; then
    echo "security-scan: .github/binaries.lock has no version for $name"
    return 1
  fi
  .github/scripts/fetch-tool.sh "$name" >/dev/null || {
    echo "security-scan: installing $name with .github/scripts/fetch-tool.sh failed"
    return 1
  }
  have=$("bin/$name" "$2" 2>&1) || have=''
  if [[ $have != "$3$want" ]]; then
    echo "security-scan: bin/$name reports \"$have\", want version $want from" \
      ".github/binaries.lock"
    return 1
  fi
}

# run_source <name> <command>... runs a source's command, which prints its output and returns
# the source's exit code, and records both for scan-facts.sh. A function that run_source runs checks
# each command it runs, since errexit does not stop it.
run_source() {
  local name=$1 code=0
  shift
  echo "security-scan: $name"
  "$@" >"$results/$name.out" 2>&1 || code=$?
  cat -- "$results/$name.out"
  echo "$code" >"$results/$name.exit"
}

# not_prepared prints that vuln.sh --prepare failed, and returns 2.
not_prepared() {
  echo "security-scan: vuln.sh --prepare failed, so this tree was not scanned"
  return 2
}

# scan_target <name> <trivy.sh target> runs trivy.sh report on the target, writes its findings to
# the source's findings file, and returns 2 when the scan did not complete, otherwise 1 when it
# found something, and 0.
scan_target() {
  local name=$1 code=0
  .github/scripts/trivy.sh report "$2" "$results/$name.findings" || code=$?
  if [[ $code -ne 0 ]]; then
    return 2
  fi
  if [[ ! -f $results/$name.findings ]]; then
    echo "security-scan: trivy.sh wrote no findings file"
    return 2
  fi
  [[ ! -s $results/$name.findings ]] || return 1
}

# scan_tree <name> <requirements file> scans one resolved tree.
scan_tree() {
  local pins code=0
  pins=$(grep -cE '^[A-Za-z0-9].*==' "$2") || pins=0
  echo "$pins pinned packages" >"$results/$1.state"
  scan_target "$1" "$2" || code=$?
  return "$code"
}

# scan_pypi resolves the latest opal-client and opal-server releases as an application on the
# packages' Python (3.14) does, and scans the result. On an older Python, uv would pass over a
# release that requires 3.14 and resolve the one before it.
scan_pypi() {
  local dir=$work/pypi versions code=0
  mkdir -- "$dir" || return 2
  printf 'opal-client\nopal-server\n' >"$dir/requirements.in" || return 2
  bin/uv pip compile --no-config --no-header --quiet --index-url https://pypi.org/simple \
    --python-version 3.14 --python-platform x86_64-manylinux_2_28 "$dir/requirements.in" \
    -o "$dir/requirements.txt" || {
    echo "security-scan: uv could not resolve opal-client and opal-server from PyPI"
    return 2
  }
  versions=$(grep -E '^opal-(client|server)==' "$dir/requirements.txt" | sort | paste -sd ' ' -) ||
    return 2
  echo "security-scan: PyPI resolves $versions"
  echo "$versions" >"$results/pypi-latest.state"
  scan_target pypi-latest "$dir/requirements.txt" || code=$?
  return "$code"
}

# newest_prerelease prints the tag of the repository's newest release when it is a pre-release,
# and nothing when it is a GA release, whose images latest names. gh reads the releases with
# DEPENDABOT_ALERTS_TOKEN.
newest_prerelease() {
  GH_TOKEN=$alerts_token gh api "repos/$repo/releases?per_page=10" \
    --jq '[.[] | select(.draft | not)][0] | select(.prerelease == true) | .tag_name'
}

# latest_release prints the tag of the repository's latest GA release, whose images latest names,
# as rebuild_images.yml reads it. gh reads it with DEPENDABOT_ALERTS_TOKEN.
latest_release() {
  GH_TOKEN=$alerts_token gh api "repos/$repo/releases/latest" --jq .tag_name
}

# on_docker_hub <repository> <tag> asks Docker Hub whether the repository, such as
# permitio/opal-server, has the tag. It returns 0 when it has, 1 when Docker Hub answers 404, and
# 2 when it gives no answer or another one.
on_docker_hub() {
  local status
  status=$(curl --disable --silent --show-error --proto '=https' --tlsv1.2 --max-time 30 \
    --retry 2 --output /dev/null --write-out '%{http_code}' \
    "https://hub.docker.com/v2/namespaces/${1%%/*}/repositories/${1#*/}/tags/$2") || return 2
  case $status in
  200) return 0 ;;
  404) return 1 ;;
  *) return 2 ;;
  esac
}

# scan_image <name> <repository> scans the repository's latest image, and the image of the newest
# release when that is a pre-release that Docker Hub has, each for linux/amd64 and linux/arm64, and
# merges the results into the source's findings: a line that more than one scan reports is listed
# once. When Docker Hub does not say whether it has the pre-release, it is scanned all the same, so
# that a pull that fails leaves the source incomplete. A scan that did not complete still leaves the
# findings the others reported, and the source returns 2, as it does when the releases could not be
# read.
scan_image() {
  local name=$1 refs=("$2:latest") index ref scan platform code incomplete=0 found=() note=''
  if [[ -n $prerelease ]]; then
    code=0
    on_docker_hub "$2" "$prerelease" || code=$?
    if ((code == 1)); then
      echo "security-scan: Docker Hub has no $2:$prerelease yet, so only latest is scanned"
      note=" (the newest release, the pre-release $prerelease, has no image yet)"
    else
      ((code == 0)) || echo "security-scan: Docker Hub did not say whether it has" \
        "$2:$prerelease, so it is scanned"
      refs+=("$2:$prerelease")
    fi
  fi
  echo "${refs[0]}${refs[1]:+ and ${refs[1]}} for linux/amd64 and linux/arm64$note" \
    >"$results/$name.state"
  for index in "${!refs[@]}"; do
    ref=${refs[index]}
    scan=$name
    ((index == 0)) || scan=$name-prerelease
    for platform in image image-arm64; do
      code=0
      scan_target "$scan${platform#image}" "$platform:$ref" || code=$?
      [[ $code -ne 2 ]] || incomplete=1
      [[ ! -f $results/$scan${platform#image}.findings ]] ||
        found+=("$results/$scan${platform#image}.findings")
    done
  done
  if ((${#found[@]} > 0)); then
    sort -u -- "${found[@]}" >"$work/$name.merged" || return 2
    mv -- "$work/$name.merged" "$results/$name.findings" || return 2
  fi
  if [[ -n $prerelease_error ]]; then
    echo "security-scan: $prerelease_error"
    incomplete=1
  fi
  ((incomplete == 0)) || return 2
  [[ ! -s $results/$name.findings ]] || return 1
}

# cedar_value <key> <file> prints the value of the key = "value" line of a
# docker/cedar-agent/source.toml, which image_gate.py reads with tomllib.
cedar_value() {
  awk -v key="$1" -F '"' '$1 ~ "^" key "[[:space:]]*=[[:space:]]*$" { print $2; exit }' "$2"
}

# tag_commit <tag> prints the commit that cedar-agent's tag points to on GitHub: for an annotated
# tag, the commit it peels to; nothing when there is no such tag. git reads no configuration.
tag_commit() {
  local ref=refs/tags/$1 listed
  listed=$(GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0 \
    git ls-remote -- https://github.com/permitio/cedar-agent "$ref" "$ref^{}") || return 1
  awk -v ref="$ref" '$2 == ref { tagged = $1 } $2 == ref "^{}" { peeled = $1 }
    END { print (peeled != "" ? peeled : tagged) }' <<<"$listed"
}

# scan_cedar fetches the Cargo.lock of the cedar-agent release that cedar_file names (the latest
# GA release's source.toml, or this checkout's without the token), at its commit once git
# ls-remote shows it is the tag's, and scans it.
scan_cedar() {
  local name=cedar-agent-crates source=$cedar_source tag commit tagged url code=0
  local lock=$work/cedar-agent/Cargo.lock
  if [[ -n $cedar_error ]]; then
    echo "security-scan: $cedar_error"
    return 2
  fi
  if ! tag=$(cedar_value tag "$cedar_file") || ! commit=$(cedar_value commit "$cedar_file"); then
    echo "security-scan: $source cannot be read"
    return 2
  fi
  if [[ -z $tag ]]; then
    echo "security-scan: $source names no tag, the cedar-agent tag docker/Dockerfile pins"
    return 2
  fi
  if [[ ! $commit =~ ^[0-9a-f]{40}$ ]]; then
    echo "security-scan: $source names no commit, the full commit id of the tag $tag"
    return 2
  fi
  echo "cedar-agent $tag crates" >"$results/$name.state"
  if ! tagged=$(tag_commit "$tag"); then
    echo "security-scan: git ls-remote could not read cedar-agent's tag $tag"
    return 2
  fi
  if [[ -z $tagged ]]; then
    echo "security-scan: cedar-agent has no tag $tag"
    return 2
  fi
  if [[ $tagged != "$commit" ]]; then
    echo "security-scan: $source names commit $commit, but cedar-agent's tag $tag is $tagged," \
      "so its Cargo.lock may not be the one the binary was built from"
    return 2
  fi
  url=https://raw.githubusercontent.com/permitio/cedar-agent/$commit/Cargo.lock
  mkdir -- "$work/cedar-agent" || return 2
  if ! curl --disable --fail --silent --show-error --proto '=https' --tlsv1.2 --max-time 300 \
    --retry 3 --output "$lock" "$url"; then
    echo "security-scan: fetching $url failed"
    return 2
  fi
  scan_target "$name" "cargo-lock:$lock" || code=$?
  return "$code"
}

# fit is the jq that keeps a value from outside within what the message shows, so that a long or
# odd value never breaks it, and a finding is never lost: clip($n) turns each control character
# into a space and cuts the value to at most $n bytes, the last three of them "..."; link drops a
# URL that is not a plain https link or is longer than 300 bytes.
# shellcheck disable=SC2016 # $n is a jq variable
fit='def clip($n): gsub("\\p{Cc}"; " ") | if utf8bytelength <= $n then .
    else .[0:$n] | until(utf8bytelength <= $n - 3; .[0:-1]) + "..." end;
  def link: if test("^https://[^\\s<>|()\\[\\]\"]+$") and utf8bytelength <= 300 then .
    else "" end;'

# scan_alerts reads the open Dependabot alerts, and returns the source's exit code. The alerts
# are private findings: the log prints their count only.
scan_alerts() {
  local name=dependabot-alerts count
  if [[ -z $alerts_token ]]; then
    echo "security-scan: DEPENDABOT_ALERTS_TOKEN is not set, so the open Dependabot alerts" \
      "were not read"
    echo "no Dependabot alerts token: DEPENDABOT_ALERTS_TOKEN is not set" >"$results/$name.state"
    return 3
  fi
  if ! GH_TOKEN=$alerts_token gh api --paginate \
    "repos/$repo/dependabot/alerts?state=open&per_page=100" >"$work/alerts.json"; then
    echo "security-scan: gh api could not read the open Dependabot alerts of $repo"
    return 2
  fi
  if ! jq -se 'all(.[]; type == "array" and all(.[]; type == "object")) and length > 0' \
    "$work/alerts.json" >/dev/null 2>&1; then
    echo "security-scan: gh api returned something other than lists of alerts"
    return 2
  fi
  jq -sc "$fit"'add | .[] | .security_advisory as $advisory | {id: $advisory.ghsa_id,
    package: (.security_vulnerability.package.name | clip(200)),
    ecosystem: (.security_vulnerability.package.ecosystem // "" | clip(40)),
    version: (.security_vulnerability.vulnerable_version_range // "" | clip(200)),
    severity: ($advisory.severity // ""),
    title: ($advisory.summary // "" | clip(200)),
    score: ([$advisory.cvss_severities.cvss_v4.score, $advisory.cvss_severities.cvss_v3.score,
      $advisory.cvss.score] | map(select(type == "number" and . > 0)) | .[0]),
    aliases: [$advisory.cve_id // empty | strings | clip(80)],
    fix: (.security_vulnerability.first_patched_version.identifier // "" | clip(200)),
    url: ("https://github.com/advisories/" + $advisory.ghsa_id | link)}' \
    "$work/alerts.json" >"$results/$name.findings" ||
    {
      echo "security-scan: the alerts do not have the fields of a Dependabot alert"
      return 2
    }
  count=$(wc -l <"$results/$name.findings" | tr -d ' ')
  echo "security-scan: $repo has $count open Dependabot alerts"
  echo "$count open alerts" >"$results/$name.state"
  [[ $count -eq 0 ]] || return 1
}

# sha256 prints the sha256 of its standard input in lowercase hex.
sha256() {
  local sum
  if command -v sha256sum >/dev/null 2>&1; then
    sum=$(sha256sum)
  else
    sum=$(shasum -a 256)
  fi
  echo "${sum%% *}"
}

# mirror makes a bare mirror of the repository's every ref in $work/mirror.git, once.
mirror() {
  local shallow
  [[ ! -d $work/mirror.git ]] || return 0
  shallow=$(git rev-parse --is-shallow-repository) || return 1
  if [[ $shallow != false ]]; then
    echo "security-scan: the repository is a shallow clone, which lacks part of the history." \
      "Clone the full history (fetch-depth: 0)"
    return 1
  fi
  GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git clone --quiet --mirror --no-local \
    -- "$root" "$work/mirror.git" || return 1
}

# scan_history runs gitleaks over the mirror's full history. It leaves the findings in
# $work/history.json and the digest of each finding's fingerprint, in order, in
# $work/history.digests, prints counts only, and returns 0, or 2 when the scan did not complete.
scan_history() {
  local want code=0 commits findings esc plain
  install_tool gitleaks version '' || return 2
  mirror || return 2
  commits=$(git -C "$work/mirror.git" rev-list --all --count) || return 2
  if [[ $commits -eq 0 ]]; then
    echo "security-scan: the mirror holds no commit, so there is no history to scan"
    return 2
  fi
  : >"$work/ignore" || return 2
  want=$(lock_version gitleaks)
  (cd -- "$work/empty" && GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 \
    "$root/bin/gitleaks" git --no-banner --redact --exit-code 0 \
    --config "$root/.gitleaks.toml" --gitleaks-ignore-path "$work/ignore" \
    --ignore-gitleaks-allow --report-format json --report-path "$work/history.json" \
    "--log-opts=--full-history --all --text" "$work/mirror.git") >"$work/gitleaks.log" 2>&1 ||
    code=$?
  # The log without the colors gitleaks gives it, which the Slack message would show as text.
  esc=$'\033'
  plain=$(sed "s/$esc\\[[0-9;]*m//g" "$work/gitleaks.log") || return 2
  if [[ -n $plain ]]; then
    printf '%s\n' "$plain"
  fi
  if [[ $code -ne 0 ]]; then
    echo "security-scan: gitleaks exited $code"
    return 2
  fi
  if grep -Eq '^[^ ]+ (ERR|FTL) ' <<<"$plain"; then
    echo "security-scan: gitleaks logged an error, so it may not have scanned every commit"
    return 2
  fi
  findings=$(jq -e 'if type == "array" and all(.[]; type == "object" and
    (.Fingerprint | type == "string" and . != "")) then length else error("not findings") end' \
    "$work/history.json" 2>/dev/null) || {
    echo "security-scan: gitleaks wrote no report, or one that is not a JSON list of findings"
    return 2
  }
  : >"$work/history.digests"
  jq -r '.[].Fingerprint' "$work/history.json" | while IFS= read -r fingerprint; do
    printf '%s' "$fingerprint" | sha256 >>"$work/history.digests"
  done
  if [[ $(wc -l <"$work/history.digests" | tr -d ' ') -ne $findings ]]; then
    echo "security-scan: the gitleaks report has a fingerprint that is not one line"
    return 2
  fi
  echo "security-scan: gitleaks $want scanned $commits commits of every ref"
}

# check_history compares the history's findings with the accepted digests, and returns the
# source's exit code.
check_history() {
  local name=history-secrets total accepted=0 unmatched new_list='' index=0 digest note='' state
  scan_history || return 2
  printf '%s\n' "$accept_list" | tr -d ' \t\r' | sed '/^$/d' >"$work/accepted" || return 2
  if grep -Evq '^[0-9a-f]{64}$' "$work/accepted"; then
    echo "security-scan: GITLEAKS_HISTORY_ACCEPT_SHA256 holds a line that is not a sha256" \
      "digest in lowercase hex"
    return 2
  fi
  if [[ -n $(sort "$work/accepted" | uniq -d) ]]; then
    echo "security-scan: GITLEAKS_HISTORY_ACCEPT_SHA256 lists a digest twice"
    return 2
  fi
  if [[ ! -s $work/accepted ]]; then
    note=" (GITLEAKS_HISTORY_ACCEPT_SHA256 is not set, so every finding is new)"
  fi
  : >"$work/matched"
  while IFS= read -r digest; do
    if grep -qxF "$digest" "$work/accepted"; then
      accepted=$((accepted + 1))
      echo "$digest" >>"$work/matched"
    else
      new_list+="${new_list:+,}$index"
    fi
    index=$((index + 1))
  done <"$work/history.digests"
  total=$index
  # grep exits 1 when every accepted digest matched a finding.
  unmatched=$(grep -cvxFf "$work/matched" "$work/accepted") || [[ $? -eq 1 ]] || {
    echo "security-scan: grep could not compare the accepted digests with the findings"
    return 2
  }
  if [[ ! -s $work/matched ]]; then
    unmatched=$(wc -l <"$work/accepted" | tr -d ' ')
  fi
  state="history: $total findings, $accepted accepted, $((total - accepted)) new$note"
  echo "$state"
  echo "$state" >"$results/$name.state"
  if [[ $unmatched -gt 0 ]]; then
    echo "security-scan: $unmatched accepted digests in GITLEAKS_HISTORY_ACCEPT_SHA256 match" \
      "no finding: the scan may have missed part of the history, or the list is out of date"
    return 2
  fi
  jq -c --argjson new "[$new_list]" "$fit"'. as $all | $new[] | $all[.] | {id: .RuleID,
    package: ("\(.File):\(.StartLine)" | clip(200)), version: (.Commit // "" | .[0:12]),
    fix: "revoke the secret, then add the sha256 of its fingerprint to the accepted digests"}' \
    "$work/history.json" >"$results/$name.findings" || return 2
  [[ $total -eq $accepted ]] || return 1
}

# trufflehog_error prints the error TruffleHog logged when its scan could not run, or says that it
# logged none. The log can hold the secrets it found, so only that one error is printed, with the
# work directory shown as <work>, every URL as <url> and every run of 16 or more characters that
# could be part of a secret as <redacted>.
trufflehog_error() {
  local error
  # shellcheck disable=SC2016 # jq variables
  error=$(jq -nrR --arg work "$work" "$fit"'[inputs | fromjson? | objects
    | select(.msg == "error running scan") | .error | strings] | first // empty
    | split($work) | join("<work>") | gsub("[A-Za-z][A-Za-z0-9+.-]*://[^ ]*"; "<url>")
    | gsub("[A-Za-z0-9_+=/-]{16,}"; "<redacted>") | clip(300)' "$work/trufflehog.log" \
    2>/dev/null) || error=''
  echo "${error:-it logged no scan error; its log may hold secrets, so run it on your own clone}"
}

# check_verified runs TruffleHog over the mirror with --results=verified, and returns the
# source's exit code. Its output and its log may hold the secrets it found, so neither is
# printed. The log ends with the count of what it scanned, which must show that it read
# something and verified as many secrets as it printed. The mirror is a bare repository, which
# TruffleHog reads only with --bare.
check_verified() {
  local name=verified-secrets code=0 verified scanned
  install_tool trufflehog --version 'trufflehog ' || return 2
  mirror || return 2
  (cd -- "$work/empty" && GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 \
    "$root/bin/trufflehog" git "file://$work/mirror.git" --bare --results=verified --json \
    --no-update --no-ignore-tag --fail-on-scan-errors) >"$work/trufflehog.json" \
    2>"$work/trufflehog.log" || code=$?
  if [[ $code -ne 0 ]]; then
    echo "security-scan: trufflehog exited $code: $(trufflehog_error)"
    return 2
  fi
  verified=$(jq -se 'if all(.[]; type == "object") then map(select(.Verified == true)) | length
    else error("not results") end' "$work/trufflehog.json" 2>/dev/null) || {
    echo "security-scan: TruffleHog's output is not JSON results"
    return 2
  }
  scanned=$(jq -nR --argjson verified "$verified" '[inputs | fromjson? | objects
    | select(.msg == "finished scanning")] | last
    | (.chunks | type) == "number" and .chunks > 0 and .verified_secrets == $verified' \
    "$work/trufflehog.log" 2>/dev/null) || scanned=false
  if [[ $scanned != true ]]; then
    echo "security-scan: TruffleHog's log does not count a scan that read something and" \
      "verified the $verified secrets it printed, so it may not have scanned the history"
    return 2
  fi
  jq -sc "$fit"'.[] | select(.Verified == true) | .SourceMetadata.Data.Git as $git | {
    id: (.DetectorName // "unknown"),
    package: ("\($git.file // ""):\($git.line // 0)" | clip(200)),
    version: ($git.commit // "" | .[0:12]), severity: "critical",
    fix: ("revoke it now: TruffleHog verified that it works ("
      + (.Redacted // "" | clip(80)) + ")")}' \
    "$work/trufflehog.json" >"$results/$name.findings" || return 2
  echo "security-scan: TruffleHog verified secrets: $verified"
  echo "TruffleHog verified secrets: $verified" >"$results/$name.state"
  [[ $verified -eq 0 ]] || return 1
}

if [[ -n $digests_file ]]; then
  code=0
  scan_history || code=$?
  [[ $code -eq 0 ]] || fail "the history scan did not complete"
  cp -- "$work/history.digests" "$digests_file" || fail "writing $digests_file failed"
  jq -r '.[] | "\(.RuleID) \(.File):\(.StartLine) commit \(.Commit // "" | .[0:12])"' \
    "$work/history.json" | paste -d ' ' "$work/history.digests" -
  echo "security-scan: wrote the digests of $(wc -l <"$digests_file" | tr -d ' ') findings to" \
    "$digests_file"
  exit 0
fi

# The images of the newest release are scanned as well when it is a pre-release, which latest
# does not name. A release tag starts with a digit, and an image tag has no other characters than
# these.
prerelease='' prerelease_error=''
if [[ -z $alerts_token ]]; then
  echo "security-scan: DEPENDABOT_ALERTS_TOKEN is not set, so the releases were not read: the" \
    "images are scanned at latest only, and the cedar-agent lock is the one this checkout's" \
    "docker/cedar-agent/source.toml names"
elif ! prerelease=$(newest_prerelease); then
  prerelease=''
  prerelease_error="gh api could not read the releases of $repo, so the images of a newer"
  prerelease_error+=" pre-release were not scanned"
elif [[ -n $prerelease && ! $prerelease =~ ^[0-9][A-Za-z0-9._-]{0,127}$ ]]; then
  prerelease_error="the newest release's tag \"${prerelease:0:60}\" is not an image tag, so"
  prerelease_error+=" its images were not scanned"
  prerelease=''
elif [[ -n $prerelease ]]; then
  echo "security-scan: the newest release, $prerelease, is a pre-release: its images are" \
    "scanned too"
fi

# The cedar-agent lock is the one of the binary in the Cedar image that latest names: the latest
# GA release's docker/cedar-agent/source.toml, read from its tag in this clone. Without the token,
# it is this checkout's.
cedar_source=docker/cedar-agent/source.toml cedar_file=docker/cedar-agent/source.toml
cedar_error='' latest=''
if [[ -n $alerts_token ]]; then
  if ! latest=$(latest_release); then
    cedar_error="gh api could not read the latest release of $repo, so the cedar-agent lock of"
    cedar_error+=" its Cedar image is not known"
  elif [[ ! $latest =~ ^[0-9][A-Za-z0-9._-]{0,127}$ ]]; then
    cedar_error="the latest release's tag \"${latest:0:60}\" is not a release tag, so the"
    cedar_error+=" cedar-agent lock of its Cedar image is not known"
  else
    cedar_source+=" at $latest"
    cedar_file=$work/cedar-source.toml
    if git cat-file blob "refs/tags/$latest:docker/cedar-agent/source.toml" \
      >"$cedar_file" 2>/dev/null; then
      echo "security-scan: the latest GA release is $latest: the cedar-agent lock is the one" \
        "its docker/cedar-agent/source.toml names"
    else
      cedar_error="this clone has no $cedar_source; fetch the release tags"
    fi
  fi
fi

echo "security-scan: preparing uv, Trivy and the trees with vuln.sh"
if .github/scripts/vuln.sh --prepare "$work/trees"; then
  run_source floor scan_tree floor "$work/trees/floor/requirements.txt"
  run_source ceiling scan_tree ceiling "$work/trees/ceiling/requirements.txt"
  run_source pypi-latest scan_pypi
  run_source image-opal-server scan_image image-opal-server permitio/opal-server
  run_source image-opal-client scan_image image-opal-client permitio/opal-client
  run_source image-opal-client-standalone scan_image image-opal-client-standalone \
    permitio/opal-client-standalone
  run_source image-opal-client-cedar scan_image image-opal-client-cedar \
    permitio/opal-client-cedar
  run_source cedar-agent-crates scan_cedar
else
  for name in floor ceiling pypi-latest image-opal-server image-opal-client \
    image-opal-client-standalone image-opal-client-cedar cedar-agent-crates; do
    run_source "$name" not_prepared
  done
fi
run_source dependabot-alerts scan_alerts
run_source history-secrets check_history
names=(image-opal-server image-opal-client image-opal-client-standalone image-opal-client-cedar
  cedar-agent-crates pypi-latest floor ceiling
  dependabot-alerts history-secrets)
if [[ $trufflehog == run ]]; then
  run_source verified-secrets check_verified
  names+=(verified-secrets)
fi

# The output code: 2 when a source did not complete, otherwise 1 when TruffleHog verified a secret.
code=0
incomplete=()
for name in "${names[@]}"; do
  source_code=$(cat -- "$results/$name.exit")
  if [[ $source_code == 2 ]]; then
    code=2
    incomplete+=("$name")
  elif [[ $name == verified-secrets && $source_code == 1 && $code -eq 0 ]]; then
    code=1
  fi
done

export GITHUB_OUTPUT=${GITHUB_OUTPUT:-$results/outputs}
.github/scripts/scan-facts.sh "$results" "${names[@]}" ||
  fail "scan-facts.sh could not write what the Slack messages read"
echo "code=$code" >>"$GITHUB_OUTPUT" || fail "writing the output code failed"
echo "security-scan: the results are in $results"
case $code in
0) echo "security-scan: every source completed or was skipped, and no secret was verified" ;;
1) echo "security-scan: TruffleHog verified a secret" ;;
2) echo "security-scan: DID NOT COMPLETE: ${incomplete[*]}" ;;
esac
