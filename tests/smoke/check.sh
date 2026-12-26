#!/usr/bin/env bash
# Smoke test of proTES started with the Compose override of this directory
# (`compose.yaml`): relays a task to the fake TES backends, which complete it
# right away, waits until the Celery worker has tracked it (via RabbitMQ) to
# the end, and checks the other endpoints and access control, with access
# tokens of the fake identity provider; then runs the checks of deployed
# instances (`deployment.sh`) against it. Run it from the repository root,
# with the base URL of the TES API as argument (default
# `http://localhost:8080/ga4gh/tes/v1`); needs curl, jq and docker compose
# (with `COMPOSE_FILE` set as for `up`, to query the fake backend).
set -euo pipefail

api="${1:-http://localhost:8080/ga4gh/tes/v1}"
body="$(mktemp)"
trap 'rm -f "${body}"' EXIT

# Get an access token of a user from the fake identity provider
token() {
  docker compose exec -T fake-tes python -c \
    "import json, urllib.request; \
    print(json.load(urllib.request.urlopen( \
    'http://localhost:8080/oidc/token?sub=$1'))['access_token'])"
}
# Access token of the requests of `check` (none if empty)
auth="$(token alice)"

# Request a path, with an optional JSON body; check the status and that the
# JSON response matches a jq filter
check() {
  local method="$1" path="$2" status="$3" filter="$4" data="${5:-}" actual
  local args=(--silent --show-error --output "${body}"
    --write-out '%{http_code}' -X "${method}"
    --header 'Accept: application/json')
  if [ -n "${auth}" ]; then
    args+=(--header "Authorization: Bearer ${auth}")
  fi
  if [ -n "${data}" ]; then
    args+=(--header 'Content-Type: application/json' --data "${data}")
  fi
  actual="$(curl "${args[@]}" "${api}${path}")"
  if [ "${actual}" != "${status}" ] \
      || ! jq -e "${filter}" "${body}" > /dev/null; then
    echo "::error::${method} ${path}: status ${actual}, expected ${status} and ${filter}"
    cat "${body}"
    return 1
  fi
}

check GET /service-info 200 '.gateway.plugins_url == "/ga4gh/tes/v1/plugins"'
check GET /service-info 200 '.type.version == "1.1.0"'
check GET /plugins 200 '.tag_prefix == "gateway."'
# Wait until a task (the first argument) has a state (the second one)
await_state() {
  local state=""
  for _ in $(seq 60); do
    check GET "/tasks/$1?view=MINIMAL" 200 '.state != null'
    state="$(jq -r .state "${body}")"
    [ "${state}" = "$2" ] && return
    sleep 1
  done
  echo "::error::Task $1 not $2, but ${state}"
  return 1
}
# TES 1.0 and 1.1: the first backend (TES 1.0) rejects fields of TES 1.1, so a
# task with fields that can be dropped only reaches it without them, and is
# served with them
check POST /tasks 200 '.id | length > 0' \
  '{"name": "smoke", "tags": {"smoke.key": "a,b"},
    "inputs": [{"content": "a", "path": "/a", "streamable": true}],
    "outputs": [{"url": "s3://b/c", "path": "/c", "path_prefix": "/"}],
    "resources": {"backend_parameters": {"VmSize": "small"}},
    "executors": [{"image": "alpine", "command": ["true"], "ignore_error": false}]}'
id="$(jq -r .id "${body}")"
await_state "${id}" COMPLETE
check GET "/tasks/${id}?view=FULL" 200 \
  '.name == "smoke" and .tags["gateway.backend"] == "http://fake-tes-10:8080" and .logs[0].metadata.forwarded_to == null and .inputs[0].streamable == true and .outputs[0].path_prefix == "/" and (.logs[0].logs[0].stdout | contains("fake stderr")) and (.logs[0].logs[0] | has("stderr") | not)'
# Tasks that TES 1.0 can't express go to the backend of TES 1.1, which serves
# a field that the TES specification doesn't have: it is tracked all the same,
# and the field isn't served
needs_11='"executors": [{"image": "alpine", "command": ["true"], "ignore_error": true}]'
check POST /tasks 200 '.id | length > 0' "{${needs_11}}"
id_11="$(jq -r .id "${body}")"
await_state "${id_11}" COMPLETE
check GET "/tasks/${id_11}?view=FULL" 200 \
  '.tags["gateway.backend"] == "http://fake-tes:8080" and .executors[0].ignore_error == true and (has("author") | not)'
