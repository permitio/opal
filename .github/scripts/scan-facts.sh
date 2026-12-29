#!/usr/bin/env bash
# scan-facts.sh <results dir> <source>... turns the results that security-scan.sh keeps of its
# sources into what the Slack messages of the security-scan job read. security-scan.sh runs it, and
# describes the results: <source>.exit, .out, .state and .findings. It writes:
#
#   <results dir>/<source>.json  the findings of a source that scans packages, or the Dependabot
#                                alerts, in the format "findings" of permitio/actions/slack-notify
#   <results dir>/verified.txt   the place of each secret that TruffleHog verified, one per line
#   <results dir>/new.txt        the place of each new gitleaks finding, one per line
#   $GITHUB_OUTPUT               alerts-skipped, history-total, history-new, history-note,
#                                history-why, verified, verified-why and verified-skipped
#
# Outputs are in the job's log, which is public, so they hold counts and reasons only. A source
# without a usable result never reads as a clean one: its file says why it is incomplete, or its
# count is not set and its -why output says why.
set -euo pipefail

results=$1
shift

# reason <source> prints why the source did not complete: the line before "DID NOT RUN", else the
# last line of its log that names a cause.
reason() {
  if [[ ! -r $results/$1.out ]]; then
    echo "it left no log"
    return
  fi
  jq -Rsr '
    def cause: test("(DID NOT RUN|: (PASS|FAIL|scanning))$") | not;
    [split("\n")[] | gsub("^\\s+|\\s+$"; "") | select(. != "")] as $lines
    | ([$lines | to_entries[] | select(.value | endswith("DID NOT RUN")) | .key]
      | last // 0) as $end
    | (if $end > 0 and ($lines[$end - 1] | cause) then $lines[$end - 1]
       else [$lines[] | select(cause)] | last // "its log names no cause" end)
    | sub("^(security-scan|trivy|vuln|fetch-tool): "; "")' "$results/$1.out"
}

# findings <source> prints the path of the findings file, which a source that failed can lack.
findings() {
  if [[ -r $results/$1.findings ]]; then
    echo "$results/$1.findings"
  else
    echo /dev/null
  fi
}

state() {
  if [[ -r $results/$1.state ]]; then
    head -n 1 "$results/$1.state"
  fi
}

exit_code() {
  if [[ -r $results/$1.exit ]]; then
    tr -d '[:space:]' <"$results/$1.exit"
  fi
}

# problem <source> prints why the source has no full result, or nothing.
problem() {
  local code
  if [[ ! -r $results/$1.exit ]]; then
    echo "it has no result"
    return
  fi
  code=$(exit_code "$1")
  case $code in
  0 | 1 | 3)
    jq -Rsr --arg code "$code" '
        [split("\n") | to_entries[] | select(.value | test("\\S"))
          | {line: (.key + 1), ok: ((.value | try fromjson catch null) | type == "object")}] as $all
        | ([$all[] | select(.ok | not) | .line] | first) as $bad
        | if $bad then "line \($bad) of its findings is not a JSON object"
          elif $code == "1" and ($all | length) == 0 then "it reported findings but listed none"
          else empty end' "$(findings "$1")"
    ;;
  2) reason "$1" ;;
  *) echo "its exit code '$code' is not 0 to 3" ;;
  esac
}

# output <name> <value> sets an output of the step, with the value on one line.
output() {
  local value=${2//$'\r'/ }
  printf '%s=%s\n' "$1" "${value//$'\n'/ }" >>"$GITHUB_OUTPUT"
}

# rows gives the findings up to the first line that is not a JSON object.
# shellcheck disable=SC2016 # jq variables
defs='def text: if type == "string" then . else "" end;
  def rows: [split("\n")[] | select(test("\\S")) | try fromjson catch null]
    | (map(type == "object") | index(false)) as $bad | .[:$bad // length][];'

# report <source> writes the source's findings to <source>.json. A finding without a severity gets
# the one of its CVSS score. An alert has the range of the versions it is about, not an installed
# version.
report() {
  jq -Rs --arg source "$1" --arg scanned "$(state "$1")" --arg why "$(problem "$1")" "$defs"'
    def score: (tostring | tonumber? // 0) | if . > 0 and . <= 10 then . else null end;
    def severity($score): (.severity | text | ascii_downcase) as $word
      | if $word == "moderate" then "MEDIUM"
        elif $word | IN("critical", "high", "medium", "low") then $word | ascii_upcase
        elif $score == null then "UNKNOWN" elif $score >= 9 then "CRITICAL"
        elif $score >= 7 then "HIGH" elif $score >= 4 then "MEDIUM" else "LOW" end;
    {
      scanned: (if $scanned == "" then "not said" else $scanned end),
      incomplete: [$why | select(. != "")],
      findings: [rows
        | (.score | score) as $score | (.id | text) as $id | (.package | text) as $package
        | {
            severity: severity($score), score: $score,
            ids: ([$id, ((.aliases // [])[] | text)] | map(select(. != "")) | unique
              | sort_by(. != $id)),
            url: (.url | text),
            title: (.title | text
              | if . == "" and $id == "" then "a finding without an ID" else . end),
            package: (if $package == "" then "?" else $package end),
            installed: [.version | text | select(. != "" and $source != "dependabot-alerts")],
            fix: (.fix | text | if . == "" then null else . end),
            where: [.ecosystem | text | select(. != "")]
          }]
    }' "$(findings "$1")" >"$results/$1.json"
}

# places <source> <file> writes the rule, the place and the commit of each secret to the file.
places() {
  jq -Rsr "$defs"'rows
    | (.id | text) as $rule | (.package | text) as $where | (.version | text) as $commit
    | (.fix | text | capture("\\((?<redacted>[^)]+)\\)$").redacted // "") as $redacted
    | (if $rule == "" then "?" else $rule end)
      + (if $redacted == "" then "" else " (" + $redacted + ")" end)
      + ": " + (if $where == "" then "?" else $where end)
      + (if $commit == "" then "" else ", commit " + $commit end)
    | gsub("\\s+"; " ")' "$(findings "$1")" >"$2"
}

# count_lines <file> prints how many lines the file has.
count_lines() {
  wc -l <"$1" | tr -d ' '
}

if [[ " $* " != *" verified-secrets "* ]]; then
  output verified-skipped "security-scan.sh ran with --trufflehog skip"
fi

for name in "$@"; do
  why=$(problem "$name")
  case $name in
  dependabot-alerts)
    if [[ $(exit_code "$name") == 3 ]]; then
      output alerts-skipped "$(state "$name")"
    fi
    report "$name"
    ;;
  history-secrets)
    places "$name" "$results/new.txt"
    said=$(state "$name")
    if [[ -n $why ]]; then
      output history-why "$why"
    elif [[ $said =~ ([0-9]+)\ findings,\ [0-9]+\ accepted,\ ([0-9]+)\ new ]]; then
      output history-total "${BASH_REMATCH[1]}"
      output history-new "${BASH_REMATCH[2]}"
    else
      output history-total "$(count_lines "$results/new.txt")"
      output history-new "$(count_lines "$results/new.txt")"
    fi
    if [[ $said == *"is not set, so every finding is new"* ]]; then
      output history-note "GITLEAKS_HISTORY_ACCEPT_SHA256 is not set, so every finding is new."
    fi
    ;;
  verified-secrets)
    places "$name" "$results/verified.txt"
    if [[ -n $why ]]; then
      output verified-why "$why"
    else
      output verified "$(count_lines "$results/verified.txt")"
    fi
    ;;
  *) report "$name" ;;
  esac
done
