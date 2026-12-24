#!/usr/bin/env bash
# digest-facts.sh <output dir> reads what the weekly security digest is about, and writes a file
# for each part of the Slack message, which the digest job in .github/workflows/security.yml posts
# every week, also when nothing needs attention. The part's options in the job decide what needs
# attention. The script runs the same way on any clone. It needs the network, gh, curl, jq and
# python3 at Python 3.14, the Python the workflow scripts, image_gate.py among them, are written
# for, and reads:
#
#   GITHUB_REPOSITORY  owner/name of the repository; required
#   GH_TOKEN           the token gh reads the pull requests, the runs, the releases and the code
#                      owners file's errors with; the script unsets it and gives it to gh only
#   DIGEST_NOW         the time of the digest, in seconds since 1970-01-01 UTC, instead of the
#                      clock's, for tests
#
# It creates the output directory, so that no file of an earlier run can stay in it, and writes:
#
#   pulls.json      every open pull request of dependabot[bot] with the time it was opened
#   last-scan.json  the newest security-scan job of security.yml that ended on master, among the
#                   30 newest scheduled runs and the 30 newest manual runs, or an empty list
#   binaries.json   for each entry of .github/binaries.lock, the newest stable release of its
#                   GitHub project. A newer one published at least 7 days (168 hours) ago can be
#                   adopted. When GitHub refuses the token for a project (HTTP 403), as an
#                   organization with an IP allow list does, curl reads its public releases again
#                   without the token. A project whose releases still cannot be read, or whose url
#                   is not a GitHub release, is a tool to check by hand
#   waivers.json    each waiver of .github/image-waivers.toml with its last day and its reason.
#                   image_gate.py --list-waivers reads the file, so a file that the image gate
#                   refuses cannot be read here either
#   owners.json     each error GitHub finds in the code owners file of the default branch, such as
#                   an owner without write access, with its line. Errors that cannot be read count
#                   as one error, which says so
#
# A source that cannot be read leaves no file, so its part of the message says that it has no
# result, and the log says why. Everything is printed with workflow commands stopped. The work
# files stay in a temporary directory under RUNNER_TEMP (or TMPDIR), which the runner or the
# system clears.
#
# Exit codes: 0, also when a source could not be read; 2 when the script did not run: the arguments
# are wrong, jq, gh, curl or python3 is missing, GITHUB_REPOSITORY is not owner/name, DIGEST_NOW is
# not a number, or the output directory exists or cannot be made.
# shellcheck disable=SC2329 # save runs each source's function by name.
set -euo pipefail

token=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
echo "::stop-commands::$token"
trap 'echo "::$token::"' EXIT

fail() {
  echo "digest: $*"
  echo "digest: DID NOT RUN"
  exit 2
}