# ... and are rejected if the client chooses only the other one
check POST /tasks 400 '.detail | contains("ignore_error")' \
  "{${needs_11}, \"tags\": {\"gateway.backends\":
    \"{\\\"type\\\": \\\"allow\\\", \\\"backends\\\": [\\\"http://fake-tes-10:8080\\\"]}\"}}"
# A backend with an API path of its own (`api_path`, as for TESP): tasks are
# created, tracked and canceled there
only_v1='"tags": {"gateway.backends":
    "{\"type\": \"allow\", \"backends\": [\"http://fake-tes-v1:8080\"]}"'
check POST /tasks 200 '.id | length > 0' \
  "{${only_v1}}, \"executors\": [{\"image\": \"alpine\", \"command\": [\"true\"]}]}"
id_v1="$(jq -r .id "${body}")"
await_state "${id_v1}" COMPLETE
check GET "/tasks/${id_v1}?view=FULL" 200 \
  '.tags["gateway.backend"] == "http://fake-tes-v1:8080"'
check POST /tasks 200 '.id | length > 0' \
  "{${only_v1}, \"fake.hold\": \"true\"}, \"executors\": [{\"image\": \"alpine\", \"command\": [\"true\"]}]}"
held_v1="$(jq -r .id "${body}")"
await_state "${held_v1}" RUNNING
check POST "/tasks/${held_v1}:cancel" 200 '. == {}'
await_state "${held_v1}" CANCELED
# A backend that requires an API key instead of tokens (`auth: api_key`, as
# for Poiesis): the app creates and cancels the task with the key of the
# variable, the worker tracks it with the key of the file
# (`compose.yaml`); the key is neither in the task nor in the logs
api_key="$(cat "$(dirname "$0")/api-key.txt")"
only_key='"tags": {"gateway.backends":
    "{\"type\": \"allow\", \"backends\": [\"http://fake-tes-key:8080\"]}"'
check POST /tasks 200 '.id | length > 0' \
  "{${only_key}, \"fake.hold\": \"true\"}, \"executors\": [{\"image\": \"alpine\", \"command\": [\"true\"]}]}"
held_key="$(jq -r .id "${body}")"
await_state "${held_key}" RUNNING
check POST "/tasks/${held_key}:cancel" 200 '. == {}'
await_state "${held_key}" CANCELED
check GET "/tasks/${held_key}?view=FULL" 200 \
  ".tags[\"gateway.backend\"] == \"http://fake-tes-key:8080\" and (tostring | contains(\"${api_key}\") | not)"
if docker compose logs protes protes-worker 2>&1 | grep -qF "${api_key}"; then
  echo "::error::The API key of fake-tes-key is in the logs of the app or the worker"
  exit 1
fi
# The logs of TES instances, in the view `FULL` only
check GET "/tasks/${id_11}?view=FULL" 200 \
  '.logs[0].logs[0].stdout == "fake stdout" and .logs[0].logs[0].stderr == "fake stderr" and .logs[0].system_logs == ["fake system log"]'
check GET "/tasks/${id_11}?view=BASIC" 200 \
  '(.logs[0].logs[0] | has("stdout") | not) and (.logs[0] | has("system_logs") | not)'
# List filters
check GET '/tasks?view=MINIMAL' 200 "any(.tasks[]; .id == \"${id}\")"
check GET '/tasks?view=MINIMAL&state=COMPLETE' 200 "any(.tasks[]; .id == \"${id}\")"
check GET '/tasks?view=MINIMAL&state=RUNNING' 200 "all(.tasks[]; .id != \"${id}\")"
check GET '/tasks?view=MINIMAL&tag_key=smoke.key&tag_value=a%2Cb' 200 \
  "any(.tasks[]; .id == \"${id}\")"
check GET '/tasks?view=MINIMAL&tag_key=smoke.key&tag_value=a' 200 \
  "all(.tasks[]; .id != \"${id}\")"
check GET '/tasks?view=MINIMAL&tag_key=smoke.other&tag_value=a%2Cb' 200 \
  "all(.tasks[]; .id != \"${id}\")"
check GET '/tasks?view=MINIMAL&tag_key=gateway.backend&tag_value=http://fake-tes:8080' 200 \
  "any(.tasks[]; .id == \"${id_11}\") and all(.tasks[]; .id != \"${id}\")"
# Canceled tasks are `CANCELING` until their backend reports the final state
check POST "/tasks/${id}:cancel" 200 '. == {}'
check POST /tasks 200 '.id | length > 0' \
  '{"tags": {"fake.hold": "true"}, "executors": [{"image": "alpine", "command": ["true"]}]}'
