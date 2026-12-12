#!/usr/bin/env bash
# example-stack-check.test.sh runs .github/scripts/example-stack-check.sh with a fake curl that
# answers as OPA would, from the variables each case sets, and a fake sleep that returns at once,
# and checks the exit code: 0 when OPA returns the example data within the 70 attempts the check
# makes, 1 when it never does, 2 when the check cannot run. A case that wants a text also checks
# that the output holds it. The pre-commit job of .github/workflows/pre-commit.yml runs it; it
# needs jq. The fakes stay in a temporary directory under RUNNER_TEMP (or TMPDIR).
#
# Exit codes: 0 when every case gave the exit code and the text it wants; 1 otherwise, with each
# failing case's output printed.
set -euo pipefail

script=$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)/example-stack-check.sh
tmp=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/example-stack-check-test.XXXXXX")
fakes=$tmp/fakes
mkdir "$fakes"

# The fake curl counts its calls. It answers FAKE_BODY with the HTTP status FAKE_STATUS, or the
# example data from call FAKE_DATA_FROM on; FAKE_REFUSED makes it fail to connect. As curl, it
# exits 22 on an HTTP error only when it is given -f, and it answers only OPA's users document.
cat >"$fakes/curl" <<'EOF'
#!/usr/bin/env bash
calls=$(($(cat "$FAKE_CALLS") + 1))
echo "$calls" >"$FAKE_CALLS"
fail=0
asked=0
for arg; do
  [[ $arg == --fail || $arg =~ ^-[A-Za-z]*f ]] && fail=1
  [[ $arg == http://localhost:8181/v1/data/users ]] && asked=1
done
if [[ $asked -eq 0 || -n ${FAKE_REFUSED:-} ]]; then
  echo "curl: (7) Failed to connect to localhost port 8181: Couldn't connect to server" >&2
  exit 7
fi
body=${FAKE_BODY:-}
status=${FAKE_STATUS:-200}
if [[ ${FAKE_DATA_FROM:-0} -gt 0 && $calls -ge $FAKE_DATA_FROM ]]; then
  body='{"result":{"alice":{"location":{"country":"US"}},"bob":{"location":{"country":"US"}}}}'
  status=200
fi
if [[ $status -ge 400 && $fail -eq 1 ]]; then
  echo "curl: (22) The requested URL returned error: $status" >&2
  exit 22
fi
printf '%s\n' "$body"
EOF
printf '#!/usr/bin/env bash\n' >"$fakes/sleep"
chmod +x "$fakes/curl" "$fakes/sleep"

# A PATH without jq, and one without curl: the fakes' directory holds no jq, and the directory of
# links holds what the script needs besides the missing command.
for missing in jq curl; do
  mkdir "$tmp/without-$missing"
  for tool in bash cat od tr jq; do
    [[ $tool == "$missing" ]] || ln -s "$(command -v "$tool")" "$tmp/without-$missing/$tool"
  done
done
cp "$fakes/sleep" "$tmp/without-jq/sleep"
cp "$fakes/curl" "$tmp/without-jq/curl"
cp "$fakes/sleep" "$tmp/without-curl/sleep"

failed=0
cases=0

# check <name> <want exit> [<want text>] runs the check once, with the FAKE_* variables the case
# sets in its environment, and PATH_OVERRIDE or the fakes first on PATH.
check() {
  local name=$1 want=$2 text=${3:-} got=0 out
  cases=$((cases + 1))
  echo 0 >"$tmp/calls"
  out=$(env -i PATH="${PATH_OVERRIDE:-$fakes:$PATH}" FAKE_CALLS="$tmp/calls" \
    FAKE_BODY="${FAKE_BODY:-}" FAKE_STATUS="${FAKE_STATUS:-}" \
    FAKE_DATA_FROM="${FAKE_DATA_FROM:-}" FAKE_REFUSED="${FAKE_REFUSED:-}" \
    "$script" ${EXTRA_ARG:+"$EXTRA_ARG"} 2>&1) || got=$?
  if [[ $got -eq $want && $out == *"$text"* ]]; then
    echo "ok - $name (exit $got after $(cat "$tmp/calls") requests)"
  else
    failed=$((failed + 1))
    echo "FAIL - $name: exit $got, want $want${text:+, and output with \"$text\"}; its output:"
    printf '%s\n' "$out" | sed 's/^::/: :/'
  fi
}

empty='{"result":{}}'
other='{"result":{"bob":{"location":{"country":"CA"}}}}'

FAKE_DATA_FROM=1 check "OPA returns the example data" 0
FAKE_BODY=$empty FAKE_DATA_FROM=70 check "the data arrives on the 70th request" 0
FAKE_BODY=$empty FAKE_DATA_FROM=71 check "the data arrives after the 70th request" 1 \
  '"result":{}'
FAKE_BODY=$empty check "OPA answers without the data for the whole budget" 1 \
  "::error title=Example stack::"
FAKE_BODY=$other check "bob is in another country" 1 '"country":"CA"'
FAKE_BODY=$empty FAKE_STATUS=500 check "OPA answers an HTTP error for the whole budget" 1 \
  "returned error: 500"
FAKE_REFUSED=1 check "nothing listens on the port for the whole budget" 1 "Failed to connect"
FAKE_BODY='not json' check "a reply that is not JSON" 1 "not json"
FAKE_DATA_FROM=1 PATH_OVERRIDE=$tmp/without-jq check "jq is missing" 2 "jq"
FAKE_DATA_FROM=1 PATH_OVERRIDE=$tmp/without-curl check "curl is missing" 2 "curl"
FAKE_DATA_FROM=1 EXTRA_ARG=extra check "an argument" 2

echo "example-stack-check.test.sh: $((cases - failed)) of $cases cases passed"
[[ $failed -eq 0 ]]
