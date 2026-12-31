#!/usr/bin/env bash
# Integration test of the opt-in plugins in proTES' image that add executors to
# tasks, at Funnel, after `check.sh`: restarts proTES and the Celery worker
# with the plugins offered as presets (`plugins.yaml`), as an operator would
# switch them on, and checks tasks without a preset (unchanged), measured
# usage (`tes.metrics.usage`: the values that the collector reports reach the
# usage record) and the count of repeated tasks (`tes.cache.tasks`: Funnel
# hashes the inputs, and the second of two equal tasks counts as a repeat). The
# owner never sees the logs of the added executors. Run it from the repository
# root, with the base URL of the TES API as argument; needs curl, jq and docker
# compose (with `COMPOSE_FILE` set as for `up`). Leaves proTES with the plugins.
set -euo pipefail

api="$1"
backend=http://funnel:8000
# shellcheck disable=SC2034  # read by `lib.sh`
backend_api="${backend}"
# shellcheck source=tests/integration/lib.sh
. "$(dirname "$0")/lib.sh"

# The app refuses to start if it can't load an offered plugin
export COMPOSE_FILE="${COMPOSE_FILE}:tests/integration/plugins.yaml"
docker compose up -d --no-build --no-deps --wait --wait-timeout 300 \
  protes protes-worker
auth="$(fake_token)"

# Create a task on Funnel, with a preset (none if empty); the command is a
# shell script. The input is any file that Funnel can download in the Compose
# network and that stays the same. The identifier is in `${id}`
create() {
  local task
  task="$(jq -n --arg backend "${backend}" --arg preset "$1" \
    --arg image "${image}" --arg script "$2" '{
      name: "integration-plugins",
      tags: ({"gateway.backends":
          ({type: "allow", backends: [$backend]} | tojson)}
        + if $preset == "" then {} else {"gateway.pipeline": $preset} end),
      inputs: [{path: "/data/in.json", type: "FILE",
        url: "http://fake-tes:8080/oidc/.well-known/openid-configuration"}],
      outputs: [{path: "/data/out.txt", type: "FILE",
        url: "file:///tmp/protes-integration/funnel/plugins/out.txt"}],
      resources: {cpu_cores: 1, ram_gb: 1},
      executors: [{image: $image, command: ["sh", "-c", $script]}]
    }')"
  check POST /tasks 200 '.id | length > 0' "${task}"
  id="$(jq -r .id "${body}")"
}

# Check that a complete task shows its owner the log of the user's executor
# only, and that Funnel ran a number of executors
check_logs() {
  await_state "$1" COMPLETE
  check GET "/tasks/$1?view=FULL" 200 '
    (.logs[0].logs | length == 1)
    and .logs[0].logs[0].exit_code == 0
    and (.logs[0].logs[0].stdout | contains("integration-user"))'
  local count
  count="$(backend_task "$(backend_task_id)" BASIC | jq '.executors | length')"
  if [ "${count}" != "$2" ]; then
    echo "::error::${backend}: task $1 has ${count} executors there, expected $2"
    return 1
  fi
}

# Sum of a daily count of `tes.cache.tasks`, as the docs read it
counted() {
  limited docker compose exec -T mongodb mongosh --quiet taskStore --eval "
    db.plugin_store.find({
      ns: 'foca-plugin-tes-cache-tasks', key: /^report:.*:$1\$/
    }).toArray().reduce((sum, entry) => sum + entry.n, 0)"
}

script='cat /data/in.json > /data/out.txt; echo integration-user'

echo "${backend}: a task without a preset"
create "" "${script}"
check_logs "${id}" 1
check GET "/tasks/${id}/usage" 200 '.measured == null'

echo "${backend}: a task of the preset measured"
create measured "${script}; i=0; while [ \$i -lt 300000 ]; do i=\$((i+1)); done"
check_logs "${id}" 3
check GET "/tasks/${id}/usage" 200 '
  .measured.measured == "reported by the task"
  and .measured.complete
  and .measured.cpu_seconds > 0
  and (.measured.executors | map(.executor) == [1])'

echo "${backend}: two equal tasks of the preset count-repeats"
hashed="$(counted hashed)"
repeats="$(counted repeats)"
for _ in 1 2; do
  create count-repeats "${script}"
  check_logs "${id}" 2
done
if [ "$(counted hashed)" != $((hashed + 2)) ] \
    || [ "$(counted repeats)" -le "${repeats}" ]; then
  echo "::error::${backend}: $(counted hashed) tasks hashed (before: ${hashed}), $(counted repeats) repeats (before: ${repeats})"
  exit 1
fi

echo "${backend}: test of the opt-in plugins passed"