held="$(jq -r .id "${body}")"
await_state "${held}" RUNNING
check POST "/tasks/${held}:cancel" 200 '. == {}'
check GET "/tasks/${held}?view=MINIMAL" 200 '.state == "CANCELING" or .state == "CANCELED"'
await_state "${held}" CANCELED
# Tasks that a backend holds in `INITIALIZING` for longer than
# `max_initializing_time` (`config.yaml`) are canceled there, and fail with a
# system log saying why
check POST /tasks 200 '.id | length > 0' \
  '{"tags": {"fake.hold": "INITIALIZING", "gateway.backends":
    "{\"type\": \"allow\", \"backends\": [\"http://fake-tes:8080\"]}"},
    "executors": [{"image": "alpine", "command": ["true"]}]}'
stuck="$(jq -r .id "${body}")"
await_state "${stuck}" INITIALIZING
await_state "${stuck}" SYSTEM_ERROR
check GET "/tasks/${stuck}?view=FULL" 200 \
  '.logs[-1].system_logs[-1] | contains("max_initializing_time")'
# ... as are tasks held in `QUEUED` (`max_queued_time`)
check POST /tasks 200 '.id | length > 0' \
  '{"tags": {"fake.hold": "QUEUED", "gateway.backends":
    "{\"type\": \"allow\", \"backends\": [\"http://fake-tes:8080\"]}"},
    "executors": [{"image": "alpine", "command": ["true"]}]}'
queued="$(jq -r .id "${body}")"
await_state "${queued}" QUEUED
await_state "${queued}" SYSTEM_ERROR
check GET "/tasks/${queued}?view=FULL" 200 \
  '.logs[-1].system_logs[-1] | contains("max_queued_time")'
# A stuck task whose cancel the backend (of TES 1.0) refuses may still run
# there: it is `CANCELING`, and tracked on until `max_cancel_time`
# (`config.yaml`), then `SYSTEM_ERROR`; the backend still has it
check POST /tasks 200 '.id | length > 0' \
  '{"tags": {"fake.hold": "QUEUED", "fake.cancel": "refuse", "gateway.backends":
    "{\"type\": \"allow\", \"backends\": [\"http://fake-tes-10:8080\"]}"},
    "executors": [{"image": "alpine", "command": ["true"]}]}'
refused="$(jq -r .id "${body}")"
await_state "${refused}" CANCELING
await_state "${refused}" SYSTEM_ERROR
check GET "/tasks/${refused}?view=FULL" 200 \
  '.logs[-1].system_logs[-1] | contains("max_queued_time") and contains("max_cancel_time")'
check GET "/tasks/${refused}?view=BASIC" 200 \
  '.tags["gateway.backend"] == "http://fake-tes-10:8080"'
refused_remote="$(jq -r '.tags["gateway.backend_task_id"]' "${body}")"
docker compose exec -T fake-tes-10 python -c \
  "import json, sys, urllib.request; \
  task = json.load(urllib.request.urlopen(sys.argv[1])); \
  assert task['state'] == 'QUEUED', task" \
  "http://localhost:8080/ga4gh/tes/v1/tasks/${refused_remote}"
# Unknown tasks are forbidden, as tasks of others are
check GET /tasks/UNKNWN 403 '.status == 403'
# Access control: no token (but the service info is public), no role, other
# users and admins (only owners see and cancel tasks)
auth=""
check GET /service-info 200 '.type.artifact == "tes"'
check GET /tasks 401 '.status == 401'
check GET /plugins 401 '.status == 401'
# A user without a role lists only her own tasks (none), and can't list
# plugins or create tasks
auth="$(token eve)"
check GET /tasks 200 '.tasks | length == 0'
check GET /plugins 403 '.status == 403'
check POST /tasks 403 '.status == 403' '{"executors": [{"image": "alpine", "command": ["true"]}]}'
auth="$(token bob)"
check GET '/tasks?view=MINIMAL' 200 "all(.tasks[]; .id != \"${id}\")"
check GET "/tasks/${id}" 403 '.status == 403'
check POST "/tasks/${id}:cancel" 403 '.status == 403'
auth="$(token admin)"
check GET "/tasks/${id}" 403 '.status == 403'
# A service client (`config.yaml`) creates a task with its own token, for its
# own audience, and owns it; the task goes to the fake backend that requires
# proTES' token, so proTES relays it with its own. Users and the client don't
# see each other's tasks, and tokens of users for the client's audience are
# rejected as invalid
auth="$(docker compose exec -T fake-tes python -c \
  "import base64, json, sys, urllib.request; \
  sys.path.insert(0, '/smoke'); \
  from fake_tes import SERVICE_CLIENT_ID as ID, SERVICE_CLIENT_SECRET as SECRET; \
  basic = base64.b64encode(f'{ID}:{SECRET}'.encode()).decode(); \
  request = urllib.request.Request('http://localhost:8080/oidc/token', \
    data=b'grant_type=client_credentials', headers={'Authorization': f'Basic {basic}'}); \
  print(json.load(urllib.request.urlopen(request))['access_token'])")"
