#!/usr/bin/env bash
# commit-msg.test.sh runs .github/scripts/commit-msg.sh on commit messages it writes and checks the
# exit code: 0 for a message without a Claude Code session link, also when the link is only below
# the scissors line of `git commit --verbose`; 1 for a message with the link in any other line, a
# line that starts with "#" included, with the line named in the output; 2 when the check cannot
# run. The pre-commit job of .github/workflows/pre-commit.yml runs it. The messages stay in
# a temporary directory under RUNNER_TEMP (or TMPDIR).
#
# Exit codes: 0 when every case gave the exit code and the text it wants; 1 otherwise, with each
# failing case's output printed.
set -euo pipefail

script=$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)/commit-msg.sh
tmp=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/commit-msg-test.XXXXXX")
failed=0
cases=0

# message <name> <line>... writes the lines to a message file and prints its path.
message() {
  local file=$tmp/$1
  shift
  printf '%s\n' "$@" >"$file"
  echo "$file"
}

# check <name> <want exit> <argument>... runs commit-msg.sh once. With WANT_TEXT set, the output
# must also hold that text.
check() {
  local name=$1 want=$2 got=0 out
  shift 2
  cases=$((cases + 1))
  out=$("$script" "$@" 2>&1) || got=$?
  if [[ -n ${WANT_TEXT:-} && $out != *"$WANT_TEXT"* ]]; then
    failed=$((failed + 1))
    echo "FAIL - $name: the output does not hold \"$WANT_TEXT\"; its output:"
    printf '%s\n' "$out"
    return 0
  fi
  if [[ $got -eq $want ]]; then
    echo "ok - $name (exit $got)"
  else
    failed=$((failed + 1))
    echo "FAIL - $name: exit $got, want $want; its output:"
    printf '%s\n' "$out"
  fi
}

link=https://claude.ai/code/session_0123456789abcdef
subject="fix(opal-server): retry a command on a closed connection"
trailer="Co-Authored-By: A Contributor <contributor@example.invalid>"
scissors="# ------------------------ >8 ------------------------"

clean=$(message clean "$subject" "" "The body." "" "$trailer")
session=$(message session "$subject" "" "The body." "" "Claude-Session: $link" "$trailer")
capitals=$(message capitals "$subject" "" "See ${link/claude.ai/Claude.AI}.")
comment=$(message comment "$subject" "" "# Claude-Session: $link" "# Lines starting with '#'.")
issue=$(message issue "$subject" "" "#1035 see $link")
indented=$(message indented "$subject" "" "  # Claude-Session: $link")
verbose=$(message verbose "$subject" "" "$scissors" "+link=$link")
above=$(message above "$subject" "" "Claude-Session: $link" "$scissors" "+a diff line")
empty=$(message empty)
: >"$empty"

WANT_TEXT="line 5: Claude-Session: $link" check "a message with a session link" 1 "$session"
check "a clean message" 0 "$clean"
check "the link with capitals in its host" 1 "$capitals"
WANT_TEXT="line 3:" check "the link in a # line, which git commit -m and -F keep" 1 "$comment"
WANT_TEXT="line 3: #1035 see" check "the link in a line that starts with an issue number" 1 "$issue"
WANT_TEXT="line 3:" check "the link in an indented # line, which git keeps" 1 "$indented"
check "the link below the scissors line" 0 "$verbose"
WANT_TEXT="line 3:" check "the link above the scissors line" 1 "$above"
check "an empty message" 0 "$empty"
check "a missing file" 2 "$tmp/missing"
check "a directory" 2 "$tmp"
check "no argument" 2
check "two arguments" 2 "$clean" "$clean"

echo "commit-msg.test.sh: $((cases - failed)) of $cases cases passed"
[[ $failed -eq 0 ]]
