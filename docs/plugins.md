# Plugins

Plugins process each new task (`POST /tasks`): they may check or change the
task, choose and order the TES instances that it is forwarded to, and change
the request to each TES instance and the response to the client. proTES runs
them with the plugin engine of FOCA (`foca.plugins`), which other gateways
share: plugins are installed Python packages, enabled by the admin, and
configured in the top-level section `plugins` of the config. How to write
plugins is described in [FOCA's
documentation](https://foca.readthedocs.io/en/latest/plugins/); this page is
the operator's view.

## How a task is processed

After authentication, access control and proTES's own checks of the task
(credentials in URLs, inline contents, validation; see
[Tasks](api.md#tasks)), proTES runs the pipeline of the request in four
phases:

1. `request`: plugins may check or change the task, or reject it. After each
   plugin that changed the task, proTES removes credentials from the URLs of
   inputs and outputs, checks the inline contents of the inputs
   (`413 Content Too Large` if too large) and validates the task; a plugin
   whose output is invalid counts as failed.
2. `route`: plugins choose the TES instances to try, and their order, from
   the candidates: the TES instances of `custom.tes.backends`, including
   those discovered in service registries (see [TES
   instances](configuration.md#tes-instances)). Plugins can't add TES
   instances: proTES has credentials for configured and discovered ones
   only. The task is then stored.
3. `forward`, for each TES instance in turn: plugins may change the request
   to that TES instance (its query, its headers and the task), and drop the
   credentials of the TES instance (`auth: none`); each TES instance gets
   its own copy. proTES then adds the credentials of the TES instance
   (they are not passed to plugins, which can't choose others), removes credentials
   from the URLs of inputs and outputs, and sends the task. Requests whose
   method or path a plugin changed (tasks are created with
   `POST /ga4gh/tes/v1/tasks`), whose task a plugin made invalid, or whose
   inline contents it made too large, are not sent, and the next TES
   instance is tried. Headers of the response that FOCA doesn't accept
   (e.g., with NUL characters) are left out.
   The next TES instance is also tried if a TES instance certainly did not
   accept the task, but never if it may have (see [Tasks](api.md#tasks)).
   Tasks of listed service clients go to the first TES instance only (see
   [One TES instance per
   request](configuration.md#one-tes-instance-per-request)).
4. `response`: once a TES instance accepted the task, plugins may change the
   response to the client (its body and headers), in reverse order. Steps
   whose plugins fail or reject the response are skipped: the task runs at
   the TES instance, so it is kept and tracked.

Plugins are passed the task, the request path, query and headers (without
`Authorization`, `Cookie` and `Proxy-Authorization`) and the caller (its
identity, roles, token claims and its validated access token), but not the
credentials of TES instances. For service clients that name the user they
act for, the caller's `acting_for` (`Principal.acting_for`) is that user, as
stored with the task (see [Acting for
users](access-control.md#acting-for-users)); otherwise, it is empty. Unlike
in FOCA's description of the field, that user doesn't own the task: the
client does. Plugins must not grant the user access based on it (for
example, to the task or to results they keep).

!!! warning "Plugins are fully trusted code"

    Plugins run in the processes of proTES, with its rights: they can read
    its environment (e.g., `PROTES_CLIENT_ID`, `PROTES_CLIENT_SECRET` and
    the variables of Basic credentials), get its access tokens for TES
    instances, and use its database. The limits of the plugin API (what is
    passed to plugins, which headers they may set, time limits) guard
    against mistakes, not against plugins written to get around them.
    Enable only plugins that you have reviewed and trust with the
    credentials of proTES and the tokens of callers, and install them
    pinned by hash (see [Plugin images](plugin-images.md)).

Plugins can't set the headers `Host`, `Connection`,
`Content-Length`, `Transfer-Encoding`, `TE`, `Trailer`, `Upgrade` and
`Proxy-Authorization` of requests to TES instances, which would change
where or how they are sent.
Plugins run with time limits (`plugins.defaults`): a plugin that doesn't
return in time counts as failed, and if no TES instance accepted the task
after `forward_timeout` seconds (20 in the base config, FOCA's default is
60; see [TES instances](configuration.md#tes-instances) for the whole
duration of a request), the request fails with
`503 Service Unavailable` (the timeout of connecting to a configured TES
instance is shortened to the time left; that of discovered ones not yet, as
the deadline of FOCA's guarded HTTP client would cut reads short, too;
requests already sent are not cut short, so that their outcome is known). Requests that already passed proTES (a `Via`
header with the host of `server.public_url`, or `plugins.gateway_id`) are
refused with `508 Loop Detected`; requests to TES instances carry a `Via`
header with it.

## Finished tasks

The pipeline sees a task only while it is created and forwarded. To learn
how tasks ended (for example, for a job cache, or for advice on the resources to
request), plugins can define the optional hook `on_task_finished(event,
store)`, a hook of proTES, not of FOCA's plugin engine. Once the Celery
worker has stored the final state of a task that finished at its TES
instance (`COMPLETE`, `EXECUTOR_ERROR`, `SYSTEM_ERROR`, `CANCELED` or
`PREEMPTED`, as the TES instance reports it), it calls the hook of each
loaded plugin (listed in `plugins.available`) that defines it, whether or
not the plugin ran for the task. Tasks that proTES ends itself (for
example, `SYSTEM_ERROR` after a TES instance no longer has the task, or
held it in a state too long; see [Tasks](configuration.md#tasks)) give no
event.

```python
from foca.plugins import Plugin, Store


class JobCache(Plugin):
    """Remembers completed tasks, by owner."""

    data_stored = ("identifiers of completed tasks, by owner (hashed)",)

    def on_request(self, request, ctx): ...

    def on_task_finished(self, event, store: Store) -> None:
        if event.state != "COMPLETE" or event.user_id is None:
            return
        # idempotent: an event may come more than once
        store.set(
            store.key_for("completed", event.user_id, event.task_id),
            True,
            ttl=86400,
        )
```

The event (`pro_tes.events.TaskFinished`) is plain, read-only data with
these fields, and nothing else of the task (no inputs, outputs, commands,
logs or tags; only the tool that proTES derived from them):

| Field | Content |
| --- | --- |
| `task_id` | Identifier of the task. |
| `user_id` | Owner of the task, as stored with it (`None` for tasks of versions before owners were stored). |
| `acting_for` | User that the service client owning the task ran it for (see [Acting for users](access-control.md#acting-for-users)), if any; not an owner. |
| `backend` | URL of the TES instance that ran the task. |
| `state` | Final state at the TES instance. |
| `start_time`, `end_time` | Start of the first and end of the last attempt at the TES instance whose start and end are both known (UTC), as in the usage record; `None` if there is none. |
| `run_seconds` | Run time: the sum of the times of the attempts whose start and end are known; `None` if none is. |
| `resources` | Requested resources: `cpu_cores`, `ram_gb`, `disk_gb` (each `None` if not requested or invalid) and `preemptible`. |
| `plugins` | Identifiers of the plugins that ran when the task was created, from its provenance (sorted; empty if unknown). |
| `footprint` | The recorded estimate of energy and emissions (see [Energy and emissions](configuration.md#energy-and-emissions)), as in `GET /tasks/{id}/usage`; `None` without accounting or estimate. |
| `tool` | The tool that the task ran, as in execution reports (see [Execution reports](configuration.md#execution-reports)): `name`, `repository`, `version`, `package_version` and `identifiers` (a bio.tools or RRID IRI from the task's tags listed in `custom.accounting.reports.tags` first, then the image repository); only for images in the trusted namespaces of `custom.accounting.reports.images` (for example, BioContainers), and of tasks that completed, as names and tags of images in other namespaces, or of images that don't exist, may name users; `None` otherwise. |
| `measured` | The [measured usage](configuration.md#measured-usage) that proTES kept in the task's usage record: `source` (`task` or `backend`), `complete` (whether all expected executors have values) and `executors`, for each its position (`executor`), `checked`, `method`, `exit_code`, `wall_seconds`, `cpu_seconds`, `memory_peak_bytes`, `max_rss_bytes` and `oom_kills`, as in `GET /tasks/{id}/usage` (see [Usage of a task](api.md#usage-of-a-task)). Values that are missing or failed a check are left out. `None` without measured usage, accounting or a stored record; if MongoDB refused the record, it may be stored after the event, and only an event sent again would have the values. |

Only the owner of a task may see its details (see [Access
control](access-control.md)): plugins must not serve what they learn from
events to anyone else, for example, cache hits only to the same owner.

This holds for `measured`, too. Every plugin that defines the hook gets these
values, as all fields of the event. Over the API, only the task's owner gets
them (`GET /tasks/{id}/usage`); proTES neither sends them to TES instances nor
logs them. The values are
reported, not verified: use them for advice to the owner only, never for
billing, quotas or comparisons between users. `checked` covers the wall and
CPU times only; exit codes, memory and OOM kills aren't checked against
anything. A plugin that stores data derived from them declares it in
`data_stored`.

Advice to the owner can go into a [note](#notes-for-the-owner) on the finished
task, or into the provenance of a later task of the same owner, as an
annotation (see [Personal data in
annotations](operations.md#personal-data-in-annotations) for the limits).

The plugins are called in turn. Each call runs in a thread of its own (not
in FOCA's bounded pool of the pipeline, which a hanging hook would use up),
gets the plugin's store (as `ctx.store` in the pipeline; see
[Plugins](configuration.md#plugins)), and is abandoned after
`custom.task_events.timeout` seconds (5 by default, at most 60), which
bound its store calls too. A call that is abandoned may still run on in its
thread, as Python can't stop threads: while it runs, that plugin is skipped
for further events. Errors, timeouts and skips are logged (without the
event) and never keep the task from finishing or other plugins from getting
the event. A call that fails, times out or is skipped is not retried: that
plugin misses the event. Times in events are
in UTC, with time zone.

proTES sends the event of each finished task once, and marks the task when
all plugins were called. If MongoDB fails or a worker is lost before that, a
later poll sends the event (see [Unfinished ends of
tasks](operations.md#unfinished-ends-of-tasks)). Delivery is therefore at
least once: plugins get the same event again if the failure came after some
of them were called, but before the task was marked, or if two runs of the
same poll finish the task at the same time. So plugins must be idempotent (for
example, by task identifier). proTES sends the event of a task at most three
times, so that a hook that takes down its worker (for example, as it runs out
of memory) can't take down worker after worker. If the logs of a finished task
could never be stored, its event may lack the run time (`run_seconds` is
`None`).

If MongoDB fails while proTES reads the task for the event, the poll is
retried, a limited number of times if MongoDB refuses the request (for example,
as rights are missing). Plugins that can't be loaded in the worker, and other
errors building the event, are logged, and that task's event is not
delivered.

The worker loads the plugins only if a plugin of `plugins.available`
defines the hook. Then it loads all of them, with their admin settings, so
it needs the files that they check (for example, the GeoIP database of
routing by distance, see [Volumes of your
own](deployment.md#volumes-of-your-own)).

FOCA requires every plugin to define at least one hook of the pipeline. As
long as `on_task_finished` isn't part of FOCA's plugin engine, a plugin that
only observes finished tasks defines an `on_request` that does nothing (as
above); it needn't be part of a pipeline.

The event and its delivery depend on FOCA only (`pro_tes.events.event` and
`pro_tes.events.delivery`), so that they can move to FOCA's plugin engine
and serve other gateways with the same plugins. The events come from the
task tracking of proTES' Celery worker (`pro_tes.events.source`): a slim
gateway without workers or database would have to get finished tasks
elsewhere (for example, from the TES instances), so that plugins keep
getting the same event with the same guarantees.

### Notes for the owner

A hook may answer with a note for the owner of the task (for example, an
[energy label](#energy-labels-opt-in)): `None` (no note), or a JSON object
(a `dict` of strings, numbers, booleans, `None`, lists and such objects) of at
most
`custom.task_events.max_note_size` bytes as compact JSON (UTF-8; 2048 by
default, see [Plugins](configuration.md#plugins)). With
accounting on (`custom.accounting.enabled`) and a stored usage record of
the task, proTES keeps the note in the record, under the plugin's
identifier, and serves it in `plugin_notes` of `GET /tasks/{id}/usage`,
to the task's owner only, never in the totals of `GET /usage`, in execution
reports or in logs. Without accounting, or if the record failed, the note is
dropped.

- An event delivered again replaces the plugin's note with its new
  answer; `None` removes it. Notes of other plugins stay.
- Other answers (for example, a list, a string, values that aren't JSON
  such as `NaN` or sets, or an object over the size) are logged with the
  plugin's identifier, the task's identifier and the reason, never with
  their content, and dropped; an earlier note of the plugin stays, as it
  does if the call fails or times out.
- Notes are data of the owner's task: they must not hold what the owner
  may not know of other users' tasks (for example, single values of other
  tasks), nor secrets.

```python
def on_task_finished(self, event, store: Store) -> dict | None:
    if event.tool is None or event.footprint is None:
        return None
    return {"class": event.tool["identifiers"][0], "grade": "C"}
```

### Data of several users

Every plugin with the hook gets the events of all users' tasks, with their
owners, and so does one with the hook `on_stage_finished` (see [Finished
stages](#finished-stages)) for the tasks that it ran for. A plugin that
defines `on_task_finished` or `on_stage_finished` and declares stored data
(`data_stored`, listed for clients in `GET /ga4gh/tes/v1/plugins`) keeps data of
several users, so proTES refuses to start (the app and the Celery worker)
unless the store has a key secret (`plugins.defaults.store.key_secret`, or
the environment variable `FOCA_PLUGINS_STORE_KEY_SECRET`; with the Helm
chart, `pluginStore.existingSecret`), so that keys derived from owners
(`store.key_for()`) are keyed hashes, not plain ones that anyone who can
read the database or a backup can match against guessed users. Plugins
whose store is turned off (`store.enabled: false` in their entry of
`plugins.available`, or in `plugins.defaults.store`) need none.

FOCA 0.25 can't tell whether a plugin keeps data of several users: proTES
relies on `data_stored`, which FOCA lists for clients anyway. A plugin
with either hook that keeps such data must declare it; one that declares none
must keep nothing in its store.

## Finished stages

`on_task_finished` comes after the final state of a task is stored; its
answer becomes, at most, a note in the usage record. A plugin that must see a finished task **before**
its owner does (for example, a job cache that adds a step to tasks and
reads its line from the logs) defines the optional hook
`on_stage_finished(event, store)`, also a hook of proTES, not of FOCA's
plugin engine. Its answer decides what follows: the task finishes as its
TES instance reports it, it finishes with fewer executor logs, or proTES
sends one more task, a new **stage**, to the same TES instance.

Each task has one remote task per stage. The first stage (`first`) is the
task as proTES forwarded it; a plugin may start further stages. Only tasks
created while a plugin listed in `plugins.available` defines the hook have
stages (the field `stages` of their document, see [Task
stages](operations.md#task-stages)); without such a plugin, nothing
changes.

```python
from foca.plugins import Plugin, Store


class StepRemover(Plugin):
    """Adds a first executor to tasks, and hides its log from owners."""

    def on_request(self, request, ctx): ...  # adds the executor

    def on_stage_finished(self, event, store: Store):
        if not event.full or not event.remote.get("logs"):
            return None  # finish; without `full`, no executor logs are shown
        if self.user_command_started(event.remote):
            # owners see all executor logs but the added one
            return {
                "keep_executor_logs": [
                    list(range(1, len(log.get("logs") or [])))
                    for log in event.remote["logs"]
                ]
            }
        # run the owner's task once more, without the added executor
        return {"next_stage": {"name": "normal", "task": dict(event.task)}}
```

Once a poll of the Celery worker finds the current stage finished and has
fetched it in the view `FULL`, and before anything of it is stored, the
worker calls the hook of the plugins that ran when the task was created
(from its provenance) and define it, in turn, sorted by identifier, until
one answers something other than `None`. The event
(`pro_tes.stages.StageFinished`) is plain, read-only data:

| Field | Content |
| --- | --- |
| `task_id` | Identifier of the task, as its owner knows it. |
| `user_id`, `acting_for` | Owner of the task, and the user that the service client owning it ran it for, as in `on_task_finished`. |
| `backend` | URL of the TES instance that ran the stage. |
| `stage`, `number` | Name and number of the stage (`first`, 0 for the first one). |
| `task` | The task as its owner created it, without identifier, state, logs and creation time. |
| `remote` | The finished remote task as the TES instance serves it (as JSON), logs included, without credentials in the URLs of inputs and outputs, and with the logs' output URLs and system logs without signed URLs (as proTES stores it, see `post_task.max_log_size` in [Tasks](configuration.md#tasks)). |
| `full` | Whether `remote` is in the view `FULL`; `False` if the poll didn't get that view (for example, a poll delivered again, a failed request, `post_task.max_log_size: 0`), then without standard output and error. |
| `plugins` | Identifiers of the plugins that ran when the task was created, sorted. |

Answers:

- `None`: the task finishes as the TES instance reports it. Without the
  view `FULL` (`event.full` is `False`), its owner sees no executor logs
  (see [Executor logs that no plugin could
  judge](#executor-logs-that-no-plugin-could-judge)).
- `{"keep_executor_logs": [[0, 2], ...]}`: the task finishes, and its owner
  sees only these executor logs, one list of increasing indexes per task log
  of `remote`. proTES checks that the answer only removes executor logs;
  nothing else of the logs can be changed.
- `{"next_stage": {"name": "<name>", "task": {...}}}`: proTES sends the
  task (a TES task as JSON) to the same TES instance, as a further stage of
  the same task. The name matches `[a-z][a-z0-9_-]{0,31}` and isn't
  `first`. proTES runs the `forward` phase of the task's pipeline for it
  (see [Forward phase of later stages](#forward-phase-of-later-stages)),
  relays it as it relays the first stage (in the TES
  version of the instance, without reserved tags and credentials in URLs),
  adds the identity tags of the submitter that the first stage was sent
  with, and sends it with its own credentials for the instance: plugins
  never see them.

Errors, timeouts and answers of another form are logged (without the event)
and count as `None`, but then the owner sees no executor logs (see
[below](#executor-logs-that-no-plugin-could-judge)). The hook may be called more than once for the same
stage (for example, if a worker is lost after the call, or a poll is
delivered again), so plugins must be idempotent; once the next stage was
sent, further calls for the earlier one are not made, and their answers
would change nothing. Each call runs in a thread of its own with the
plugin's store, for at most `custom.task_stages.timeout` seconds (5 by
default, at most 60; see [Plugins](configuration.md#plugins)). A call
that times out is abandoned, and the plugin is skipped while it still
runs, for both hooks: as long as an abandoned call of `on_task_finished`
or `on_stage_finished` runs, the worker calls neither hook of that plugin
(which counts as an error). As for
finished tasks, the worker then loads all plugins of `plugins.available`,
so it needs the files that they check; if they can't be loaded, the stage
finishes the task, logged.

What the owner sees:

- No final state that the TES instance reports for a stage before the
  plugins were asked about it (proTES may still end the tracking itself,
  for example, after a timeout). A first stage that finishes at once,
  before proTES first reads its state back, leaves the task `UNKNOWN`
  until the first poll.
- While a later stage is queued or initializing, the task stays `RUNNING`;
  it is never `QUEUED` again.
- The task's identifier stays the same; its logs are those of the last
  stage (with fewer executor logs if a plugin keeps only some).
- The usage record, and so its estimate of energy and emissions, adds up
  the run times of all stages, at the resources that the first stage
  requested (a later stage that requests other resources is counted at
  the first stage's); the provenance names the later stages (`stages`).
- [Execution reports](api.md#execution-reports) count each stage as an
  attempt with the owner's tool (the image of the first executor of the
  task as its owner created it, or the first wrapped one, see [Measured
  usage](configuration.md#measured-usage)): a task with two stages gives
  two reports.
- `on_task_finished` is called after the last stage only (see [Finished
  tasks](#finished-tasks) for when it is repeated); its event covers all
  stages (start of the first, end of the last, run times summed), with
  accounting on or off.

Rules of the stages:

- A task has at most `custom.task_stages.max_stages` stages (2 by default,
  at most 10), the first one included: an answer that would start one more
  is logged and ignored, and the task finishes as its last stage did.
- A poll acts only on the current stage: polls of an earlier stage, late or
  delivered again, change nothing. If proTES ended the tracking of a task
  (for example, as `SYSTEM_ERROR` after a timeout), a late poll still
  stores the final state of the current stage, but starts no further
  stage.
- If the task is being canceled when a plugin asks for the next stage (its
  owner canceled it, or proTES did, for example after it was stuck), the
  next stage isn't sent, and the task ends as `CANCELED`; a stage sent
  while the cancel came in is canceled at the TES instance and tracked
  until it ended. If that cancel fails, it isn't sent again, as for tasks
  that their owners canceled: the task stays `CANCELING` until the stage
  ends or `max_cancel_time` passes (see [Tasks](configuration.md#tasks)). Plugins that answer `None` or keep executor logs finish
  the task in the stage's own final state, as without stages. If a plugin
  asked for a next stage that can't be sent (see below), a cancel counts
  until proTES starts to store the end of the task. A cancel
  request is kept even if canceling the current stage at its TES instance
  failed (the owner gets an error): no further stage is sent for the task.
- If sending the next stage fails (the TES instance refuses it, or its
  answer proves neither that it has the stage nor that it hasn't, for
  example a server error or a timeout), the task ends as `SYSTEM_ERROR`. If
  a worker was lost while it sent a stage, the task also ends as
  `SYSTEM_ERROR`, after 300 seconds, and the stage is never sent again. In
  both cases of an unknown outcome, the stage may run at the TES instance
  without being tracked, as a first stage may whose forwarding had an
  unknown outcome.
- A next stage that can't be relayed (for example, a task that the TES
  version of the instance can't express), or that the `forward` phase
  rejects or fails for, isn't sent, nor tried again: the task finishes as
  its last stage did, with a system log that says so, which is kept
  whatever `post_task.max_log_size` is. The logs of
  the worker name the step and the status of a rejection, or the error. They
  leave out what the plugin wrote (such as the message and title of a
  rejection), which may name data of the owner; only FOCA's plugin engine
  logs the message of a plugin that failed, as in the first stage (see
  [Logs](operations.md#logs)).

### Executor logs that no plugin could judge

A plugin may hide executor logs from the owner, for example those of a step
that it added. proTES can't tell which ones if the plugin can't, so it then
shows none (the state, times, outputs and system logs of the task are
shown), and a worker logs `Executor logs not shown to the owner`. This
happens if a plugin that ran for the task and defines the hook

- fails, times out, gives an invalid answer, isn't loaded anymore or no longer
  defines the hook (the last one not for tasks created by 0.11.0); or
- answers without `keep_executor_logs` for a task that proTES didn't get in
  the view `FULL`: `None`, or `next_stage` if that stage isn't started (for
  example, as the task is being canceled). To show executor logs then, name
  them in `keep_executor_logs`; or
- may have run, but proTES doesn't know which plugins did, as it couldn't build
  the provenance of the task.

If a plugin asks for a next stage in the view `FULL`, and that stage isn't
started, the owner sees all executor logs of the finished one.

proTES stores the final state and logs together with the decision that the
task finishes. A poll that runs again (for example, as the worker lost MongoDB) doesn't change
them if the plugins judged the view `FULL`. If they didn't, and the poll now
gets that view, it asks them again, only for the executor logs: the state of
the task stays, and a next stage that a plugin asks for is not started. With
`post_task.max_log_size: 0`, proTES never gets the view `FULL`.

Tasks for which no plugin with the hook ran aren't affected.

### Forward phase of later stages

Before proTES sends a further stage, it runs the `forward` phase of the
task's pipeline for it: the steps and parameters that the task was created
with, and in each step the plugin that `forward` chooses, as for the first
stage. So the stage has the changes that plugins make there; for example,
the [data placement plugin](#data-placement-opt-in) maps its URLs into the
owner's directory. The phases `request`, `route` and `response` don't run:
the TES instance stays the same, and a plugin that must act on every stage
does so in `on_forward`. The hook finds in its context:

- `ctx.stage`: name and number of the stage, for example `normal` and 1
  (`None` for the first stage);
- `ctx.principal`: the task's caller without token and claims
  (`ctx.principal.token` is `None`);
- `ctx.refusal_retry`: always `False`, as later stages aren't retried
  after a refusal;
- `ctx.state`: the plugin's state as it was when the TES instance accepted
  the first stage. Changes made for a later stage aren't kept for the next
  one.

The phase uses the current configuration and plugins of the worker: a stage
fails if a required step's plugins aren't loaded anymore, or if the caller
may no longer use the task's pipeline. It may run more than once for the
same stage (for example, if a poll is delivered again to another worker,
although only one of them sends the stage), so `on_forward` must be
idempotent. The next stage is not checked against task limits, as the
`request` phase isn't run again: plugins are trusted with it as with the
changes that they make to tasks in the pipeline. Plugins must not serve
what they learn from stages to anyone but the owner (see [Finished
tasks](#finished-tasks)).

For this, proTES stores a snapshot with the task once a TES instance
accepted it, if the task has stages and `max_stages` is more than 1: the
resolved pipeline with its parameters, the caller (subject, type, issuer,
groups, and the user that a service client acts for) and the plugins'
states, never the token. It isn't served by the API, and is removed when
the task ends.

!!! warning "Keep no secrets in `ctx.state`"

    proTES stores no snapshot if a plugin's state holds an HTTP(S) URL with
    a query or user info, a parameter of a URL signature (for example
    `X-Amz-Signature`), or another URL with a password. FOCA refuses
    snapshots if a state or the parameters of a step hold the caller's token
    or something that JSON can't express, or if the states are larger than
    64 KiB together. Other secrets aren't recognized. Such a task runs normally,
    but gets no further stage (the log says that the task `gets no
    later stages`).

A task without a snapshot gets no further stage and finishes as its last
stage did, with a system log that says so, as proTES never sends a stage without the phase. This also holds
for tasks created before the [upgrade that added it](upgrading.md).

The event, the answers and the calls (`pro_tes.stages.event`,
`pro_tes.stages.hooks`) depend only on FOCA and on the events of finished
tasks (`pro_tes.events`), so that they can move to FOCA's plugin engine
with them; the stages themselves come from the task tracking of
proTES' Celery worker (`pro_tes.stages.source`).

## Pipelines

A pipeline is a list of steps, each with alternatives (plugins with
parameters), tried in order: the first alternative that succeeds is used,
and the changes of failed ones are discarded. If all alternatives of a step
fail, the task fails with `500 Internal Server Error` (unless the step has
`on_failure: skip`); a plugin may also reject the task with a status of its
own (e.g., `403 Forbidden`), and then no other alternative is tried. Tasks
that fail or are rejected before they are forwarded are not kept.

The default pipeline routes each task to the TES instances in random order
(`generic.routing.random`), the next one if a TES instance didn't accept the
task, and makes no third-party location lookups (tasks still go to your configured TES instances). The plugin is published by
[foca-plugins](https://foca-plugins.readthedocs.io/en/latest/) and installed
in the image of proTES (the release train `foca-plugins`, pinned by its exact
versions and hashes in `uv.lock`). The base config sets the pipeline
explicitly:

```yaml
plugins:
  available:
    generic.routing.random:
      distribution: foca-plugin-generic-routing-random
  pipeline:
    - id: route
      alternatives:
        - plugin: generic.routing.random
```

### Routing by distance to the data (opt-in)

The plugin `tes.routing.distance`, also installed in the image, routes each
task to the TES instance closest to its input data; if that doesn't apply
(e.g., the task has no input URLs, or none of its inputs or TES instances
could be located), the next alternative routes. It is not enabled by
default, because it must locate the hosts of inputs, and that needs either a
lookup service or a GeoIP database (see below). A configured `location` of
TES instances (`custom.tes.backends`) saves their lookups, but the inputs
still need them.

To enable it with the lookup services (as proTES 0.3.0 and 0.4.0 did), set
`provider: dbip` and put the plugin before the random routing in the
pipeline (overlays replace lists, so repeat the random step):

```yaml
plugins:
  available:
    tes.routing.distance:
      distribution: foca-plugin-tes-routing-distance
      config:
        provider: dbip
  pipeline:
    - id: route
      alternatives:
        - plugin: tes.routing.distance
        - plugin: generic.routing.random
```

In the Helm chart, set the same under `plugins` (see the [chart's
README](https://github.com/elixir-cloud-aai/protes/blob/dev/deployment/README.md)).

!!! warning "Privacy: what leaves the deployment with `provider: dbip`"

    With `provider: dbip`, **the public IP addresses of the hosts of task
    inputs** (which may show where users keep their data) and of TES
    instances without a configured `location` go to `api.db-ip.com`, and the
    city, region and country of those addresses to
    `nominatim.openstreetmap.org`. Private addresses are never sent, and
    neither are the URLs, paths or contents of inputs, or any other part of a
    task. The services see the address of the gateway and may log the
    requests; check their terms and tell your users, e.g., in your privacy
    notice. Both services are rate limited (DB-IP's free API: 500 requests
    per day, Nominatim: one per second); the plugin caches lookups in the
    plugin store, limits each caller to 100 uncached lookups per day
    (`dbip_user_daily_lookups`), and when they can't be made, the next
    alternative routes the task at random.
    Without the opt-in, no request goes to either service.

To locate addresses offline, without third-party services, use a GeoIP
database in MaxMind DB format (e.g., DB-IP's free IP to City Lite; see the
[plugin's
README](https://github.com/elixir-cloud-aai/foca-plugins/tree/dev/plugins/tes/routing/distance)),
which the image doesn't contain: add it in an image derived from that of
proTES (see [Plugin images](plugin-images.md)), or, with the Helm chart,
mount it read-only from a volume of your own into the app (see [Volumes of
your own](deployment.md#volumes-of-your-own); the Celery worker runs no
plugins and needs no copy, unless a plugin defines `on_task_finished` or
`on_stage_finished`, see [Finished tasks](#finished-tasks) and [Finished
stages](#finished-stages)), and set it in the overlay (`offline` is
the default provider of the plugin; it needs the database, and the app
doesn't start without the file):

```yaml
plugins:
  available:
    tes.routing.distance:
      distribution: foca-plugin-tes-routing-distance
      config:
        provider: offline
        database: /opt/geoip/dbip-city-lite.mmdb
  pipeline:
    - id: route
      alternatives:
        - plugin: tes.routing.distance
        - plugin: generic.routing.random
```

From version 0.3.0 (in the image), the plugin's
setting `measure_input_bytes` (off by default) lets it also measure the
sizes of the inputs of the tasks it routes; with [accounting of resource
usage](configuration.md#accounting-of-resource-usage), proTES then records
an estimate of the input data that each task moved between sites (see
[Estimated input data
transfers](configuration.md#estimated-input-data-transfers)). The gateway
then sends one `HEAD` request per input URL, to public hosts only, through
FOCA's guarded HTTP client, and measures nothing where private addresses
are allowed (see [Input bytes per
location](https://github.com/elixir-cloud-aai/foca-plugins/tree/foca-plugins-v0.5.0/plugins/tes/routing/distance#input-bytes-per-location-opt-in)
in the plugin's README).

### Routing by order

To route by the order of `custom.tes.backends` instead, with FOCA's ordered
failover (`foca.routing.ordered`: the TES instances of each registry
shuffled, the next one if a TES instance didn't accept the task), replace
the pipeline (overlays replace lists); no third-party services are called:

```yaml
plugins:
  pipeline:
    - id: route
      alternatives:
        - plugin: foca.routing.ordered
```

### Data placement (opt-in)

The image also contains the data placement plugin of foca-plugins,
`tes.data.placement` (distribution `foca-plugin-tes-data-placement`;
experimental), which is not enabled. It gives workflow
engines one **logical work dir** (a URL prefix, for example `s3://work/`)
across the storage of several Nodes, and keeps a **location index**: it
records at which Node's storage each output of a task was written (when a
TES instance accepted the task), and rewrites the logical input URLs of
later tasks of the same user to the Node that holds the object. Only the
copy of the task sent to the TES instance is rewritten; the task that
proTES stores and returns keeps its logical URLs. Each user's objects are
kept in a **directory of their own** at each Node (see "Owner directories"
below). It rejects tasks that would forward a logical URL unresolved:
`422` for outputs in the logical work dir (outputs must go to a Node's
storage), and for logical inputs of unknown location if no
`default_node` is set. It also rejects tasks without an owner that use the
work dir or a Node's storage (`403`), other spellings of URLs at the host
of a prefix (`400`, for example `http://` for an `https://` prefix, or
another number of slashes), and tasks with more than `max_task_urls`
input and output URLs (`422`). See the [plugin's
README](https://github.com/elixir-cloud-aai/foca-plugins/tree/foca-plugin-tes-data-placement-v0.3.1/plugins/tes/data/placement)
for all its settings, what it stores and its limits (for example, routing
doesn't use the index yet, and the plugin passes no storage credentials).

To enable it, make it available with its settings and add a step to the
pipeline (overlays replace lists, so repeat the routing step):

```yaml
plugins:
  available:
    tes.data.placement:
      distribution: foca-plugin-tes-data-placement
      config:
        prefix: s3://work/
        nodes:
          node-a:
            prefix: s3://node-a-work/
          node-b:
            prefix: https://storage.example.org/work/
        default_node: node-b
        # the window of the users' write budgets (the default, 1 day): at
        # most the store's `max_ttl` for the plugin
        budget_window: 86400
        # most input and output URLs per task (the default)
        max_task_urls: 1000
        # all users share one layout at each Node, as with the plugin's
        # 0.1.0: single-tenant deployments only
        # shared_work_dir: true
      # room for the index entries of about 14 users with full write
      # budgets (about 4.6 MB each at the defaults; FOCA's default: 16 MiB)
      store:
        max_namespace_size: 67108864
  pipeline:
    - id: placement
      alternatives:
        - plugin: tes.data.placement
    - id: route
      alternatives:
        - plugin: generic.routing.random
```

Its main settings (all in the README):

- `prefix` and `nodes` (required): the logical prefix, and the physical
  prefix of the storage of each Node, by Node name; prefixes must not
  overlap. Backends may name their Node with a label (`node_label`, by
  default `node`, for example `labels: {node: node-a}` in
  `custom.tes.backends`), which the plugin uses for an annotation only.
- `default_node`: the Node that holds logical objects the index doesn't
  know (for example staged inputs, or expired entries); without it, tasks
  reading such objects are rejected.
- `ttl` (by default the store's `max_ttl`): how long index entries are
  kept; set the store's `max_ttl` for the plugin to at least the retention
  of the work dir, and size its namespace for it (see "Plugin store"
  below: a longer `ttl` multiplies what each user keeps).
- `max_task_urls` (by default 1000), `max_urls`, `max_lookups`,
  `max_writes_per_owner` and `budget_window`: limits per task (all input
  and output URLs; logical inputs and outputs at Nodes; index reads), and
  the write budget of each user (by default 1000 index entries per day).
- `index_unattributed_clients` (by default `false`): whether service
  clients that name no user they act for get an index and a directory
  (shared by all users behind such a client); without, their tasks that
  use the work dir or a Node's storage are rejected (`403`).
- `owner_qualified_urls` (by default `false`): whether URLs may name the
  caller's own directory (see "Owner directories" below), which they then
  keep, so that a workflow engine can use that directory as its work dir.
  Not together with `shared_work_dir`.
- `shared_work_dir` (by default `false`): whether all users share one
  layout below each Node's prefix, as with the plugin's 0.1.0. **Only for
  single-tenant deployments:** the tasks of any user can then read,
  overwrite or delete the objects of others, as far as the backends'
  storage credentials allow. The plugin logs a warning when it is on.

Keep the step's `on_failure` at `fail` (the default): with `skip`, a failed
step would forward logical URLs unchanged.

**Pipelines of clients:** a task that names a preset or an inline pipeline
(see [Choices of clients](#choices-of-clients)) runs it instead of
`plugins.pipeline`, so without the placement step it forwards logical URLs
unchanged and its outputs aren't indexed.

**Security requirement:** without the placement step, the separation of the
users' directories is lost, too: URLs at a Node's storage reach the TES
instance as the client wrote them, so any user who may choose such a
pipeline or preset can read, overwrite or delete the objects in the
directories of others, as far as the backends' storage credentials allow.
If the default pipeline has the step, the app logs a warning at startup if that
pipeline, or one that clients can choose (presets) or write (`inline`), doesn't
always run it: because the step is missing, has alternatives of the phase
`forward`, or has `on_failure: skip`. It starts nevertheless. With client
pipelines enabled, always put the step into `plugins.client_pipelines.prepend`
too (it runs before every chosen pipeline, and clients can't remove it), and set
`client_selectable: false` in the plugin's entry of `plugins.available`, so that
clients can't add it a second time.

**Switching it on:** during a rolling update, pods that still run the old
config forward logical URLs unchanged and index nothing. Let clients use
the logical prefix only once all pods run the new config (with the Helm
chart, the pods restart when the ConfigMap changes).

**Recorded at acceptance:** the plugin records outputs when a TES instance
accepts the task, not when the outputs are written. Of two tasks that
write the same logical path at different Nodes, the index names the Node
of the one accepted last, even if the other finishes last; and an output
whose recording fails (for example a store error, or a process that stops
right after the TES instance accepted the task) stays unrecorded: its
readers go to the default Node, or are rejected. Give each run a work dir
of its own below the logical prefix (see "Limits" in the README).

**Stages:** the plugin also runs for [further stages](#finished-stages)
of tasks, in the `forward` phase: it resolves their logical input URLs and
maps URLs at a Node's storage into the owner's directory, also if a stage
plugin resubmits the task as its owner created it (`event.task`, which
keeps its logical URLs). If it rejects a stage, the task finishes as its
last stage did. The outputs of the first stage are recorded in the index
when the TES instance accepts it; those of later stages aren't, so a later
stage should write the same outputs as the first. The plugin maps the URLs of
tasks as their owners write them, so a next stage must use those of
`event.task`: the URLs of `event.remote` are mapped already and would get the
owner's directory twice (unless `owner_qualified_urls` is `true`).

**Owner directories:** each user (the owner: issuer, subject type,
subject, and the user a service client acts for) gets a directory below
each Node's prefix, named by the first 32 hexadecimal digits of a SHA-256
hash of the owner (see "Owner directories" in the README for how to
compute it). Every URL of a task in the logical work dir or at a Node's
storage is mapped into the caller's directory, so a task can't name the
objects of another user: `s3://node-a-work/run/1/out.txt` is sent as
`s3://node-a-work/<owner>/run/1/out.txt`. Clients name the logical URL or
the plain URL at a Node, never the form with the directory (that would be
mapped again, unless `owner_qualified_urls` is `true`). Tools that read or write a Node's storage outside proTES
(for example inputs staged at the `default_node`, an engine that reads
its work dir directly, or clients that fetch outputs) must use
`<Node prefix><owner>/...`. A user acting through a service client and
the same user calling directly are different owners.

!!! warning "Owner directories need the storage's help, too"

    The directories keep the tasks of one user from naming the objects of
    another in their input and output URLs, as far as the plugin
    recognises them as URLs of a Node's storage. A backend that holds
    storage credentials for a Node's whole prefix can still reach every
    directory through an address of the storage that the settings don't
    name (for example another host name of the same storage), or through
    the tasks' own commands. Scope the backends' storage credentials per
    user or per task where users must not reach each other's objects.

**Plugin store:** the index is kept in FOCA's plugin store (see [Plugin
store](operations.md#plugin-store)), which proTES keeps in its database,
shared by all processes and replicas; don't turn it off for the plugin
(`store.enabled: false`), or each process keeps an index of its own and
sends readers of outputs it didn't record to the default Node. Set the key
secret of the store (`plugins.defaults.store.key_secret`, or
`FOCA_PLUGINS_STORE_KEY_SECRET`; with the Helm chart
`pluginStore.existingSecret`), so that the hashes of owners and paths in
the keys are keyed. Each entry takes about 150 bytes of the plugin's
namespace (`max_namespace_size`, by default 16 MiB), and one user can keep
up to `max_writes_per_owner` × (`ttl` / `budget_window` + 1) entries alive:
at the defaults and a `ttl` of 30 days about 31,000 (about 4.6 MB), so
about 3 users with full write budgets fill 16 MiB. When it is full, the
outputs of all users' tasks aren't recorded, and their readers go to the
default Node, until entries expire. Size `max_namespace_size`, `ttl` and
the budget for the users you expect (see "Sizing the store" in the
README); a longer `max_ttl` needs a larger namespace or a smaller budget.
The index holds Node names per user and hashed logical path, no URLs,
credentials or task content; the plugin listing
(`GET /ga4gh/tes/v1/plugins`) shows what it keeps (`data_stored`).

!!! warning "`budget_window` must not exceed the store's `max_ttl`"

    The store caps the lifetime of the plugin's write budget counters at
    its `max_ttl` for the plugin (`store.max_ttl` of the plugin's entry in
    `plugins.available`, else `plugins.defaults.store.max_ttl`; by default
    30 days). With a `budget_window` longer than that, the plugin fails
    **every task** (`503`, logged with both values). FOCA tells
    plugins the `max_ttl` only when they handle a request
    (`ctx.store.max_ttl`), so the app starts with such settings, and the
    first task fails: check both values when you change either.

### Energy labels (opt-in)

The image also contains the energy label plugin of foca-plugins,
`tes.metrics.energy-label` (distribution
`foca-plugin-tes-metrics-energy-label`; experimental), which is not enabled.
It grades each completed task like an energy label, from A (lowest) to G
(highest), against earlier tasks of the same tool, and leaves the grades as a
[note](#notes-for-the-owner) in the task's usage record, which only the
owner of the task gets.

To enable it, turn on [accounting with estimates of energy and
emissions](configuration.md#energy-and-emissions), which the grades are
made from, and make the plugin available:

```yaml
custom:
  accounting:
    enabled: true
    footprint:
      enabled: true
      # gCO2e/kWh per grid zone (label `carbon.zone` of the TES instances):
      # examples, set current values; without, only the energy is graded
      intensities:
        SE: 22.6
        DE: 333.77
plugins:
  available:
    tes.metrics.energy-label:
      distribution: foca-plugin-tes-metrics-energy-label
      config:
        # fewest earlier tasks of the same tool for a grade (the default)
        min_peers: 20
        # earlier tasks of a tool that are kept, the newest (the default)
        window: 100
```

The plugin keeps data of several users, so the app and the Celery worker
don't start without the key secret of the plugin store (see [Data of several
users](#data-of-several-users)). It needs no pipeline step: proTES calls it
for every finished task, so clients can't turn labels on or off for their
tasks. Keep `custom.task_events.max_note_size` at 1024 or more (by default
2048), or proTES drops the labels.

!!! warning "The Celery worker then loads all plugins"

    The worker calls the plugin, and for that it loads every plugin of
    `plugins.available`, so it needs the files that they check, like the
    app. For example, routing by distance with `provider: offline` needs its
    GeoIP database in the worker, too (with the Helm chart, don't set
    `worker.extraVolumes: []`). If a plugin can't be loaded there, tasks run
    as usual, but none gets a label or counts as an earlier task: the log of
    the worker then says `Plugins not told that the task finished`.

Its main settings (for all of them, what the plugin stores and how to
size its store, see the [plugin's
README](https://github.com/elixir-cloud-aai/foca-plugins/tree/foca-plugin-tes-metrics-energy-label-v0.1.0/plugins/tes/metrics/energy-label)):

- `min_peers` (by default 20, at least 5): fewest earlier tasks of a class
  that a task is graded against.
- `window` (by default 100, at least `min_peers`): how many earlier tasks of a
  class are kept, the newest ones.
- `min_owners` (by default 5): fewest other owners that these tasks come from.
  Lower values let users learn more about the tasks of others.
- `max_peers_per_owner` (by default 4): most earlier tasks of one owner that
  count.
- `max_grades_per_owner` (by default 20): most tasks per class and day that
  one owner gets grades for.

**What owners see:** in `GET /tasks/{id}/usage`, under
`plugin_notes."tes.metrics.energy-label"`:

```json
{
  "basis": "allocation-based estimate",
  "class": "https://bio.tools/bwa@0.7.17",
  "scale": "A (lowest) to G (highest): seven equal bands of the percentile among earlier tasks of the same class",
  "requested_energy": {"grade": "C", "peers": 40, "value_kwh": 0.017},
  "co2e": {"grade": "B", "peers": 40, "value_g": 1.4}
}
```

- `requested_energy` grades the energy that the task requested, before PUE
  and grid, so not where it ran; `co2e` grades the emissions that this became
  where it ran (left out if the carbon intensity is unknown). It covers the
  emissions of operation only, not the embodied emissions of the hardware
  (manufacturing, transport, disposal).
- `value_kwh` and `value_g` are the task's own values; `peers` is the number of
  earlier tasks that it was graded against, rounded down to a multiple of 5.
- There is no note if neither value could be graded.

The totals of `GET /usage` and the execution reports hold nothing of the
labels, and admins don't get those of other users' tasks.

**Method:** a task's class is its tool and version: the bio.tools or RRID
identifier from its tags (those listed in `custom.accounting.reports.tags`,
by default both), else the repository of its image. Each value is
compared with those of the last `window` completed tasks of the class, of
other owners only. Its percentile among them is cut into seven equal bands,
A to G. To keep values of other users' tasks private, values are compared in
steps (a factor of about 1.4 for the energy).

**Limits:**

- **Requested, not used resources:** the grades rest on the allocation-based
  estimate, which takes requested CPU cores and RAM as fully used. A task that
  requests more than its peers gets a worse grade, whether or not it uses it.
  [Measured usage](configuration.md#measured-usage) is never graded, as the
  values that tasks report aren't verified.
- **Only trusted images:** tasks whose image isn't in the namespaces of
  `custom.accounting.reports.images` get no label, also with a tool tag, and
  neither do tasks that didn't complete or have no estimate.
- **Classes depend on the engine:** workflow engines that run all steps in one
  image (for example, Snakemake) put them all into one class, so that the
  grades compare different tools and say little. Tool tags on the tasks give
  them classes of their own.
- **Service clients count as one owner:** all users of a service that submits
  tasks for them (for example, a WES) share its limits, and their tasks
  aren't peers of each other. A gateway with few owners often gives no grades,
  and neither does one that starts to collect peers.
- **Inputs aren't known:** tasks of one tool may need different resources for
  different inputs.
- **Cooperating accounts:** a person with several accounts can find out the
  steps of a few tasks of others (see "Privacy" in the README, also for how to
  raise the limits).

### Measured usage (opt-in)

The image also contains the plugin `tes.metrics.usage` of foca-plugins
(distribution `foca-plugin-tes-metrics-usage`; experimental), which is not
enabled. It lets tasks measure the CPU time, peak memory and block I/O that
they really use: it puts a small collector around each command of the task,
and the values go into the task's usage record, next to the estimate from
the requested resources, for the owner of the task only (see [Measured
usage](configuration.md#measured-usage) for how proTES reads them).

The plugin changes the tasks that it runs for, so offer it as a
[preset](#presets-for-roles) that users choose per task, never in the default
pipeline:

```yaml
custom:
  accounting:
    # without accounting, tasks are wrapped, but nothing is recorded
    enabled: true
plugins:
  available:
    tes.metrics.usage:
      distribution: foca-plugin-tes-metrics-usage
      config:
        # image of the collector, of the plugin's version, by digest
        image: docker.io/elixircloud/foca-plugin-tes-metrics-usage-collector@sha256:ad70c5811f5fef5c563ece5243fafaa92fabbceaecde0c28d5e55c6b24aa8abc
  presets:
    measured:
      - id: route
        alternatives:
          - plugin: generic.routing.random
      # last of the plugins that change the request
      - id: usage
        alternatives:
          - plugin: tes.metrics.usage
  client_pipelines:
    enabled: true
    allowed: [presets]
```

Users then add the tag `"gateway.pipeline": "measured"` to a task. All other
tasks are sent as before.

**What it needs:**

- [Accounting](configuration.md#accounting-of-resource-usage) turned on.
- TES instances that can pull the image of the collector (Linux on amd64 or
  arm64; all executors of a task must run on the same architecture), and that
  let the image's user (65532) write to the volumes of a task. **On others, the
  tasks of the preset fail**, for example on a Funnel that creates the volumes
  as root. If you have such TES instances, tell users to also pin their tasks to
  the others, with the tag `gateway.backends` (see [Choices of
  clients](#choices-of-clients)).
- No key secret: the plugin stores nothing.

**What changes for tasks of the preset:**

- They get a volume (`/vol/usage`), a first executor that copies the
  collector there, and a last one that repeats the values. These need time and
  resources of their own, and are part of the usage records and estimates.
- Tasks with an input, output or volume in `/vol/usage` or at one of its parents
  (`/vol`, `/`), with a working directory or stream file in it, or with relative
  paths or paths with `..` in any of these, are rejected (`422`).
- The stored task, which clients get, lists the added executors. Their logs
  are hidden from the owner unless they failed.

The values are reported by the task and not verified, so don't bill by them.
For all settings, see the [plugin's
README](https://github.com/elixir-cloud-aai/foca-plugins/tree/foca-plugin-tes-metrics-usage-v0.1.0/plugins/tes/metrics/usage).

See also [Plugins that add executors](#plugins-that-add-executors).

### Counting repeated tasks (opt-in)

The image also contains the plugin `tes.cache.tasks` of foca-plugins
(distribution `foca-plugin-tes-cache-tasks`; experimental), which is not
enabled. It counts the tasks that repeat an earlier task of the same owner,
with the same inputs, and the computing time that a cache of results could
have saved. It **only counts**: every task still runs, and no result is
reused.

To know whether the inputs are the same, it adds an executor to the task that
hashes them (the hash step). Offer it as a [preset](#presets-for-roles) that
users choose per task:

```yaml
custom:
  tes:
    backends:
      - type: ga4gh-tes
        url: https://tes.example.org
        auth: none
        # identifier of the TES instance for `backends` below
        id: tes-a
plugins:
  available:
    tes.cache.tasks:
      distribution: foca-plugin-tes-cache-tasks
      config:
        # image of the hash step, of the plugin's version, by digest
        step_image: docker.io/elixircloud/foca-plugin-tes-cache-tasks-hashstep@sha256:3394d509435c45e4c52669b95cee7e5a207a5e89f8c131e1ea89cd77486055c6
        # the TES instances that get the hash step; none by default
        backends:
          tes-a:
            # RAM of tasks that request none; without, they get no hash step
            default_ram_gb: 2
  presets:
    count-repeats:
      - id: cache
        alternatives:
          - plugin: tes.cache.tasks
      - id: route
        alternatives:
          - plugin: generic.routing.random
  client_pipelines:
    enabled: true
    allowed: [presets]
```

Users then add the tag `"gateway.pipeline": "count-repeats"` to a task. All
other tasks are sent as before and aren't counted.

**What it needs:**

- **The key secret of the plugin store** (`FOCA_PLUGINS_STORE_KEY_SECRET` for
  the app and the worker; with the Helm chart, `pluginStore.existingSecret`).
  They don't start without it, as the plugin keeps data of several users (see
  [Data of several users](#data-of-several-users)). Leave its store on. If the
  store had no key secret before, plugins no longer find the entries that they
  stored under keys derived from users, for example the location index of the
  data placement plugin.
- **TES instances listed in `backends`**, by the `id` of their entry in
  `custom.tes.backends`, or by their URL if they have none. List only
  instances of TES 1.1 on Linux/amd64 that can pull the image and let
  its user (65532) read the inputs. proTES' CI runs the step on Funnel; on
  TESK, only a shell command in its place was tested. Don't list Poiesis yet: it ends tasks whose executors
  together take more than 5 minutes.
- **`custom.task_stages.max_stages` of 2 or more and
  `custom.controllers.post_task.max_log_size` above 0** (as by default): if
  the hash step breaks a task, proTES sends the task again without it.

- **`max_task_bytes` of the plugin at most
  `custom.controllers.post_task.max_inline_content`** (both 128 KiB by
  default). Otherwise proTES could refuse a task that only the hash step made
  too large, with `503`, and not send it without the step. So the app refuses to
  start if the value of a TES instance in `backends`, set or by default, is
  larger, even if no pipeline has the plugin.

**Which tasks are counted:** mainly those that

- have images pinned by digest, at least one input with a URL, at least one
  output, and requested RAM (or `default_ram_gb`);
- have no input, output or volume at, above or below `/.tes-cache`, `/usr`,
  `/lib`, `/lib64`, `/bin`, `/sbin` or `/etc`;
- have an owner; tasks of service clients count only if the client names the
  user that it acts for;
- are among the first 500 of their owner that get the step on a day (UTC;
  `owner_daily_tasks`).

Others run without the step. For all conditions, see the [plugin's
README](https://github.com/elixir-cloud-aai/foca-plugins/tree/foca-plugin-tes-cache-tasks-v0.1.0/plugins/tes/cache/tasks).
Tell your users to add the tag `"cache.network": "true"` to tasks that use the
network, as their results may change with the same inputs: they get no step.
The plugin can't notice this itself. The tag `"cache.mode": "off"` turns the
step off for any task.

**What changes for tasks of the preset:** the time of the step is part of the
[usage record](configuration.md#accounting-of-resource-usage), its estimates and
the [energy label](#energy-labels-opt-in). If the step breaks a task and proTES
sends it again, they cover both runs.

**What the plugin stores:** per owner, hashes of the inputs of tasks with the
tasks' identifiers and run times, for `cache_ttl` seconds (by default 7 days).
They belong to a user, so they are personal data.

**Reading the counts:** they are in the plugin store, per day and for all
owners together, and name no user or task:

```javascript
db.plugin_store.find(
  { ns: "foca-plugin-tes-cache-tasks", key: /^report:/ },
  { key: 1, n: 1 },
)
```

`hashed` is the number of tasks with known hashes, `repeats` those that
repeat an earlier one, and `saved_run_seconds` and `saved_core_seconds` what
the repeats took. Entries expire with the store's `max_ttl`, so read them in
time. The README also has the other counts, all settings and how to size the
store.

### Plugins that add executors

These points hold for both `tes.metrics.usage` and `tes.cache.tasks`:

- **A preset replaces the default pipeline.** Tasks that choose it skip all
  steps of `plugins.pipeline`. So before you offer a preset, put the steps that
  must run for every task into `client_pipelines.prepend`, above all
  `tes.data.placement`: without it, users who choose the preset can read,
  overwrite or delete the objects of others at a Node's storage (see "Security
  requirement" in [Data placement](#data-placement-opt-in)). The app logs a
  warning at startup that names the presets that lose `tes.data.placement`, and
  a general one (of FOCA) with the steps of the default pipeline that clients
  can skip.
- **Never use both in one pipeline.** When a task finishes, proTES takes the
  answer of only one of them (see [Finished stages](#finished-stages)), so the
  logs of the executors that the other one added would be shown to the owner,
  and the rerun of `tes.cache.tasks` could be lost. The app refuses to start if
  the default pipeline or a preset that clients can choose has both, also as
  alternatives of one step, or with the steps that are added to every preset
  (`client_pipelines.prepend` and `append`). It also refuses if clients may write
  pipelines (`inline`) and these added steps alone have both. Separate presets
  are fine: a task has one pipeline. The steps that clients write aren't checked
  when a task is created: if you allow them, set `client_selectable: false` in
  the entries of both plugins.
- **Forks:** the app knows the plugins by their names in `plugins.available`
  (`tes.metrics.usage`, `tes.cache.tasks`, `tes.data.placement`), which are
  those of their entry points, whatever distribution provides them. It checks a
  fork that keeps the name like the plugin itself, but not one with a name of
  its own: then follow these rules yourself. A fork that has no `max_task_bytes`
  in the settings of its `backends` isn't checked for it.
- **All new tasks get stages** once one of them is available, also those that
  don't choose the preset: proTES stores more with each task (see [Task
  stages](operations.md#task-stages)).
- **The Celery worker loads all plugins** of `plugins.available`, so it needs
  the files that they check, like the app (for example, the GeoIP database of
  routing by distance with `provider: offline`). Carbon routing plugins with
  `live` also fetch their values in each worker process then (see "Rate
  limits" in [Live carbon
  intensity](configuration.md#live-carbon-intensity)).
- **To turn one off, take its preset away first** and let the tasks that use
  it end, then remove the plugin. Otherwise the owners see no executor logs of
  these tasks (see [Executor logs that no plugin could
  judge](#executor-logs-that-no-plugin-could-judge)).
- **Change image and plugin together:** the digests above are of the versions
  that the image of proTES contains. Before you change them, take the preset
  away and let the tasks that use it end: proTES recognizes tasks with measured
  usage by the image in the settings.

## Installing and enabling plugins

Plugins are Python packages that register their plugin classes as entry
points of the group `foca.plugins`; install them in an image derived from
that of proTES (see [Plugin images](plugin-images.md)). Only plugins listed in
`plugins.available`, by their identifier (the entry point name), are loaded;
FOCA's built-in plugins (`foca.*`) are always available. Entries may pin the
distribution and version, set the plugin's admin settings (`config`), and
limit it to roles (`roles`). The app refuses to start if a plugin of the
list or of the pipeline can't be loaded, e.g., because it isn't installed
or doesn't support the TES API.

The routing plugins are examples of plugins from
foca-plugins; further ones need a derived image. To enable a plugin that the
image contains, list it in `plugins.available` (installed is not enabled).
The image also contains the carbon-aware routing plugins of the release
train (`generic.routing.carbon` and `tes.routing.carbon`), its data placement
plugin (`tes.data.placement`, see [Data placement](#data-placement-opt-in))
its energy label plugin (`tes.metrics.energy-label`, see [Energy
labels](#energy-labels-opt-in)), and the plugins `tes.metrics.usage` (see
[Measured usage](#measured-usage-opt-in)) and `tes.cache.tasks` (see [Counting
repeated tasks](#counting-repeated-tasks-opt-in)), which are not enabled either. The
image doesn't contain the train's Crypt4GH plugin (`tes.data.crypt4gh`).

## Choices of clients

Authenticated clients may choose among the TES instances of a task with the
tag `gateway.backends`, a JSON object such as
`{"type": "allow", "backends": ["https://tes.example.org"]}` (types
`order`, `allow` and `forbid`; `plugins.client_backends`), and, if the
admin enables it (`plugins.client_pipelines`, off by default), their own
pipeline or a preset of the admin (`plugins.presets`) with the tag
`gateway.pipeline`. Other tags under `gateway.` are reserved for proTES:
tasks that set them are rejected with `400 Bad Request`. The stored task
keeps the client's tags; TES instances get no tags under `gateway.`.

Each choice applies to its task only: other tasks, also concurrent ones,
run their own choices or the default pipeline. FOCA's plugin engine
validates the choices before any plugin runs; tasks with invalid choices
are rejected with `400 Bad Request` and not stored, e.g., an unknown
preset, a plugin that isn't available to the caller (`plugin not
available: <id>`), invalid JSON, or a choice that the admin disabled
(`plugins.client_pipelines.enabled`, `plugins.client_backends.enabled`).

- `gateway.pipeline`: the name of a preset, or a pipeline as a JSON array
  of steps, as in `plugins.pipeline` (e.g.,
  `[{"id": "route", "alternatives": [{"plugin": "foca.routing.ordered"}]}]`),
  from the plugins that the admin made available to clients
  (`client_selectable` and `roles` in `plugins.available`). The chosen
  pipeline replaces the default one, between the steps of
  `plugins.client_pipelines.prepend` and `append` (by default, FOCA's
  ordered failover if no step of the client routes the task).
- `gateway.backends`: `order` puts the listed TES instances first, `allow`
  keeps only them, and `forbid` drops them, each in the order of proTES
  otherwise. Only TES instances that proTES would use anyway count
  (configured, or discovered and verified in a registry): others are
  discarded and recorded in the task's provenance, so clients can't make
  proTES use other TES instances. An `allow` of identifiers only (no URLs),
  none of which names a TES instance of proTES (configured, or discovered
  and verified), is rejected with `400 Bad Request` (problem type
  `invalid-backends`) and not stored; one whose TES instances can't run
  the task gets `400` as well, naming the fields (`503` while their TES
  version is unknown; see [TES versions](tes-versions.md)), and so does a
  pin to unknown identifiers if no TES instance can run the task; an
  `allow` whose TES instances are all discarded leaves none, and the task
  fails with `503 Service Unavailable`.

Users (role `user`) list what they may choose with `GET /ga4gh/tes/v1/plugins`
(the plugins that they may choose, the presets, the limits of
`plugins.client_pipelines` and `plugins.client_backends`, and the tag
prefix), and get a plugin with `GET /ga4gh/tes/v1/plugins/{plugin_id}`.
The listing has only the plugins that the caller may use in pipelines of
its own (with `plugins.client_pipelines` enabled for inline pipelines, and
`client_selectable` and `roles` in `plugins.available`), and the steps
of the default pipeline (and of `prepend` and `append`) only for callers
who may choose pipelines (a preset for their roles, or
`plugins.client_pipelines` enabled for inline pipelines): with the
defaults, its `plugins` and `default_pipeline` are empty.
Each plugin is listed with the data it sends to third parties
(`data_transfers`), the data it keeps in its store (`data_stored`) and the
store's mode (`storage`: `shared`, `local` or `off`; see [Plugin
store](operations.md#plugin-store)). The public service info tells whether
clients may choose, in its field `gateway`, without naming plugins. For
example, with `curl` and an access
token in `TOKEN` (in Bash), for a preset `fast` of the admin and a TES
instance of the deployment:

```bash
curl -H @<(printf 'Authorization: Bearer %s\n' "$TOKEN") https://protes.example.org/ga4gh/tes/v1/plugins
curl -H @<(printf 'Authorization: Bearer %s\n' "$TOKEN") -H "Content-Type: application/json" \
  -d '{"executors": [{"image": "alpine", "command": ["echo", "hello"]}],
       "tags": {"gateway.pipeline": "fast",
                "gateway.backends": "{\"type\": \"allow\", \"backends\": [\"https://tes.example.org\"]}"}}' \
  https://protes.example.org/ga4gh/tes/v1/tasks
```

With [py-tes](https://github.com/ohsu-comp-bio/py-tes):

```python
import json

import tes

client = tes.HTTPClient("https://protes.example.org", token="<access token>")
task = tes.Task(
    executors=[tes.Executor(image="alpine", command=["echo", "hello"])],
    tags={
        "gateway.pipeline": "fast",
        "gateway.backends": json.dumps(
            {"type": "allow", "backends": ["https://tes.example.org"]}
        ),
    },
)
task_id = client.create_task(task)
```

To run a fetched task again, drop the tags that proTES wrote (all under
`gateway.` except `gateway.pipeline` and `gateway.backends`, see [Gateway
tags](api.md#gateway-tags)) and the fields that TES servers set (e.g.,
`id`, `state`, `logs`, `creation_time`); otherwise, the task is rejected.

### Choices forwarded for users

A service client that names the user it acts for (`on_behalf_of`, see
[Acting for users](access-control.md#acting-for-users)), for example, a
workflow engine that forwards the tags of a user's run, makes the choices
for that user. proTES checks them against both: a pipeline (a preset, a pipeline as
JSON, or the plugins in it) is allowed only if the client and the named
user may each choose it, i.e., each has one of the `roles` of
`plugins.client_pipelines` and of the plugins in `plugins.available`
(roles that aren't set allow everyone). The user gets no choice through
the client that the user isn't granted directly, and the client none that
it isn't granted itself. Refusals are those of direct requests (`400 Bad
Request`, problem type `invalid-pipeline`, with the same `detail`), and
the task isn't stored. Clients that name no user choose with their own
roles.

The named user's roles are those that global role rules (`g`, for
example, in `security.access_control.policies`) grant to the user, as stored (the
user's subject namespaced by the client's issuer, prefixed with
`security.access_control.subject_prefix`), also through other roles. Roles
from groups (`security.access_control.group_mapping`) need the user's
token, which proTES doesn't get from the client: a choice limited to such
roles (for example, the role `user`) is refused for named users. To offer
a preset to everyone behind a client, leave its plugins' `roles` and those
of `plugins.client_pipelines` empty (the client still needs to be allowed
to create tasks); to offer it to some users only, grant them the role by
rules, for example, `[g, "user:<issuer>|<sub>", green]`.
Choices of backends (`gateway.backends`) have no roles: a named user may
choose the backends that the client may. The listing of choices
(`GET /ga4gh/tes/v1/plugins`, below) shows the client's own choices, not
those of the users it names.

### Presets for roles

To let clients choose among pipelines that you wrote, without letting them
send pipelines of their own, enable client pipelines for presets only
(`allowed: [presets]`) and limit the plugins of each preset to the roles
that may use it (`roles` in `plugins.available`; an empty list, the
default, means any authenticated caller). Tasks without the tag
`gateway.pipeline` keep the default pipeline. For example, a preset
`locality` that routes by distance to the input data, for callers with the
role `green`, with random routing as the default and as the fallback (for
the database, see [Routing by distance to the data](#routing-by-distance-to-the-data-opt-in)):

```yaml
plugins:
  available:
    generic.routing.random:
      distribution: foca-plugin-generic-routing-random
    tes.routing.distance:
      distribution: foca-plugin-tes-routing-distance
      roles: [green]
      config:
        provider: offline
        database: /opt/geoip/dbip-city-lite.mmdb
  pipeline:
    - id: route
      alternatives:
        - plugin: generic.routing.random
  presets:
    locality:
      - id: route
        alternatives:
          - plugin: tes.routing.distance
          - plugin: generic.routing.random
  client_pipelines:
    enabled: true
    allowed: [presets]
```

A client then opts a task into the preset with the tag
`"gateway.pipeline": "locality"`. A caller who may create tasks but lacks
the preset's role gets `400 Bad Request`; a caller who may not create tasks
at all (under the default access-control policy, one without the `user`
role) gets `403 Forbidden` before the preset is checked.
Give the role `green` to groups (`security.access_control.group_mapping`)
or to users by rules; service clients that name users choose the preset
only for users granted the role by rules (see [Choices forwarded for
users](#choices-forwarded-for-users)). To offer a preset to everyone who
may create tasks, leave its plugins' `roles` empty: under the default
policy, only the role `user` creates tasks, so `roles: [user]` restricts
nothing for direct requests, but refuses the preset for users named by
service clients.
`GET /ga4gh/tes/v1/plugins` lists the presets that the caller may choose. A preset replaces the default pipeline, so steps that
must run for every task, such as policies, belong in each preset too, or
in `plugins.client_pipelines.prepend` (see [per-request
choices](https://foca.readthedocs.io/en/latest/configuration/plugins/#per-request-choices)
in FOCA's documentation). With the example above, the app warns on startup
that `client_pipelines.prepend` lacks the step `route`: this is expected,
as the preset routes the task itself and the default pipeline has no
other steps.

### Tag contract for clients

The tags below are a contract between clients and proTES, not part of the
TES specification: TES tags are a string map that any TES client can set,
and the specification leaves their meaning to implementations. A client
that sends a task to proTES and opts into a preset accepts that proTES may
change the task as the preset says (for example, which TES instance runs
it); TES instances run the task that they get. The contract is **experimental**:
names and values may change, and it may later become a formal extension of
proTES (data models or endpoints) once the tags have been used in practice.

| | `gateway.pipeline` | `data.release` |
| --- | --- | --- |
| Values | the name of a preset (for example `locality`), or, if the admin allows inline pipelines, a pipeline as JSON | `true` (planned; may change with the plugin below) |
| Set by | the client that submits the task, for all tasks of a run or per task | the author of the workflow, on the steps whose outputs may leave the site that computed them (for example, the step that writes an anonymized summary) |
| Who may use it | the deployment's admin decides: which presets exist, and which roles may choose them (see [Presets for roles](#presets-for-roles)) | anyone; the tag is a statement of the workflow's author, not a permission |
| What proTES does | runs the preset instead of the default pipeline and records it in the gateway tags (`gateway.pipeline_source`, see [Gateway tags](api.md#gateway-tags)); TES instances don't get the tag | nothing yet: it stores the tag with the task and passes it to the TES instance like any other tag of the client |
| Status | available | planned: an egress policy plugin that routes a task to the site of its inputs that are not releasable, or refuses it ([foca-plugins#117](https://github.com/elixir-cloud-aai/foca-plugins/issues/117)) |

How clients set the tags:

- **TES clients**, such as `curl` or py-tes, set them in the task's `tags`
  (see the examples above).
- **Workflow engines** that send tasks to a TES set the tags of their
  configuration on each task, for example Nextflow's
  [nf-ga4gh](https://github.com/nextflow-io/nf-ga4gh#readme) plugin
  (`tags` in its `tes` scope). That fits `gateway.pipeline`, which usually
  applies to all tasks of a run. Marking single steps with `data.release`
  needs tags per step, which depends on what the engine offers.
- **WES servers** that send the tasks of their runs to proTES can copy
  tags of a run onto its tasks, for example the `forward_run_tags` setting
  of the [elixir-cloud-aai fork of
  Conquest](https://github.com/elixir-cloud-aai/conquest#readme), so that
  users choose the preset when they start a run.

### Pinning tasks to a TES instance

Some tasks must run at one TES instance and nowhere else, e.g., the tasks
of a federated job, one per site, whose data never leaves its site. Clients
pin such a task with `gateway.backends` of type `allow` and one TES
instance. Give the TES instances identifiers (`id`) in
`custom.tes.backends`, so that clients can name them instead of knowing
their URLs (see [TES instances](configuration.md#tes-instances)):

```yaml
custom:
  tes:
    backends:
      - type: ga4gh-tes
        id: site-1
        url: https://tes.site-1.example.org
      - type: ga4gh-tes
        id: site-2
        url: https://tes.site-2.example.org
    client_credentials:
      issuer: https://login.example.org/oidc/
```

A client then pins a task to the second one with
`{"type": "allow", "backends": ["site-2"]}` (or its URL), e.g., with `curl`
and an access token in `TOKEN` (in Bash; the header comes from a file
descriptor, so that the token isn't among the arguments of `curl`, which
other users of the host may see):

```bash
curl -H @<(printf 'Authorization: Bearer %s\n' "$TOKEN") -H "Content-Type: application/json" \
  -d '{"executors": [{"image": "alpine", "command": ["echo", "hello"]}],
       "tags": {"gateway.backends": "{\"type\": \"allow\", \"backends\": [\"site-2\"]}"}}' \
  https://protes.example.org/ga4gh/tes/v1/tasks
```

With py-tes, as in the example above, with
`json.dumps({"type": "allow", "backends": ["site-2"]})` as the value of the
tag. What clients can rely on:

- Items with `://` are URLs, compared normalized (e.g., case of the host,
  trailing slash), and match the URLs of TES instances only; other items
  match their identifiers only. TES instances discovered in a registry have
  their URL as identifier, so clients can pin them by URL only.
- A pinned task never goes to another TES instance. If the pinned one is
  unknown, or certainly didn't accept the task (e.g., it refused the
  connection, or answered with a `4xx` status or `503`, cf.
  `refusal_statuses` in [TES instances](configuration.md#tes-instances)),
  `POST /tasks` fails with
  `503 Service Unavailable`, and no task is kept, so clients can submit it
  again. If it may have accepted the task without confirming it (e.g., the
  response timed out, or another `5xx` status), the request fails with
  `502 Bad Gateway` and the task is kept as `SYSTEM_ERROR`, as for any task
  (see [Tasks](api.md#tasks)): don't submit it again blindly. If the pinned
  TES instance can't run the task unchanged (e.g., a TES 1.0 instance and a
  task with TES 1.1 fields), the answer is `400 Bad Request`.
- The pin applies after the routing plugins, so it works with any of them.
  A routing plugin that drops TES instances can make a pin fail; the ones
  in the image (`generic.routing.random`, `tes.routing.distance`) drop none.
- The stored task records the TES instance it went to (tag
  `gateway.backend`, see [Gateway tags](api.md#gateway-tags)).

Pinning only narrows the TES instances that proTES uses anyway; whether a
TES instance runs a task is still up to the TES instance (e.g., which
clients' tokens it accepts, see [Access control](access-control.md)).
The client tags are experimental in FOCA: their shape may change with
FOCA's design of federated backend selection
([foca#528](https://github.com/elixir-cloud-aai/foca/issues/528)).

All settings of the section `plugins` (e.g., `defaults`, `presets`,
`client_pipelines`, `client_backends`, `tags` and `gateway_id`) are
described in FOCA's documentation.

## Helm chart and Docker Compose

The Helm chart sets the plugins with the values `plugins.available`,
`plugins.pipeline`, `plugins.presets`, `plugins.clientPipelines`,
`plugins.clientBackends`, `plugins.tags` and `plugins.provenance`, with the
keys of the config in camelCase (e.g., `onFailure` for `on_failure`,
`maxTtl` for `max_ttl` in `plugins.available.<id>.store`), and other
settings in `config.plugins` (e.g., `defaults.store`; see the chart's
README, Configuration),
and the image with the plugins in `protes.image` (see [Plugin
images](plugin-images.md#deploying)).
The config overlays of Docker Compose (`config.dev.yaml`) and of its smoke
test (`tests/smoke/config.yaml`) set the pipeline explicitly, to FOCA's
ordered failover, so that local setups need no network access and send
nothing to third parties.