check POST /tasks 200 '.id | length > 0' \
  '{"tags": {"fake.hold": "true", "gateway.backends":
    "{\"type\": \"allow\", \"backends\": [\"http://fake-tes:8080\"]}"},
    "executors": [{"image": "alpine", "command": ["true"]}]}'
client_task="$(jq -r .id "${body}")"
await_state "${client_task}" RUNNING
check GET "/tasks/${client_task}?view=FULL" 200 \
  '.tags["gateway.backend"] == "http://fake-tes:8080"'
check GET '/tasks?view=MINIMAL' 200 \
  "any(.tasks[]; .id == \"${client_task}\") and all(.tasks[]; .id != \"${id}\")"
check GET "/tasks/${id}" 403 '.status == 403'
check POST "/tasks/${client_task}:cancel" 200 '. == {}'
await_state "${client_task}" CANCELED
# The service client gets one backend per request (`single_attempt` in
# `config.yaml`): the first backend refuses the task, so proTES answers `503`
# without trying the others; the retry of the same task (the same tag value,
# new per run) skips that backend and goes to the next one
retried="{\"tags\": {\"fake.refuse\": \"1.0\", \"smoke_task_id\": \"retry-$(date +%s%N)\"},
  \"executors\": [{\"image\": \"alpine\", \"command\": [\"true\"]}]}"
check POST /tasks 503 '.status == 503' "${retried}"
check POST /tasks 200 '.id | length > 0' "${retried}"
retried_task="$(jq -r .id "${body}")"
check GET "/tasks/${retried_task}?view=FULL" 200 \
  '.tags["gateway.backend"] == "http://fake-tes:8080" and .tags["gateway.attempts"] == "1"'
auth="$(token alice)"
check GET '/tasks?view=MINIMAL' 200 "all(.tasks[]; .id != \"${client_task}\")"
check GET "/tasks/${client_task}" 403 '.status == 403'
# Users keep the failover: the same refusal sends their task to the next
# backend in the same request
check POST /tasks 200 '.id | length > 0' "${retried}"
failed_over="$(jq -r .id "${body}")"
check GET "/tasks/${failed_over}?view=FULL" 200 \
  '.tags["gateway.backend"] == "http://fake-tes:8080" and .tags["gateway.attempts"] == "2"'
auth="$(token 'alice&client_id=smoke-engine&aud=smoke-engine')"
check GET /tasks 401 '.status == 401'
# ... by proTES, not by the identity provider: the same user's token of the
# client for proTES' audience is accepted
auth="$(token 'alice&client_id=smoke-engine')"
check GET '/tasks?view=MINIMAL' 200 "all(.tasks[]; .id != \"${client_task}\")"
# The fake backend got the task (and those of earlier runs, if not
# restarted), with the access token of proTES (which it requires); listed
# with a token of proTES' client
docker compose exec -T fake-tes python -c \
  "import base64, json, sys, urllib.request; \
  sys.path.insert(0, '/smoke'); \
  from fake_tes import CLIENT_ID, CLIENT_SECRET; \
  basic = base64.b64encode(f'{CLIENT_ID}:{CLIENT_SECRET}'.encode()).decode(); \
  request = urllib.request.Request('http://localhost:8080/oidc/token', \
    data=b'grant_type=client_credentials', headers={'Authorization': f'Basic {basic}'}); \
  token = json.load(urllib.request.urlopen(request))['access_token']; \
  request = urllib.request.Request('http://localhost:8080/ga4gh/tes/v1/tasks', \
    headers={'Authorization': f'Bearer {token}'}); \
  tasks = json.load(urllib.request.urlopen(request))['tasks']; \
  assert tasks and all(task['state'] in ('COMPLETE', 'CANCELED') for task in tasks), tasks"
# The checks of deployed instances (`deployment.sh`), over plain HTTP here,
# so that its access checks are known to pass where they should; it repeats
# some of the checks above, as it runs on its own against deployments. The
# tokens are fetched first, so that a failure stops the test
user_token="$(token alice)"
no_role_token="$(token eve)"
TOKEN="${user_token}" OTHER_TOKEN="${no_role_token}" ALLOW_HTTP=true \
  "$(dirname "$0")/deployment.sh" "${api}"
echo "Smoke test passed"
