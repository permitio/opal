#!/usr/bin/env bash
# commit-msg.sh refuses a commit message with a link to a Claude Code session (claude.ai/code): the
# session is private and this repository's history is public. prek runs it as the commit-msg hook,
# which `prek install` installs (default_install_hook_types in .pre-commit-config.yaml), with the
# message file as its argument. The host is matched without regard to case.
#
# It skips the lines that git drops from a message written in the editor: those that start with
# "#", git's default comment character, and everything from the scissors line that
# `git commit --verbose` writes above the diff.
#
# Exit codes: 0 when no line links a session; 1 when a line does, with each such line named; 2 when
# the check did not run: it was not given exactly one argument, or that is not a readable file.
set -euo pipefail

fail() {
  echo "commit-msg: $*" >&2
  exit 2
}

[[ $# -eq 1 ]] || fail "usage: commit-msg.sh <commit message file>"
message=$1
[[ -f $message && -r $message ]] || fail "\"$message\" is not a readable file"

found=$(awk '
  $0 == "# ------------------------ >8 ------------------------" { exit }
  /^#/ { next }
  tolower($0) ~ /claude\.ai\/code/ { print "commit-msg: line " NR ": " $0 }
' "$message") || fail "reading \"$message\" failed"
if [[ -n $found ]]; then
  printf '%s\n' "$found" >&2
  echo "commit-msg: a Claude Code session link (claude.ai/code) is private; remove the line and" \
    "commit again" >&2
  exit 1
fi
