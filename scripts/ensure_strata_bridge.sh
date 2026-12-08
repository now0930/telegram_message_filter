#!/usr/bin/env bash
set -euo pipefail

RUNTIME_DIR="/var/tmp/strata_ondemand"
SOCKET_PATH="${RUNTIME_DIR}/bridge.sock"
PID_FILE="${RUNTIME_DIR}/bridge.pid"
LOG_FILE="${RUNTIME_DIR}/bridge.log"
BRIDGE_SCRIPT="/home/now0930/strata_ondemand_bridge.py"

mkdir -p "${RUNTIME_DIR}"

if [[ -f "${PID_FILE}" ]]; then
  PID="$(cat "${PID_FILE}" 2>/dev/null || true)"
  if [[ -n "${PID}" ]] && kill -0 "${PID}" 2>/dev/null && [[ -S "${SOCKET_PATH}" ]]; then
    exit 0
  fi
fi

nohup /usr/bin/python3 -u "${BRIDGE_SCRIPT}" >> "${LOG_FILE}" 2>&1 < /dev/null &