[[ $# -eq 1 && -n $1 ]] || fail "usage: digest-facts.sh <output dir>"
for tool in jq gh curl python3; do
  command -v "$tool" >/dev/null 2>&1 || fail "$tool is not installed"
done
gh_token=${GH_TOKEN:-}
unset GH_TOKEN GITHUB_TOKEN
repo=${GITHUB_REPOSITORY:-}
repo_re='^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$'
[[ $repo =~ $repo_re ]] || fail "GITHUB_REPOSITORY \"$repo\" is not owner/name; set it to the" \
  "repository to report on, as CI does"
now=${DIGEST_NOW:-$(date -u +%s)}
[[ $now =~ ^[0-9]+$ ]] || fail "DIGEST_NOW \"$now\" is not a number of seconds"

mkdir -- "$1" || fail "creating the output directory $1 failed"
out=$(CDPATH='' cd -- "$1" && pwd)
work=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/digest.XXXXXX") ||
  fail "creating a temporary directory failed"
root=$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
cd -- "$root"
problems=0

# api runs gh api with the token.
api() {
  GH_TOKEN=$gh_token gh api "$@"
}

# save <name> <title> <function> keeps what the function prints as <name>.json. The function
# returns 0, or 2 when it could not read its source, and writes any line for the run's log to file
# descriptor 3. It runs with errexit off, so it checks each command it runs.
save() {
  local code=0
  "$3" 3>&1 >"$work/$1.json" 2>"$work/error" || code=$?
  if [[ $code -ne 0 ]]; then
    problems=$((problems + 1))
    echo "digest: $2 could not be read:"
    cat -- "$work/error"
    return 0
  fi
  mv -- "$work/$1.json" "$out/$1.json"
}

dependabot_pulls() {
  api --paginate "repos/$repo/pulls?state=open&per_page=100" >"$work/pages" || return 2
  jq -s 'if length > 0 and all(.[]; type == "array") then add
      else error("gh returned something other than lists of pull requests") end
    | [.[] | select(.user.login == "dependabot[bot]")
      | {number, title, url: .html_url, createdAt: .created_at}]' "$work/pages" || return 2
}

last_scan() {
  local ids id event
  # Each event is read on its own, so that one kind of run does not crowd the other out.
  for event in schedule workflow_dispatch; do
    api "repos/$repo/actions/workflows/security.yml/runs?branch=master&event=$event&per_page=30" \
      >"$work/runs-$event" || return 2
  done
  ids=$(jq -rs '[.[].workflow_runs[]] | sort_by(.created_at) | reverse | .[].id | tostring
    | select(test("^[0-9]+$"))' "$work/runs-schedule" "$work/runs-workflow_dispatch") || return 2
  for id in $ids; do
    api "repos/$repo/actions/runs/$id/jobs?per_page=100" >"$work/jobs" || return 2
    jq '[.jobs[] | select(.name == "security-scan" and .conclusion != null
        and .conclusion != "skipped")][:1]
      | map({conclusion, status: "completed", url: .html_url, createdAt: .completed_at})' \
      "$work/jobs" >"$work/scan" || return 2
    if jq -e 'length > 0' "$work/scan" >/dev/null; then
      cat -- "$work/scan"
      return 0
    fi
  done
  echo '[]'
}

# read_releases <project> writes the project's 30 newest releases to $work/releases and why it
# could not to $work/release-error. gh reads them with the token; when GitHub refuses the token
# (HTTP 403), curl reads them again without it, which a public project's releases allow.
read_releases() {
  local path="repos/$1/releases?per_page=30"
  api "$path" >"$work/releases" 2>"$work/release-error" && return 0
  grep -q '(HTTP 403)' "$work/release-error" || return 1
  echo "digest: GitHub refused the token for the releases of $1; reading them without it" >&3
  curl --disable --fail --silent --show-error --proto '=https' --max-time 60 --retry 2 \
    --header 'Accept: application/vnd.github+json' "https://api.github.com/$path" \
    >"$work/releases" 2>>"$work/release-error"
}

# by_hand <name> <version> <why> prints a tool to check by hand.
by_hand() {
  jq -nc --arg line "$1 $2: $3" '{adopt: false, later: false, by_hand: true, line: $line}'
}

# tool <name> <version> <url> prints {adopt, later, by_hand, line} for one entry of the lock.
tool() {
  local project project_re
  project_re='^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/releases/download/'
  if [[ ! $3 =~ $project_re ]]; then
    by_hand "$1" "$2" "its url is not a GitHub release, so check it by hand."
    return
  fi
  project=${BASH_REMATCH[1]}
  if ! read_releases "$project" ||
    ! jq -c --argjson now "$now" --arg name "$1" --arg version "$2" '
      def ver: ltrimstr("v") | split(".") | map(try tonumber catch -1);
      if type != "array" then error("GitHub returned something other than a list of releases")
      else . end
      | [.[] | select(.draft == false and .prerelease == false and .published_at != null)
        | {version: (.tag_name | ltrimstr("v")), date: .published_at[0:10],
          ready: ((.published_at | fromdateiso8601) + 7 * 86400)}
        | select(.version | ver > ($version | ver))] | sort_by(.version | ver)
      | (map(select(.ready <= $now)) | last) as $adopt
      | (map(select(.ready > $now)) | last) as $later
      | [($adopt // empty | "\(.version), published \(.date), can be adopted."),
          ($later // empty | "\(.version), published \(.date), can be adopted from "
            + (.ready | strftime("%Y-%m-%d")) + ".")] as $newer
      | {adopt: ($adopt != null), later: ($later != null), by_hand: false,
        line: ("\($name) \($version)" + if $newer == [] then " is the newest release."
          else ": " + ($newer | join(" ")) end)}' \
      "$work/releases" >"$work/release" 2>>"$work/release-error"; then
    echo "digest: the releases of $project could not be read:" >&3
    cat -- "$work/release-error" >&3
    by_hand "$1" "$2" "its releases could not be read, so check it by hand; the run's log says why."
    return
  fi
  cat -- "$work/release"
}

release_binaries() {
  local name version url
  awk '/^\[/ { if (name != "") print name, version, url; name = substr($0, 2, length($0) - 2)
      version = ""; url = ""; next }
    /^version[[:space:]]*=/ { sub(/^version[[:space:]]*=[[:space:]]*/, ""); version = $0 }
    /^url[[:space:]]*=/ { sub(/^url[[:space:]]*=[[:space:]]*/, ""); url = $0 }
    END { if (name != "") print name, version, url }' .github/binaries.lock >"$work/lock" ||
    return 2
  [[ -s $work/lock ]] || {
    echo "digest: .github/binaries.lock has no entries" >&2
    return 2
  }
  : >"$work/tools"
  while read -r name version url; do
    tool "$name" "$version" "$url" >>"$work/tools" || return 2
  done <"$work/lock"
  jq -s '{adopt: map(select(.adopt)) | length, by_hand: map(select(.by_hand)) | length,
      later: map(select(.later)) | length, lines: map(.line)}
    | {result: (if .adopt + .by_hand > 0 then "found" else "passed" end)} + .' \
    "$work/tools" || return 2
}

