#!/usr/bin/env bash
# Smoke test of delayed polls (issue #549), after `check.sh`: restarts the
# Celery worker with one process that reserves one message at a time
# (`delayed.yaml`), schedules polls far ahead (as for tasks whose polls back
# off), and checks that a new task is still tracked to its end (its logs
# stored) within seconds: scheduled polls wait in RabbitMQ (native delayed
# delivery), not in the worker, so they can't fill its prefetch window.
# Also checks that the worker holds no scheduled polls (the queue `celery`
# of earlier versions is empty here), and that proTES's queue is a quorum
# queue. Restores the worker of `COMPOSE_FILE` on exit, also after a
# failure; the scheduled polls stay in RabbitMQ's delay queues (in its
# volume) until they are due, and then do nothing. Run it from the
# repository root, with `COMPOSE_FILE` set as for `check.sh` and the base URL
# of the TES API as argument (default `http://localhost:8080/ga4gh/tes/v1`);
# `DELAYED_WAIT` is the number of seconds the new task may take (default 20).
# Needs curl, jq and docker compose.
set -euo pipefail
: "${COMPOSE_FILE:?set COMPOSE_FILE as for check.sh}"

api="${1:-http://localhost:8080/ga4gh/tes/v1}"
max_wait="${DELAYED_WAIT:-20}"
# More polls than the worker reserves (1 x 1)
held=4
body="$(mktemp)"
restore() {
  rm -f "${body}"
  docker compose up -d --no-build --no-deps --wait --wait-timeout 300 protes-worker
}
trap restore EXIT

COMPOSE_FILE="${COMPOSE_FILE}:tests/smoke/delayed.yaml" \
  docker compose up -d --no-build --no-deps --wait --wait-timeout 300 protes-worker

# Polls of tasks that don't exist, due in an hour (never in this test; when
# due, they do nothing, as they can't claim a stored task)
docker compose exec -T protes-worker python -c "
from pro_tes.tasks.track_task_progress import task__track_task_progress as poll
for i in range(${held}):
    poll.apply_async(
        kwargs={
            'worker_id': f'delayed-smoke-{i}',
            'remote_host': 'http://fake-tes:8080',
            'remote_base_path': '',
            'remote_task_id': 'none',
            'poll': f'delayed-smoke-{i}',
        },
        countdown=3600,
    )
"
# Time for the broker to deliver them, if it would
sleep 5

auth="$(docker compose exec -T fake-tes python -c \
  "import json, urllib.request; \
  print(json.load(urllib.request.urlopen( \
  'http://localhost:8080/oidc/token?sub=alice'))['access_token'])")"
request() {
  curl --silent --show-error --fail --output "${body}" \
    --header 'Accept: application/json' \
    --header "Authorization: Bearer ${auth}" "$@"
}

start="$(date +%s)"
request -X POST --header 'Content-Type: application/json' \
  --data '{"name": "delayed", "executors": [{"image": "alpine", "command": ["true"]}]}' \
  "${api}/tasks"
id="$(jq -r .id "${body}")"
# The app stores the state that the backend answers when it creates the
# task (already `COMPLETE`), but only a poll stores the logs
tracked=false
while [ $(($(date +%s) - start)) -le "${max_wait}" ]; do
  request "${api}/tasks/${id}?view=FULL"
  if jq -e '.state == "COMPLETE" and (.logs[0].logs[0].stdout | type) == "string"' \
      "${body}" > /dev/null; then
    tracked=true
    break
  fi
  sleep 1
done
if [ "${tracked}" != true ]; then
  echo "::error::Task ${id} not tracked to its end within ${max_wait} seconds: polls held by the worker block it"
  cat "${body}"
  exit 1
fi
echo "Task ${id} tracked to its end after $(($(date +%s) - start)) seconds"

# The worker holds none of the scheduled polls
inspect="$(docker compose exec -T protes-worker sh -c \
  'celery --app pro_tes.celery_worker inspect scheduled --json --timeout 10 --destination "celery@${HOSTNAME}"')"
if ! jq -e 'length == 1 and ([.[] | length] | add) == 0' <<< "${inspect}" \
    > /dev/null; then
  echo "::error::The worker holds scheduled polls (or didn't answer), expected none"
  echo "${inspect}"
  exit 1
fi

# proTES's queue is a quorum queue
queues="$(docker compose exec -T rabbitmq rabbitmqctl list_queues --quiet \
  --no-table-headers name type)"
if ! grep -Eq '^protes[[:space:]]+quorum$' <<< "${queues}"; then
  echo "::error::No quorum queue 'protes' in RabbitMQ"
  echo "${queues}"
  exit 1
fi
