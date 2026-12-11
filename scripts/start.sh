#! /usr/bin/env bash
set -e

export GUNICORN_CONF=${GUNICORN_CONF:-./gunicorn_conf.py}
export GUNICORN_TIMEOUT=${GUNICORN_TIMEOUT:-30}
export GUNICORN_KEEP_ALIVE_TIMEOUT=${GUNICORN_KEEP_ALIVE_TIMEOUT:-5}
# Seconds the workers get to finish after a SIGTERM before gunicorn kills them: under
# Kubernetes' default 30-second grace period, so gunicorn exits before it is killed.
export GUNICORN_GRACEFUL_TIMEOUT=${GUNICORN_GRACEFUL_TIMEOUT:-20}

if [[ -z "${OPAL_BROADCAST_URI}" && "${UVICORN_NUM_WORKERS}" != "1" ]]; then
  echo "OPAL_BROADCAST_URI must be set when having multiple workers"
  exit 1
fi

prefix=""

# Start Gunicorn
# Enable ddtrace if OPAL_ENABLE_DATADOG_APM is set and empty or "true"; unset disables it
if [[ -n "${OPAL_ENABLE_DATADOG_APM+x}" && ( -z "${OPAL_ENABLE_DATADOG_APM}" || "${OPAL_ENABLE_DATADOG_APM}" = "true" ) ]]; then
	prefix=ddtrace-run
fi
# exec replaces this shell, so gunicorn is the container's PID 1 and gets its SIGTERM: a stop
# shuts it down gracefully instead of waiting out the grace period for a SIGKILL.
set -x
exec $prefix gunicorn -b "0.0.0.0:${UVICORN_PORT}" -k uvicorn.workers.UvicornWorker \
  --workers="${UVICORN_NUM_WORKERS}" -c "${GUNICORN_CONF}" "${UVICORN_ASGI_APP}" \
  -t "${GUNICORN_TIMEOUT}" --keep-alive "${GUNICORN_KEEP_ALIVE_TIMEOUT}" \
  --graceful-timeout "${GUNICORN_GRACEFUL_TIMEOUT}"