image_waivers() {
  python3 .github/scripts/image_gate.py --list-waivers >"$work/waivers" || return 2
  jq -s '{entries: map({id, package, version, until: .expires, reason})}' "$work/waivers" ||
    return 2
}

code_owners() {
  if ! api "repos/$repo/codeowners/errors" >"$work/codeowners" 2>"$work/codeowners-error" ||
    ! jq -s 'def one: tostring | [splits("\\s+") | select(length > 0)] | join(" ");
      if length == 1 and (.[0] | type) == "object" and (.[0].errors | type) == "array"
      then .[0].errors
      else error("GitHub returned something other than the errors in the code owners file") end
      | {result: (if length > 0 then "found" else "passed" end), errors: length,
        lines: map("\(.path) line \(.line): \(.kind) in “\(.source | one)”"
          + if .suggestion == null then "" else "; " + (.suggestion | one) end)}' \
      "$work/codeowners" >"$work/owners" 2>>"$work/codeowners-error"; then
    echo "digest: the errors in the code owners file could not be read:" >&3
    cat -- "$work/codeowners-error" >&3
    jq -n '{result: "found", errors: 1, lines: ["The errors in the code owners file could not be "
      + "read, so check it on GitHub by hand; the run\u0027s log says why."]}'
    return 0
  fi
  cat -- "$work/owners"
}

save pulls "Dependabot pull requests" dependabot_pulls
save last-scan "Last security scan" last_scan
save binaries "Release binaries" release_binaries
save waivers "Image waivers" image_waivers
save owners "Code owners" code_owners
if [[ $problems -gt 0 ]]; then
  echo "digest: DID NOT COMPLETE: $problems sources could not be read"
fi
