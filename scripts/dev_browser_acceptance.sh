#!/usr/bin/env bash
# Local development environment: start the fixture web host, run the safety
# tests and the Playwright browser acceptance tests, and report the results.
#
# local-development-only synthetic-fixtures loopback-only no-devices
# no-database no-secrets no-hardware-commands
#
# Usage:  scripts/dev_browser_acceptance.sh
#   DEV_WEB_PORT=8084             port for the CLI smoke check (loopback)
#   DEV_WEB_PYTHON=/path/python   python 3.12+ used to create .venv-devweb
#   DEV_BROWSER_CHANNEL=chrome    browser channel ("" = bundled Chromium)
#
# Validates the web UI against SIMULATED data only; it does not validate
# real DESS, Tuya, database or inverter hardware integration.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
VENV="$ROOT/.venv-devweb"
PY="$VENV/bin/python"
PORT="${DEV_WEB_PORT:-8084}"
ARTIFACTS="$ROOT/artifacts/browser-acceptance"
LOG_DIR="$ARTIFACTS/logs"

# Never hand production credentials or infrastructure endpoints to any child.
unset DATABASE_URL PGHOST PGPASSWORD PGUSER PGDATABASE \
      WEB_AUTH_USERNAME WEB_AUTH_PASSWORD_HASH WEB_AUTH_SESSION_SECRET || true
for var in $(env | cut -d= -f1 | grep -E '^(DESS|TUYA|MQTT|AWS_)' || true); do unset "$var"; done

if [ ! -x "$PY" ]; then
  BASE_PY="${DEV_WEB_PYTHON:-$(command -v python3.12 || command -v python3)}"
  echo "==> creating isolated venv $VENV with $BASE_PY"
  "$BASE_PY" -m venv "$VENV"
fi
echo "==> installing development web dependencies"
"$PY" -m pip install -q --disable-pip-version-check -r requirements-dev-web.txt
if [ -z "${DEV_BROWSER_CHANNEL+x}" ] && [ ! -d "/Applications/Google Chrome.app" ] && ! command -v google-chrome >/dev/null 2>&1; then
  export DEV_BROWSER_CHANNEL=""
  echo "==> Google Chrome not found; installing Playwright Chromium"
  "$PY" -m playwright install chromium
fi

rm -rf "$ARTIFACTS"
mkdir -p "$LOG_DIR"

echo "==> starting fixture web host: python -m scripts.dev_web --host 127.0.0.1 --port $PORT --scenario normal"
"$PY" -m scripts.dev_web --host 127.0.0.1 --port "$PORT" --scenario normal >"$LOG_DIR/dev_web.log" 2>&1 &
SERVER_PID=$!
trap 'kill "$SERVER_PID" 2>/dev/null || true' EXIT

SMOKE=FAIL
for _ in $(seq 1 60); do
  if curl -fsS -o /dev/null "http://127.0.0.1:$PORT/login" 2>/dev/null; then SMOKE=PASS; break; fi
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then break; fi
  sleep 0.25
done
if [ "$SMOKE" = PASS ]; then
  # Unauthenticated read must be 401; an unauthenticated write must be 403 (denied before auth).
  read_status=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/api/thresholds")
  write_status=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
      -d '{"action":"on"}' "http://127.0.0.1:$PORT/api/device/dev-load-boiler/control")
  echo "    GET /api/thresholds (no session) -> $read_status ; POST device control -> $write_status"
  [ "$read_status" = 401 ] && [ "$write_status" = 403 ] || SMOKE=FAIL
fi
kill "$SERVER_PID" 2>/dev/null || true
wait "$SERVER_PID" 2>/dev/null || true
echo "    CLI smoke check: $SMOKE (log: $LOG_DIR/dev_web.log)"

set +e
echo "==> safety and fixture tests (tests/test_dev_web.py)"
"$PY" -m unittest tests.test_dev_web -v >"$LOG_DIR/safety_tests.log" 2>&1
SAFETY=$?
tail -n 3 "$LOG_DIR/safety_tests.log"

echo "==> browser acceptance tests (tests/browser_acceptance_dev_web.py)"
"$PY" -m unittest tests.browser_acceptance_dev_web -v >"$LOG_DIR/browser_acceptance.log" 2>&1
BROWSER=$?
tail -n 3 "$LOG_DIR/browser_acceptance.log"
set -e

SHOTS=$(find "$ARTIFACTS" -maxdepth 1 -name '*.png' | wc -l | tr -d ' ')
echo
echo "================ dessmonitor local browser acceptance ================"
echo "CLI smoke check        : $SMOKE"
echo "Safety/fixture tests   : $([ $SAFETY -eq 0 ] && echo PASS || echo FAIL)  ($LOG_DIR/safety_tests.log)"
echo "Browser acceptance     : $([ $BROWSER -eq 0 ] && echo PASS || echo FAIL)  ($LOG_DIR/browser_acceptance.log)"
echo "Screenshots            : $SHOTS in $ARTIFACTS"
echo "Scope                  : simulated fixtures only - real hardware NOT validated"
echo "======================================================================="
[ "$SMOKE" = PASS ] && [ $SAFETY -eq 0 ] && [ $BROWSER -eq 0 ]
