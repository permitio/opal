#! /usr/bin/env bash
set -euo pipefail

# OPAL keeps OPAL_BASE_DIR and the policy repo's SSH key under HOME. A uid with no passwd entry, as
# OpenShift runs the images, has HOME / (or none), which only root can write: it gets the image
# user's home, /opal, which group 0 can write. Root and opal keep their own HOME, and so does a
# process that has /.local or /.ssh, such as a volume mounted where the old default pointed.
if [[ -z "${HOME:-}" || ("${HOME}" == "/" && ! -e /.local && ! -e /.ssh) ]]; then
  export HOME=/opal
fi

export GUNICORN_CONF=${GUNICORN_CONF:-./gunicorn_conf.py}
export GUNICORN_TIMEOUT=${GUNICORN_TIMEOUT:-30}
export GUNICORN_KEEP_ALIVE_TIMEOUT=${GUNICORN_KEEP_ALIVE_TIMEOUT:-5}
# Seconds the workers get to finish after a SIGTERM before gunicorn kills them: under
# Kubernetes' default 30-second grace period, so gunicorn exits before it is killed.
export GUNICORN_GRACEFUL_TIMEOUT=${GUNICORN_GRACEFUL_TIMEOUT:-20}

# A blank URI counts as unset, as in opal-server, which has no broadcaster then.
if [[ "${OPAL_BROADCAST_URI:-}" =~ ^[[:space:]]*$ && "${UVICORN_NUM_WORKERS:-}" != "1" ]]; then
  echo "OPAL_BROADCAST_URI must be set when having multiple workers"
  exit 1
fi

prefix=""

# Run gunicorn under ddtrace-run when OPAL_ENABLE_DATADOG_APM is on, read as OPAL reads a boolean
# setting (opal_common.confi.cast_boolean): in any case and without surrounding whitespace,
# true, 1, yes, on, t or y is on, false, 0, no, off, f or n is off, and empty or unset is the
# default, off. OPAL refuses to start on any other value, so this script does too.
apm=$(printf '%s' "${OPAL_ENABLE_DATADOG_APM-}" | tr '[:upper:]' '[:lower:]')
apm="${apm#"${apm%%[![:space:]]*}"}"
apm="${apm%"${apm##*[![:space:]]}"}"
case "${apm}" in
true | 1 | yes | on | t | y) prefix=ddtrace-run ;;
'' | false | 0 | no | off | f | n) ;;
*)
  echo "Configuration error: OPAL_ENABLE_DATADOG_APM='${OPAL_ENABLE_DATADOG_APM}' is not a" \
    "boolean. Set it to one of true, 1, yes, on, t, y (on) or false, 0, no, off, f, n (off)," \
    "in any case, or leave it empty or unset for the setting's default." >&2
  exit 1
  ;;
esac
# exec replaces this shell, so gunicorn is the container's PID 1 and gets its SIGTERM: a stop
# shuts it down gracefully instead of waiting out the grace period for a SIGKILL.
set -x
exec $prefix gunicorn -b "0.0.0.0:${UVICORN_PORT:-}" -k uvicorn_worker.UvicornWorker \
  --workers="${UVICORN_NUM_WORKERS:-}" -c "${GUNICORN_CONF}" "${UVICORN_ASGI_APP:-}" \
  -t "${GUNICORN_TIMEOUT}" --keep-alive "${GUNICORN_KEEP_ALIVE_TIMEOUT}" \
  --graceful-timeout "${GUNICORN_GRACEFUL_TIMEOUT}"
