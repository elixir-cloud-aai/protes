# API

proTES implements the [GA4GH Task Execution Service (TES)
API](https://github.com/ga4gh/task-execution-schemas), version 1.1
([specification](https://github.com/elixir-cloud-aai/protes/blob/dev/pro_tes/api/20221114.117cd92.task_execution_service.openapi.yaml)),
at `/ga4gh/tes/v1/`. A deployment's Swagger UI (`/ga4gh/tes/v1/ui/`) shows
the endpoints and lets you try them; the specification is served at
`/ga4gh/tes/v1/openapi.json`. All endpoints except `GET /service-info`, the
specification and the Swagger UI require an access token (see [Access
control](access-control.md)).

| Endpoint | Description |
| --- | --- |
| `GET /service-info` | The service info of the deployment (see [Service info](configuration.md#service-info)). |
| `POST /tasks` | Create a task: proTES forwards it to a TES instance (see [Tasks](#tasks)) and returns its own identifier of the task. |
| `GET /tasks` | List the caller's tasks, newest first, one page at a time (`page_size`, at most `max_page_size` of the [config](configuration.md#tasks), and `max_page_size_full` tasks, of at most `max_page_bytes_full` bytes, for the view `FULL`; `page_token` from `next_page_token` of the previous page, which is empty on the last page), optionally only those whose name starts with `name_prefix` (taken literally; matched against the name of the task as submitted, before plugins may have renamed it), by `state`, or by tags (`tag_key` and `tag_value`, in pairs, taken literally: a key without a value, or with an empty one, matches any value of that tag; a task must match all pairs; more values than keys are rejected with `400 Bad Request`; needs MongoDB 5.0 or later). |
| `GET /tasks/{id}` | Get a task of the caller, with its state as last tracked from the TES instance. |
| `GET /tasks/{id}/provenance` | proTES extension: get the provenance of a task, for its owner only (see [Provenance](#provenance)). |
| `GET /usage` | proTES extension: get the resources that the caller's tasks used, and anonymous totals over all tasks for admins, if accounting is enabled (see [Usage](#usage)). |
| `GET /plugins` | proTES extension (FOCA's plugin listing): list the plugins and presets that the caller may choose for its tasks, and the limits, for users; the default pipeline only for callers who may choose pipelines (see [Choices of clients](plugins.md#choices-of-clients)). |
| `GET /plugins/{plugin_id}` | proTES extension: describe a plugin that the caller may choose (`404 Not Found` otherwise). |
| `POST /tasks/{id}:cancel` | Cancel a task of the caller that has not finished yet (also in state `UNKNOWN`, e.g., not tracked yet), at the TES instance that runs it; the task is then in state `CANCELING` until the TES instance reports its final state (usually `CANCELED`), or answers that it no longer has the task (`404` or `410`; then `CANCELED`). Meanwhile, the task stays `CANCELING`, also while the TES instance is unavailable, until the first poll after `polling.max_cancel_time` seconds (default 3600; then `SYSTEM_ERROR`, and it is no longer tracked; see [Task tracking](operations.md#task-tracking)); finished tasks are left as they are, also tasks that finish while they are canceled (their final state is kept), and tasks that the TES instance refuses to cancel as they have finished there (`200`; proTES stores their final state with the next poll). Tasks already `CANCELING` are left as they are too (`200`), also those that proTES canceled itself as they were stuck at their TES instance (see [Task tracking](operations.md#task-tracking)). If a TES instance refuses to cancel a task that it hasn't finished, the task stays as it is (`502 Bad Gateway`). Unfinished tasks whose identifier at their TES instance is unknown (e.g., while they are being forwarded, or if forwarding failed unexpectedly) can't be canceled (`409 Conflict`). |

Only the owner of a task, the user or [service
client](access-control.md#service-clients) who created it, can read and
cancel it (see [Task ownership](access-control.md#task-ownership)), not
admins. FOCA's permissions API (`/admin/access-control/permissions`) is
off (see [Permissions API](access-control.md#permissions-api)).

`GET /tasks` and `GET /tasks/{id}` return the views `MINIMAL` (the default;
identifier and state), `BASIC` (without the contents of inputs, the system
logs and the executors' standard output and error) and `FULL` (`view`), as
the TES specification describes. The view `FULL` has the logs of the TES
instance once the task has finished, as proTES gets them once then: earlier, it
has none, and if that one request fails (also for responses over
`custom.tes.max_response_size`, 10 MiB by default), the task
stays without them. The final state appears together with them, once the
TES instance reports it in both views (see [Task
tracking](operations.md#task-tracking)). If the logs of the executors are
missing although the task finished, it may be that a plugin that hides some of them
couldn't check them (see [Executor logs that no plugin could
judge](plugins.md#executor-logs-that-no-plugin-could-judge)). Only if proTES'
database failed right
when the task finished, logs and outputs may follow later, or be missing if the
TES instance no longer serves them (see [Unfinished ends of
tasks](operations.md#unfinished-ends-of-tasks)). proTES
stores at most `max_log_size` of them per task, and keeps the end of longer ones
(see [Tasks](configuration.md#tasks)). Times are in UTC, in RFC 3339 format.
`creation_time` is when proTES received the task. Once proTES has stored the
logs of the finished task from its TES instance, `start_time` and `end_time`
of each task log are those that the TES instance reports (left out if it
reports none; times without time zone count as UTC, and times at the ends of
the range of dates that can't be expressed in UTC keep their offset), as are
the times of the executors' logs. Until then, the first task log has when proTES received the
task (`start_time`) and forwarded it to the TES instance (`end_time`); so do
tasks that finished without these logs (e.g., canceled tasks that the TES
instance no longer had, tasks set to `SYSTEM_ERROR` by proTES, or tasks
whose logs couldn't be stored), and tasks that earlier versions finished.

## Tasks

For `POST /tasks`, proTES:

1. stores the task as received, with a new identifier
   (see [Tasks](configuration.md#tasks) for its format) and its
   `creation_time` (tasks that set `creation_time`, which the TES
   specification marks read-only, are rejected with `400 Bad Request`, as
   are tasks with credentials in the URLs of inputs or outputs, unless
   proTES is configured to remove them, and tasks with a path over 4096
   bytes (the value of `PATH_MAX` on Linux; `path` of inputs and outputs, `path_prefix`,
   `volumes`, and `workdir`, `stdin`, `stdout` and `stderr` of executors);
   tasks with inline contents of inputs over `max_inline_content` are
   rejected with `413 Content Too Large`: see
   [Tasks](configuration.md#tasks));
2. runs the pipeline of [plugins](plugins.md), which may change the task
   and select the TES instances to try and their order (by default, in random
   order; routing by the distance to the input data and FOCA's ordered
   failover need an explicit pipeline, see [Plugins](plugins.md#pipelines));
   a plugin may reject the task (with
   its status, e.g., `403 Forbidden`), a step whose plugins all fail fails
   the request (`500 Internal Server Error`), tasks without TES instances
   fail with `503 Service Unavailable`, tasks that no selected TES instance can
   run unchanged (see [TES versions](tes-versions.md)) with `400 Bad Request`,
   and tasks whose inline contents
   plugins make too large with `413 Content Too Large`; none of these is
   kept;
3. forwards the task to the first of these TES instances that accepts it,
   after the plugins of the `forward` phase, and returns its own identifier
   of the task (plugins may change the response); if no TES instance
   accepts it (within `plugins.defaults.forward_timeout`), the request fails
   with `503 Service Unavailable`, and the task is not kept (it is deleted,
   with its owner's roles on it; if that fails, it is kept as
   `SYSTEM_ERROR`). Each TES instance gets its own copy of
   the task, in its TES version (see [TES versions](tes-versions.md)), without
   tags under `gateway.`, with the credentials
   of proTES for it (see [Credentials of TES
   instances](access-control.md#credentials-of-tes-instances)), in a single
   request; the next TES instance is tried only if a TES instance
   certainly did not accept the task, e.g., it answered with a client
   error (4xx), or with `503 Service Unavailable` (the statuses of
   `refusal_statuses` of its entry; see [TES
   instances](configuration.md#tes-instances)). If a TES instance may have
   accepted it without confirming it (e.g., the response timed out, or it
   answered with another server error, such as `500`, `502` or `504`), the
   task is not sent to other TES instances, its state is set to
   `SYSTEM_ERROR`, and the request fails with `502 Bad Gateway`: the task
   may run at that TES instance, but proTES can neither track nor cancel
   it. Tasks of the service clients listed in
   `custom.controllers.post_task.single_attempt.clients` go to the first
   TES instance only: if it doesn't accept the task, the request fails with
   `503 Service Unavailable`, and, with `task_tag` set, retries of the task
   skip it (see [One TES
   instance per request](configuration.md#one-tes-instance-per-request)).
   Once a TES instance accepted the task, proTES stores the task with
   its TES instance and the remote identifier, and then with the state that
   the TES instance reports for it (it stays `UNKNOWN` if the state can't
   be got, or if the task has finished already, until the first poll, which
   stores its final state with its logs and outputs);
4. tracks the task at the TES instance in the background (a Celery worker
   polls its state until it has finished; see [Tasks](configuration.md#tasks)),
   and updates its state and logs; it gets the finished task once in the view
   `FULL`, for the logs of the TES instance. If the TES instance keeps
   answering that it no longer has the task (`404` or `410`) for
   `polling.max_gone_time` seconds (default 3600), the task is set to
   `SYSTEM_ERROR`, with a system log saying so, and no longer tracked; so is
   a task that the TES instance keeps reporting as `QUEUED` or
   `INITIALIZING` for `polling.max_queued_time` or
   `polling.max_initializing_time` seconds (default 3600 each), which is
   also canceled there; if that cancel fails while the task is still
   stuck there, or the TES instance accepts it but reports the task as
   moved on, the task is `CANCELING` instead, and tracked on as a task
   that its owner canceled (see [Task
   tracking](operations.md#task-tracking)).

proTES keeps the task as received (`task_original`) as well as the task as
forwarded; the TES instance and the remote identifier of the task are in its
gateway tags (`gateway.backend` and `gateway.backend_task_id`, see below).
Since the move to plugins, proTES no longer records them in the logs of tasks
(`logs[].metadata.forwarded_to`, an array of objects in the string map
`metadata`, which the TES specification doesn't allow), and serves tasks
stored by earlier versions without them (see
[Upgrading](upgrading.md#forwards-in-task-logs)).

## Gateway tags

proTES adds tags to each new task (FOCA's gateway tags, under the reserved
prefix `plugins.tags.prefix`, `gateway.` by default), served with the task in
the views `BASIC` and `FULL`, besides the client's own tags:

| Tag | Value | Added |
| --- | --- | --- |
| `gateway.pipeline_source` | `default`, `preset:<name>` or `client` | when the task is stored |
| `gateway.pipeline_hash` | `sha256:` hash of the resolved pipeline | when the task is stored |
| `gateway.plugins` | the plugins that ran in the `request` and `route` phases, as `id@version`, comma-separated | when the task is stored |
| `gateway.provenance` | the path of the task's provenance (`/ga4gh/tes/v1/tasks/<id>/provenance`) | when the task is stored |
| `gateway.backend` | the URL of the TES instance that accepted the task (or may have) | after forwarding |
| `gateway.backend_task_id` | the identifier of the task at that TES instance, if it accepted it | after forwarding |
| `gateway.forwarded_at` | when the task was sent to it (RFC 3339, UTC) | after forwarding |
| `gateway.attempts` | the number of attempts to forward the task; an instance counts twice if proTES sent a refused task there again without a plugin's changes | after forwarding |
| `gateway.route` | the last attempts as compact JSON (`url`, `outcome`, `reason`, and `retry_of` if it repeats a refused attempt, left out otherwise) | after forwarding |
| `gateway.route_truncated` | `true` if `gateway.route` leaves out attempts | after forwarding |

Tracking a task doesn't change its tags. If tags can't be built (an
internal error, which is logged), the task is created without them; its
provenance is stored nevertheless.

Clients can't set these tags (`400 Bad Request`; only `gateway.backends`,
and `gateway.pipeline` if enabled, are theirs, see
[Plugins](plugins.md#choices-of-clients)), and plugins can't change them.
TES instances get tasks without any tag under the prefix; those that get
the identity of submitters get it as tags under `submitter.` (see [User
identity at TES instances](access-control.md#user-identity-at-tes-instances)),
and tags of clients under `submitter.` are never relayed. Clients that
submit a fetched task again drop the tags under the prefix first, except
their own choices. Tasks created by earlier versions have none.

## Provenance

`GET /tasks/{id}/provenance` (a proTES extension) returns the provenance of
a task: the record that FOCA's plugin engine made when the task was created
and forwarded (see [Task provenance](operations.md#task-provenance)), with
the builds of the plugins that ran (`builds`, by build hash) and the
resolved pipeline (`pipeline.resolved`), e.g., shortened:

```json
{
  "engine": {"foca": "0.25.0", "plugin_api": 1,
             "app": {"name": "proTES", "version": "{{ version }}"}},
  "request_id": "4f3c...",
  "pipeline": {"source": "default", "preset": null, "requested": null,
               "resolved": [{"id": "route", "alternatives": ["..."]}],
               "resolved_hash": "sha256:9a1e..."},
  "plugins": {"sha256:77b0...": "foca.routing.ordered"},
  "builds": {"sha256:77b0...": {"id": "foca.routing.ordered",
                                "distribution": "foca", "version": "0.25.0"}},
  "executions": [{"step": "route", "phase": "route", "outcome": "ok"}],
  "route": {"candidates_in": ["https://tes.example.org"],
            "candidates_out": ["https://tes.example.org"]},
  "selection": null,
  "attempts": [{"number": 1, "backend": "https://tes.example.org",
                "outcome": "accepted", "reason": null, "retry_of": null,
                "remote_id": "task-1",
                "started_at": "2026-10-31T09:00:00.020Z", "duration_ms": 80.1}],
  "final_reason": null
}
```

In `attempts`, `retry_of` is the number of the refused attempt that this one
repeats at the same TES instance, without a plugin's changes; `null` for all
others.

Only the owner of the task may get it; every other caller gets `403
Forbidden`, also admins and for unknown tasks, as for `GET /tasks/{id}`
(see [Access control](access-control.md#task-ownership)); requests
without a valid access token get `401 Unauthorized`. Tasks without
provenance (e.g., created by earlier versions) give `404 Not Found`. The
record holds no inputs, logs, IP addresses, tokens, header values or
claims: plugins' changes are recorded as paths and hashes only.

## Usage

`GET /usage` (a proTES extension) returns the resources that tasks used, as
recorded when they finished, if [accounting of resource
usage](configuration.md#accounting-of-resource-usage) is enabled. Every
authenticated caller gets the totals of their own tasks, and of the tasks
that service clients ran for them; admins get, besides, anonymous totals over
all tasks. Nobody gets the totals of anyone else, admins neither. Each total
holds the number of tasks, those without known run time (`untimed_tasks`),
the run time in seconds, and the requested resources times the run time:

```json
{
  "recording": true,
  "users": [
    {"user_id": "alice", "tasks": 12, "untimed_tasks": 0,
     "wall_seconds": 5400.0, "cpu_core_seconds": 10800.0,
     "ram_gb_seconds": 21600.0, "disk_gb_seconds": 54000.0,
     "energy_kwh": 0.35, "g_co2e": 26.5, "energy_tasks": 12,
     "g_co2e_tasks": 12, "g_co2e_live_tasks": 10},
    {"user_id": "client:engine", "acting_for": "alice", "tasks": 3, ...}
  ]
}
```

Each total also holds the sums of the allocation-based estimates of energy
(`energy_kwh`, kWh) and emissions (`g_co2e`, gCO2e) of the tasks, and the
numbers of tasks with such estimates (`energy_tasks`, `g_co2e_tasks`; see
[Energy and emissions](configuration.md#energy-and-emissions)), and of
those whose estimate of emissions used a live carbon intensity
(`g_co2e_live_tasks`; the others used static values; in the anonymous
totals of admins, `null` over fewer live estimates than
`min_aggregate_tasks`, or with between 1 and that minimum minus 1 static
ones); tasks
without an estimate count 0, so the sums are 0 without estimates. These
are estimates from the requested resources, not measurements.

`recording` tells whether finishing tasks are recorded
(`custom.accounting.enabled`); stored records are served either way. A total
too large for a 64-bit float is the largest one (`1.7976931348623157e+308`),
as JSON has no infinity.

`users` holds the caller's totals: first those of the tasks the caller owns
(`user_id`: the caller, as owners are stored, `client:<client ID>` for
[service clients](access-control.md#service-clients)), then, per service
client, those of the tasks that it ran for the caller (`user_id`: the
client, `acting_for`: the caller; see [Acting for
users](access-control.md#acting-for-users)). Tasks run for the caller are
found by the user the client named, as stored (`acting_for`, namespaced by
the client's issuer), which must equal the caller's identity, as owners are
stored: that is, if the client sends the caller's `sub` at the client's
issuer, the caller's own token has the same issuer (or one with the same
`namespace`), and `security.access_control.claim_identity` is `sub` (the
default). Otherwise the caller doesn't get these totals; the client still
gets them, split by named user. The list is empty if the
caller has no recorded tasks. A service client splits the totals of its own
tasks by the users it ran them for with `group_by=acting_for` (the default
is `user_id`; other values give `400 Bad Request`): its totals are then per
named user, each with `acting_for` (`null` for tasks run for no one, also
for tasks recorded by earlier versions of proTES, which didn't record the
named users), in the order of the named users:

```json
{
  "recording": true,
  "users": [
    {"user_id": "client:engine", "acting_for": "alice", "tasks": 3, ...},
    {"user_id": "client:engine", "acting_for": "bob", "tasks": 1, ...}
  ]
}
```

The query parameters limit the totals:

- `user_id`: only the caller's own tasks, without those that service clients
  ran for the caller; it must name the caller, in the form of `user_id` in
  the response (by default namespaced by issuer, `<issuer>|<sub>`, see
  [Task owners](operations.md#task-owners));
- `acting_for`: only the tasks that service clients ran for the caller; it
  must name the caller (both together match no tasks);
- `since` and `until`: the tasks that finished at or after `since` and
  before `until` (date-times of RFC 3339, e.g., `2026-11-01T00:00:00Z`; UTC
  without time zone), by the end of the task at its TES instance, or, if that
  is unknown, by when it was recorded. Other values, also other forms of
  ISO 8601 (e.g., a date without time) and leap seconds (`:60`), give
  `400 Bad Request`.

`user_id` or `acting_for` naming anyone else than the caller give `403
Forbidden`, also for admins.

Admins (the role `admin`) also get `aggregate`: the totals over all tasks
that finished in the time range (`since`, `until`), without user
identifiers. Totals over fewer tasks than
`custom.accounting.min_aggregate_tasks` (default `5`, see [Accounting of
resource usage](configuration.md#accounting-of-resource-usage)) are
withheld, so that a narrow time range with few tasks doesn't tell what
single users did: `aggregate` then holds only `"withheld": true`. Likewise,
the sums of estimates (`energy_kwh`, `g_co2e`) are `null` if fewer tasks
than the minimum have such estimates, also when the totals cover enough
tasks. `g_co2e` is also `null` if between 1 and the minimum minus 1 tasks
have an energy estimate but no emissions (`energy_tasks - g_co2e_tasks`,
for example, tasks at a TES instance without a carbon intensity): otherwise
`energy_kwh` minus `g_co2e` over the carbon intensity would give the energy
of those few tasks.

More generally, a sum is `null` if between 1 and the minimum minus 1 tasks
add to it, or make up one of these differences to other sums:

- `wall_seconds` and the resource-seconds, if only a few tasks have a run
  time, or requested the resource (0 if none did); for CPU cores and RAM,
  `energy_kwh` and `g_co2e` too, as they would tell the withheld sum at
  known power values;
- `wall_seconds`, if only a few tasks requested another number of CPU cores
  than one, as `cpu_core_seconds` minus it would tell what they used;
- `energy_kwh` and `g_co2e`, if only a few tasks with a run time have no
  energy estimate: otherwise the resource-seconds minus the energy, at the
  power values of the TES instances, would give the RAM that those few tasks
  requested; also if all but a few tasks have the same power values and PUE;
- `g_co2e`, if all but a few tasks have the same carbon intensity;
- `energy_kwh` and `g_co2e`, if only a few tasks are left without the
  largest group of tasks with the same energy per core-second, or per
  GB-second of RAM (power times PUE); `g_co2e` also without the largest
  group with the same emissions per core-second or GB-second, or the two
  largest with the same of both: the sums could be solved for what those few
  tasks used (tasks without an estimate count as a group);
- the sums of moved input data and `measured_cpu_seconds` (see below), by
  the same rule: for example, `located_input_bytes` if only a few tasks have
  inputs that were not located, as `input_bytes` minus it would give their
  bytes.

Other combinations are not checked: an admin who knows more about the tasks
than the totals tell (for example, that all but one requested two CPU cores)
can still infer what single tasks used. Nor are TES instances whose values
differ but happen to be in an exact linear relation (for example, if the
emissions per core-second of three of them grow in proportion to the energy
per core-second).

```json
{
  "recording": true,
  "users": [],
  "aggregate": {"withheld": false, "tasks": 132, "untimed_tasks": 2,
                "wall_seconds": 480000.0, "cpu_core_seconds": 960000.0,
                "ram_gb_seconds": 1920000.0, "disk_gb_seconds": 4800000.0}
}
```

Totals also hold the sums of the **estimates** of the input data that the
tasks moved between sites (see [Estimated input data
transfers](configuration.md#estimated-input-data-transfers); only tasks
routed by the distance routing plugin with `measure_input_bytes` have
one). All are 0 for totals without such tasks; the
numbers of tasks tell which sums cover how many tasks:

```json
{"user_id": "alice", "tasks": 12, ...,
 "transfer_tasks": 10, "sized_inputs": 25, "unsized_inputs": 3,
 "input_bytes": 52000000000, "located_input_bytes": 50000000000,
 "transfer_site_tasks": 9,
 "local_input_bytes": 41000000000, "cross_site_input_bytes": 6000000000}
```

- `transfer_tasks`: the number of tasks with an estimate (of `tasks`);
- `sized_inputs`, `unsized_inputs`: the numbers of input URLs with and
  without a size, summed over these tasks;
- `input_bytes`, `located_input_bytes`: the bytes of the inputs with a
  size, and of those whose host was located, summed over these tasks;
- `transfer_site_tasks`: the number of those tasks whose site is known (the
  bytes near the TES instance that ran them);
- `local_input_bytes`, `cross_site_input_bytes`: the bytes of the located
  inputs near the TES instance that ran the task, and the bytes with a size
  that moved to it (not near it, located or not), summed over the tasks
  whose site is known only, so 0 if `transfer_site_tasks` is 0.

The sums are 0 in the totals of a caller's own tasks without estimates. In
`aggregate`, sums over a subset of the tasks are `null` below
`min_aggregate_tasks`, also when the other totals are given; the numbers
of tasks are always given, except `g_co2e_live_tasks` (see below):

- all sums of estimates, if fewer tasks than the minimum have an estimate
  (`transfer_tasks`);
- `local_input_bytes` and `cross_site_input_bytes`, also if fewer tasks
  than the minimum have a known site (`transfer_site_tasks`), or if between
  1 and the minimum minus 1 tasks with an estimate have no known site
  (`transfer_tasks - transfer_site_tasks`): otherwise `input_bytes` minus
  the site sums would give the bytes of those few tasks;
- `g_co2e_live_tasks`, the number of live estimates (a count that is
  withheld too), if fewer tasks than the minimum have one, or if between 1
  and the minimum minus 1 estimates are static (`g_co2e_tasks -
  g_co2e_live_tasks`); so it is also `null` while live values are off.

For example, at the default minimum of 5, with 6
tasks with an estimate, 5 of them with a known site, and all inputs located
(`unsized_inputs` is `null` as only 2 tasks have inputs without a size):

```json
"aggregate": {"withheld": false, "tasks": 132, ...,
              "transfer_tasks": 6, "sized_inputs": 14, "unsized_inputs": null,
              "input_bytes": 31000000000, "located_input_bytes": 31000000000,
              "transfer_site_tasks": 5,
              "local_input_bytes": null, "cross_site_input_bytes": null}
```

Totals also hold the number of tasks with [measured
usage](configuration.md#measured-usage) (`measured_tasks`), of those with
checked CPU time (`measured_cpu_tasks`), and the sum of that time in
seconds (`measured_cpu_seconds`, 0 without such tasks). These values are
**reported by the tasks, not verified**: user code can forge them within
the plausibility checks, so read the sum as advice, never as evidence. In
`aggregate`, `measured_cpu_seconds` is `null` if fewer tasks than the
minimum have checked CPU time, or if between 1 and the minimum minus 1 of
them have any (more than 0 seconds).

The minimum is no privacy guarantee: it counts tasks, not users (one
user's five tasks in a time range are given), and an admin can compare the
totals of overlapping time ranges (differencing), e.g., two ranges that
differ by one second, to get the totals of the tasks that finished in
between. It protects only these totals: admins still get one execution
report per finished task (see [Execution reports](#execution-reports)),
without user identifiers.

Every authenticated caller may get it (rule `authenticated-get-usage`);
requests without a valid access token get `401 Unauthorized` (see [Access
control](access-control.md#roles)).

### Usage of a task

`GET /tasks/{id}/usage` (a proTES extension) returns the record of a single
task, for its owner only, not for admins either (rule
`owners-get-task-usage`; everyone else gets `403 Forbidden`, also for
unknown tasks, as for `GET /tasks/{id}`). Tasks without a record (not
finished, finished while accounting was off, or not recorded, see
[Accounting of resource usage](configuration.md#accounting-of-resource-usage))
give `404 Not Found`. Once the [retention of finished
tasks](configuration.md#retention-of-finished-tasks) deleted a task, its
owner gets `403 Forbidden` here too, as the owner's role on the task is
removed with it: the record is kept and still counts in the owner's
totals of `GET /usage`. Times are date-times of RFC 3339, in UTC:

```json
{
  "task_id": "ABC123", "user_id": "alice", "acting_for": null,
  "backend": "https://tes.example.org", "state": "COMPLETE",
  "start_time": "2026-11-13T10:00:00Z", "end_time": "2026-11-13T11:00:00Z",
  "finished_at": "2026-11-13T11:00:00Z", "timed": true,
  "wall_seconds": 3600.0, "preemptible": false,
  "cpu_cores": 2.0, "ram_gb": 4.0, "disk_gb": null,
  "cpu_core_seconds": 7200.0, "ram_gb_seconds": 14400.0,
  "disk_gb_seconds": 0.0,
  "footprint": {
    "estimate": "allocation-based",
    "method": "allocation-based estimate: requested CPU cores and RAM times run time, ...",
    "parameters": {"zone": "FI", "carbon_intensity": 22.6,
                   "carbon_intensity_source": "wattnet",
                   "carbon_intensity_time": "2026-11-13T09:45:00Z",
                   "pue": 1.56, "power_per_core": 12.0,
                   "power_per_gb": 0.3725},
    "energy_kwh": 0.0397644,
    "g_co2e": 0.89867544
  },
  "input_transfer_estimate": {
    "sized_inputs": 3, "unsized_inputs": 1,
    "input_bytes": 5000000000, "located_input_bytes": 4800000000,
    "local_input_bytes": 4100000000, "cross_site_input_bytes": 900000000
  },
  "plugin_notes": {
    "tes.metrics.energy-label": {
      "basis": "allocation-based estimate",
      "class": "https://bio.tools/bwa@0.7.18",
      "scale": "A (lowest) to G (highest): ...",
      "requested_energy": {"grade": "C", "peers": 40, "value_kwh": 0.02549},
      "co2e": {"grade": "B", "peers": 40, "value_g": 0.8987}
    }
  }
}
```

`footprint` is the [estimate of energy and
emissions](configuration.md#energy-and-emissions), with the values of the
TES instance that it used; `null` if none was made (estimates off, unknown
run time or no valid requested CPU cores, invalid labels of a discovered
TES instance, or recorded by an earlier version of proTES). `g_co2e` is `null` if the carbon intensity of the TES instance is
unknown. The carbon intensity comes with its source
(`carbon_intensity_source`: `wattnet`, `label` or `settings`, or `null`)
and the time that it refers to (`carbon_intensity_time`, or `null`); both
are missing in estimates recorded by development builds before these fields
existed.

`input_transfer_estimate` is the [estimate of the input data that the task
moved between sites](configuration.md#estimated-input-data-transfers):
the numbers of input URLs with and without a size, the bytes of the inputs
with a size and of the located ones, and the bytes of the located inputs
near the TES instance that ran the task (`local_input_bytes`) and of those
that moved to it (`cross_site_input_bytes`), both `null` if the site of the
task is unknown. It is `null` if the inputs were not measured (not routed
by the distance routing plugin with `measure_input_bytes`, no or invalid
annotations, or recorded by an earlier version of proTES).

`measured` is the usage that the task reported from inside its containers,
or that its TES instance measured (see [Measured
usage](configuration.md#measured-usage)), next to the estimate, never
instead of it; `null` if there is none. For example, a task wrapped by
the plugin `tes.metrics.usage`, whose executors 1 and 2 are the user's:

```json
"measured": {
  "measured": "reported by the task", "source": "task", "via": "marker",
  "contract": "usage.v1", "collector": "0.1.0", "attempt": 0,
  "expected": 2, "reported": 2, "complete": true,
  "executors": [
    {"executor": 1, "log_index": 0, "checked": true, "method": "cgroup2",
     "exit_code": 0, "wall_seconds": 12.503, "cpu_seconds": 10.12,
     "cpu_user_seconds": 9.8, "cpu_system_seconds": 0.32,
     "memory_peak_bytes": 734003200, "max_rss_bytes": 612368384,
     "io_read_bytes": 1048576, "io_write_bytes": 0, "oom_kills": 0,
     "memory_limit_bytes": 2147483648, "cpu_limit_cores": 2},
    {"executor": 2, "log_index": 1, "checked": true, "method": "cgroup2",
     "exit_code": 0, "wall_seconds": 3.2, "cpu_seconds": 2.9}
  ],
  "cpu_seconds": 13.02, "memory_peak_bytes": 734003200,
  "max_rss_bytes": 612368384, "io_read_bytes": 1048576,
  "io_write_bytes": 0, "oom_kills": 0
}
```

- `measured`, `source`, `via`: the label (`reported by the task` or
  `measured by the backend`), who measured (`task` or `backend`), and the
  carrier (`marker` lines or `metadata` keys of the task log);
- `collector`: the version of the collector that wrote the markers;
  `attempt`: the position of the task log the values come from (the last);
- `expected`, `reported`, `complete`: the number of executors that should
  have values (the wrapped executors, or the executor logs), of those that
  have, and whether all have;
- `executors`: per executor, its position in the stored `executors`
  (`executor`, which lists the executors that a plugin added), the
  position of its log in the stored task log (`log_index`, after the
  plugin hid the added executors' logs; `null` if hidden), whether its
  times could be checked against the logs of the TES instance and the
  requested CPU cores (`checked`), and its values: `method` (`cgroup2`:
  the container's own cgroup; `rusage`: reaped child processes only, then
  without memory peak, I/O and OOM kills), `exit_code` (128+N if signal N
  killed the command; 126 or 127 if it couldn't start, then without times;
  125 for an error of the collector's arguments), times in seconds,
  `memory_peak_bytes` (the cgroup's peak, with page cache),
  `max_rss_bytes` (the largest single process), block-device I/O, OOM
  kills, and the container's limits; values that are missing or failed a
  check are left out (absent means unknown, never zero);
- totals over the executors that reported them: sums of `cpu_seconds`,
  I/O and `oom_kills`, maxima of `memory_peak_bytes` and `max_rss_bytes`
  (`null` if none did, or above 2^53-1).

Values reported by tasks are not verified (see [Measured
usage](configuration.md#measured-usage)): advice for the owner, never for
billing, quotas or comparisons between users.

`plugin_notes` holds the notes that gateway plugins left on the finished
task, by plugin ID (for example, an [energy
label](plugins.md#energy-labels-opt-in)): JSON objects of at most
`custom.task_events.max_note_size` bytes each, whose content each plugin
defines (see [Notes for the owner](plugins.md#notes-for-the-owner)). The grade
`co2e` of the energy label covers the emissions of operation only, not the
embodied emissions of the hardware. The object is empty
if no plugin left one, or if the record was made by an earlier version of
proTES. Notes are served here, to
the owner, only: never in `GET /usage`, in the anonymous totals of admins
or in execution reports.

### Execution reports

`GET /usage/reports` (a proTES extension) returns the same records as
execution reports of the [Tool Execution Report
format](https://github.com/elixir-europe/compute_wp5) of ELIXIR Compute,
which credits the infrastructures that ran tools; proTES supports **report
format version 0.0.2** (`report_format_version`) only, as defined by [its
JSON
Schema](https://github.com/elixir-europe/compute_wp5/blob/76b2a13f371fa0cba3faa466bec2442f543ca7ea/execution_report.schema.json),
against which the tests validate the reports. The response is a
JSON array with one report per attempt of a task at its TES instance (task
log; a task that its TES instance ran twice gives two reports, and so does
a task with two [stages](plugins.md#finished-stages): each stage counts as
an attempt with the owner's tool), in the order in which the tasks
finished:

```json
[
  {
    "report_format_version": "0.0.2",
    "tool_identifier": ["https://bio.tools/bwa", "docker://quay.io/biocontainers/bwa"],
    "tool_name": "bwa",
    "tool_version": "0.7.18",
    "tool_package_version": "0.7.18--he4a0461_1",
    "infra": [
      {"infra_name": "Example Organization", "infra_identifier": ["https://ror.org/000000000"]},
      {"infra_name": "tes.example.org", "infra_identifier": ["https://tes.example.org"]},
      {"infra_name": "proTES", "infra_identifier": ["https://github.com/elixir-cloud-aai/protes"],
       "infra_version": "0.7.0"}
    ],
    "location": {"address": {"addressCountry": "FI"}},
    "cpu_cores_assigned": 2,
    "start_time": "2026-11-01T10:00:00Z",
    "end_time": "2026-11-01T11:00:00Z",
    "final_outputs_size": 120000
  }
]
```

The fields come from the record of the task:

| Field | Source |
| --- | --- |
| `tool_name` | the last component of the image repository of the first executor (for example, `bwa` of `quay.io/biocontainers/bwa:0.7.18--he4a0461_1`); of a task wrapped for [measured usage](configuration.md#measured-usage) by a plugin of `custom.accounting.measured.marker_plugins`, of the first wrapped executor |
| `tool_version` | the tag of that image, unless it is `latest` or the image is given with a digest (e.g., `ubuntu:24.04@sha256:<digest>`: container runtimes pull it by digest and don't check the tag, which could then hold any text); for tags of the form `<version>--<build>` (BioContainers), the part before `--` |
| `tool_package_version` | the whole tag, if of the form `<version>--<build>` (not for images given with a digest) |
| `tool_identifier` | `https://bio.tools/<id>` for a tag `biotools_id` of the task, `https://identifiers.org/RRID/RRID:SCR_<n>` for a tag `rrid` (`SCR_<n>` or `RRID:SCR_<n>`), if valid (checked against the pattern of such identifiers only, not looked up: the user who creates the task chooses its tags) and listed in `custom.accounting.reports.tags` (by default both), then the image repository (`docker://<repository>`, without tag and digest) |
| `infra` | the providers of `custom.accounting.reports.infra`, the TES instance (as configured in `reports.backends`, or else named by the host of its URL, with its URL as identifier, without query, fragment and user info; none for malformed URLs and URLs with an `@` after their host, in path, query or fragment, whose host can't be told apart from user info: list such TES instances in `reports.backends` to credit them), and proTES with the version that recorded the task |
| `location` | that of the TES instance in `reports.backends`, or else `reports.location`; left out if neither is set |
| `cpu_cores_assigned` | the CPU cores that the task requested (`resources.cpu_cores`): an allocation, not a measurement; left out if the task requested none |
| `start_time`, `end_time` | the times of the attempt in the logs of the TES instance (as for the run time of [Usage](#usage)), each if known (e.g., a start without end); both left out if the end is before the start |
| `final_outputs_size` | the sum of the sizes of the outputs of the attempt that the TES instance logged (`logs[].outputs[].size_bytes`), in bytes, rounded to two significant digits (e.g., 123456 to 120000); left out if none are logged, if any of them lacks a valid size (the sum would be partial), or if a size or the sum exceeds 2^63-1 |

The fields that TES doesn't provide are left out: `affiliation` (proTES
doesn't know the project of a task), `input_size` (TES logs no sizes of
inputs), `cpu_identifier` and `cpu_mods` (the hardware of the TES instance),
`memory_used`, `cpu_cores_used` and `gpu_cores_used` (TES instances don't
report what tasks consumed; the format has no field for the RAM that a task
requested), and `duration` (`start_time` and `end_time` are given instead).

Reports hold no personal data and no details of tasks: no user identifiers
(`user_id`, the users that service clients ran tasks for, `acting_for`,
subject, e-mail, groups), no task identifiers or names, no
commands, arguments or environment variables, no URLs or paths of inputs and
outputs, and no tags but the two tool identifiers above; sizes are totals per
attempt, rounded. Image names and tags are chosen by whoever pushed the
image, and in personal namespaces (e.g., `ghcr.io/<user>/<tool>`) they may
name users, so only tasks whose image is in a trusted namespace are reported
(`custom.accounting.reports.images`; by default Docker Hub's official images
and BioContainers, see [Execution
reports](configuration.md#execution-reports)). The tool identifier tags
(`biotools_id`, `rrid`) are reported (as IRIs, see the table above) if
valid and listed in `custom.accounting.reports.tags`; they are meant for tool
identifiers only. Only tasks that completed (`COMPLETE`)
are reported: their images exist, so names and tags of images that don't
(e.g., `ubuntu:<user name>`, which fail) are never reported. Tasks in other
final states, tasks of other images, tasks whose first
executor has no valid image reference, tasks without task logs, and tasks
recorded by proTES before 0.7.0 (whose records lack the tool and the
attempts) give no reports.

The query parameters `since` and `until` select the tasks by the time they
finished, as for [Usage](#usage). One request covers at most
`custom.accounting.reports.max_records` tasks (default 10000); requests for
more get `400 Bad Request`, so narrow the time range (e.g., export per day).
Only admins may get the reports (rule `admins-get-usage-reports`); everyone
else gets `403 Forbidden`. See [Execution
reports](operations.md#execution-reports) for exporting and handing them
over.

## Errors

Errors are [problem details](https://www.rfc-editor.org/rfc/rfc9457) (with
`title`, `status` and `detail`; errors of the plugin engine and of task
limits also with `problem_type`, a URI in FOCA's or proTES' documentation), sent as `application/json`,
as the GA4GH
specification declares: `400 Bad Request` for invalid requests (e.g.,
outputs with wildcards without `path_prefix`,
invalid tasks or query parameters, or invalid or reserved tags under
`gateway.`), `401 Unauthorized` for requests
without a valid access token (with a Bearer challenge), `403 Forbidden` for
users without the required role and for tasks of others or unknown tasks
(see [Access control](access-control.md)), `404 Not Found` for tasks of the
caller deleted from the database, `409 Conflict` for unfinished tasks
whose identifier at their TES instance is unknown, which can't be canceled,
`413 Content Too Large` for request bodies over the [size
limit](configuration.md#request-size-limit) and tasks with inline contents
of inputs over `max_inline_content` (see
[Tasks](configuration.md#tasks)), `429 Too Many Requests` for tasks of
users who have as many tasks as a [task limit](configuration.md#task-limits)
allows (the limit is named in `detail`), the status of a plugin that rejected a
task, `500 Internal Server Error` if all plugins of a step failed,
`502 Bad Gateway` if a TES instance did not confirm a request to create or
cancel a task, which it may have processed, or refused to cancel a task (see
[Tasks](#tasks)),
`503 Service Unavailable` if no TES instance accepted a task (in time; it
is not kept), and `508 Loop Detected` for tasks that passed proTES before
(see [Plugins](plugins.md)). The
mapping of exceptions to problem details is
`exceptions` in
[`pro_tes.exceptions`](reference.md#pro_tes.exceptions).

The TES specification declares only the successful responses. The served
specification adds, as proTES extensions, `413 Content Too Large`, `429
Too Many Requests`, `502 Bad Gateway` (the task may run at a TES instance:
don't submit it again unchanged) and `503 Service Unavailable` (no TES
instance accepted the task, as far as proTES can tell: it may be
submitted again if the refusals were temporary, and if the
`refusal_statuses` of the TES instances mean a refusal there, see [TES
instances](configuration.md#tes-instances)) to `POST /tasks` and `409
Conflict` to `POST /tasks/{id}:cancel`, with the schema `ProblemDetails`
(cf.
[`additions.openapi.yaml`](https://github.com/elixir-cloud-aai/protes/blob/dev/pro_tes/api/additions.openapi.yaml)),
as clients don't get these from TES servers in general; the operations are
otherwise those of the TES specification. The other errors are those of
any HTTP API, and are not declared.
