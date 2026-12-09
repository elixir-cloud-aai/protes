#!/usr/bin/env bash
# Checks that a task that TESK can't schedule (its executor requests more CPU
# cores than any node has, so that its pod stays pending, which TESK reports as
# `QUEUED`) is canceled at TESK once `max_queued_time` has passed, and fails
# with a system log naming the limit; then that its executor is gone
# (`stopped.sh`). Needs proTES with the overlay `config-stuck.yaml`
# (`TESK_OVERLAY`, see `compose.yaml`). Run it from the repository root, with
# the base URL of the TES API of proTES and the URL of TESK as arguments;
# needs curl, jq and docker compose (with `COMPOSE_FILE` set as for `up`).
set -euo pipefail

api="$1"
backend="$2"
backend_api="$2/ga4gh/tes/v1"
# shellcheck source=tests/integration/lib.sh
. "$(dirname "$0")/../lib.sh"
auth="$(fake_token)"
# In the executor's command, so that `stopped.sh` finds its pods
marker=integration-stuck

check POST /tasks 200 '.id | length > 0' \
  "{\"name\": \"integration stuck\", \"resources\": {\"cpu_cores\": 1000},
    \"executors\": [{\"image\": \"${image}\",
    \"command\": [\"sh\", \"-c\", \"echo ${marker}\"]}]}"
id="$(jq -r .id "${body}")"
await_state "${id}" QUEUED
await_state "${id}" SYSTEM_ERROR
check GET "/tasks/${id}?view=FULL" 200 \
  '.logs[-1].system_logs[-1] | contains("max_queued_time") and contains("proTES canceled the task there")'
echo "${backend}: the stuck task was canceled and failed"
"$(dirname "$0")/stopped.sh" "${marker}"
