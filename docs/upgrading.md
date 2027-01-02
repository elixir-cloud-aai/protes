# Upgrading

The [release notes](changelog.md) list the breaking changes of each release.
This page describes how existing setups and data are affected, and what to
change: first for upgrades from 0.12.0 ([To the next
version](#to-the-next-version)), then from 0.11.0 ([To version
0.12.0](#to-version-0120)), then from 0.10.0 ([To version
0.11.0](#to-version-0110)), then from 0.9.0 ([To version
0.10.0](#to-version-0100)), then from 0.8.0 ([To version
0.9.0](#to-version-090)), then from 0.7.0 ([To version
0.8.0](#to-version-080)), then from 0.6.0 ([To version
0.7.0](#to-version-070)), then from 0.5.0 ([To version
0.6.0](#to-version-060)), then from 0.4.0 ([To version
0.5.0](#to-version-050)), then for upgrades from 0.3.0 ([To version
0.4.0](#to-version-040)), then for deployments from before 0.3.0, i.e.,
images tagged by date, on FOCA 0.12 ([From versions before
0.3.0](#from-versions-before-030)), which apply the steps of both parts.

## To the next version

**No totals over all tasks in the API (breaking change):** `GET /usage` no
longer gives admins the anonymous totals over all tasks (`aggregate`). The
totals of two time ranges, or of the same range at two times, could differ by
a single task, and so tell what it used. Everyone, admins included, still gets
the totals of their own tasks (`users`), and execution reports (`GET
/usage/reports`) are unchanged. What to do:

- **Config:** remove `custom.accounting.min_aggregate_tasks` if your config
  has it, as full copies of the `config.yaml` of 0.12.0 or before do. The app
  and the Celery worker don't start with it, and the Helm chart doesn't render
  (`config.custom.accounting.min_aggregate_tasks`). Without it, instances of
  0.12.0 use their default of 5.
- **Clients** that read `aggregate`: operators with access to the database get
  the main totals, for any period, with a command (see [Totals over all
  tasks](operations.md#totals-over-all-tasks)): tasks, run time, core and
  memory hours (`aggregate` had seconds), energy and CO2e. The other sums
  (disk, moved input data, live grid values, measured use) aren't in it. There
  is no replacement for admins without access to the database.
- **Rolling upgrades:** instances of 0.12.0 give admins these totals until
  they are stopped.

**Plugins get measured usage:** the event of the hook `on_task_finished` has a
new field `measured`, with [measured
usage](configuration.md#measured-usage) that proTES kept in the task's usage
record (see [Finished tasks](plugins.md#finished-tasks)). Plugins that don't
use it work as before. All plugins with this hook get the values, so check what
your own plugins do with the event (for example, whether they store or log all
of it). Tests that create `pro_tes.events.TaskFinished` need no change.

**Plugins may annotate data about the owner:** the rule for plugins that they
must not annotate personal data has an exception for data derived only from
earlier tasks of the same owner (see [Personal data in
annotations](operations.md#personal-data-in-annotations)). Check its limits
when you review plugins. Such data is kept as long as the task; the commands
that erase a user named by service clients now remove annotations too.

**Checks of pipelines with `tes.metrics.usage` and `tes.cache.tasks` (breaking
change):** the app now checks rules for these plugins that the docs of 0.12.0
only describe. Setups that don't list them in `plugins.available`, or that offer
them as the docs show, need no change. The app **refuses to start** if:

- the default pipeline or a preset that clients can choose has both plugins,
  also with the steps of `client_pipelines.prepend` and `append`, or these steps
  alone have both and clients may write pipelines: offer each in a preset of its
  own;
- `max_task_bytes` of `tes.cache.tasks` is above
  `custom.controllers.post_task.max_inline_content` (both 131072 by default) for
  a TES instance in the plugin's `backends`: lower the former, or raise the
  latter.

It **logs a warning** if the default pipeline has `tes.data.placement`, but
clients can choose a preset (or write a pipeline) that doesn't always run it, as
they can then reach the files of others: add the step to
`client_pipelines.prepend` too. It also warns if the step in the default
pipeline has alternatives of the phase `forward` or `on_failure: skip`. The
Celery worker checks none of this. Forks of the plugins are checked if they keep
the plugins' names (see [Plugins that add
executors](plugins.md#plugins-that-add-executors)).

## To version 0.12.0

**In this order** (the details are in the paragraphs below):

1. **Before the upgrade, while 0.11.0 runs:**
    - **Let tasks with stages finish**, if your image has a plugin that starts
      [further stages](plugins.md#finished-stages) (no plugin in the image of
      0.11.0 does): pause the clients that send tasks, and wait until this
      finds none, twice, a minute apart (a stage that has just ended may still
      start the next one). Tasks that still run get no further stage after the
      upgrade, so their results may be incomplete.

        ```javascript
        db.tasks.find(
          {
            stages: { $exists: true },
            "task.state": {
              $nin: [
                "COMPLETE",
                "EXECUTOR_ERROR",
                "SYSTEM_ERROR",
                "CANCELED",
                "PREEMPTED",
              ],
            },
          },
          { "task.id": 1, "task.state": 1, "stages.name": 1 },
        )
        ```

    - **Derived images:** resolve their plugins again, and rebuild them on the
      image of 0.12.0.
    - **Config overlays that replace the indexes** of the collection `tasks`:
      add the two new ones (`stages.usage.full` and `tracking.missing`, both
      sparse).
2. **Stop all workers of 0.11.0, then its API instances.** A rolling upgrade is
   possible without a plugin that starts stages, but keep it short.
3. **Start 0.12.0 with your config of 0.11.0.** It needs no other changes, except
   for overlays that replace the indexes of `tasks` (see step 1): all new
   plugins are off.
4. **Once no instance of 0.11.0 runs anymore, add the new settings and plugins**
   that you need; 0.11.0 doesn't start with them. Before you enable energy
   labels or the count of repeated tasks, **set the key secret of the plugin
   store** (see [below](#key-secret-of-the-plugin-store)). Restart the app and
   the worker together.

**FOCA 0.25 (all deployments):** proTES now requires FOCA 0.25, with the
release train `foca-plugins`
[0.8.0](https://github.com/elixir-cloud-aai/foca-plugins/releases/tag/foca-plugins-v0.8.0)
(was 0.6.0). Resolving plugins that cap `foca<0.25` against the new image
fails: rebuild derived images and resolve `plugins.in` again (see [Plugin
images](plugin-images.md)). The routing plugins work as before.

**Retries of refused tasks (new setting):** a plugin can now ask that a task
that a TES instance refuses is sent to it once more, without the plugin's
changes (`ctx.retry_on_refusal()`); of the image's plugins, only the new
`tes.cache.tasks` does, which is not enabled. The new
setting `plugins.defaults.refusal_retry_reasons` names the refusals (by
default `http_400`, `http_413` and `http_422`; `[]` for none, see
[Plugins](configuration.md#plugins)). For clients, the tag `gateway.attempts`
now counts attempts, not TES instances, and attempts in
[provenance](api.md#provenance) have the new field `retry_of` (`null` unless
the attempt repeats a refused one). Instances of 0.11.0 refuse this setting:
add it to a config that they share only once none of them runs anymore.

**Data placement plugin 0.3.1 (was 0.2.0, opt-in):** outputs at a Node's
bare prefix (for example `s3://node-a-work/`) are now recorded as
directories, so that inputs below them are found. With the new setting
`owner_qualified_urls` (off by default), URLs may name the caller's own
directory (see [Data placement](plugins.md#data-placement-opt-in)).
Instances of 0.11.0 refuse this setting: add it only once none of them runs
anymore. Later stages of a task no longer count against the write budget of its
owner, and read an input that the task's own output replaces from where the
first stage read it.

**Energy labels (new, opt-in):** the image now contains the plugin
`tes.metrics.energy-label` 0.1.0, which grades the requested energy and the
emissions of finished tasks for their owners (see [Energy
labels](plugins.md#energy-labels-opt-in)). Nothing changes unless you enable
it. If you do:

- Set the [key secret of the plugin store](#key-secret-of-the-plugin-store)
  first: the app and the worker don't start without it.
- The Celery worker then loads all plugins of `plugins.available` and needs
  their files, for example the GeoIP database of routing by distance. Carbon
  routing with `live` then also sends its requests to Wattnet from each worker
  process (see "Rate limits" in [Live carbon
  intensity](configuration.md#live-carbon-intensity)).
- The image of 0.11.0 doesn't contain the plugin, and its instances don't
  start with it in the config: add it only once none of them runs anymore.
- Derived images that installed the plugin themselves: remove it from
  `plugins.in`.

**Measured usage and the count of repeated tasks (new, opt-in):** the image now
contains the plugins `tes.metrics.usage` 0.1.0 and `tes.cache.tasks` 0.1.0 (see
[Measured usage](plugins.md#measured-usage-opt-in) and [Counting repeated
tasks](plugins.md#counting-repeated-tasks-opt-in)). Nothing changes unless you
enable them. If you do, in this order:

1. Upgrade all instances: those of 0.11.0 don't start with the plugins in
   the config, as their image doesn't contain them. Derived images that
   installed one of them: remove it from `plugins.in`.
2. For `tes.cache.tasks`, set the key secret of the plugin store for the app and
   the worker, as for energy labels above. `tes.metrics.usage` needs none, but
   accounting turned on.
3. Check that the worker has the files of all plugins in `plugins.available`, as
   for energy labels above.
4. If your default pipeline has steps that must run for every task, above all
   `tes.data.placement`, put them into `client_pipelines.prepend`: a preset
   replaces the default pipeline, and without that step, users can reach the
   objects of others (see "Security requirement" in [Data
   placement](plugins.md#data-placement-opt-in)).
5. List the plugins in `plugins.available` and offer each in a preset of its own,
   never both in one pipeline. Restart the app and the worker together.

### Key secret of the plugin store

Energy labels and the count of repeated tasks keep data of several users, so
the app and the worker don't start with them unless the plugin store has a key
secret (see [Data of several users](plugins.md#data-of-several-users)). Set
`FOCA_PLUGINS_STORE_KEY_SECRET` to the same long random value for both; with
the Helm chart, create a Secret with the key `store-key-secret` and name it in
`pluginStore.existingSecret`.

**Setting it for the first time, or changing it, loses what plugins stored
before** under hashed keys. They no longer find it, and it expires:

- **Location index of the data placement plugin:** tasks that read outputs of
  earlier tasks by their logical URLs are sent to the default Node, or rejected.
  The objects themselves and the directories of their owners don't change. So
  set the secret when no workflow is running that uses the work dir.
- **Caches and counters,** for example locations of TES instances and write
  budgets: they start anew.

Nothing is lost if no plugin has stored anything yet, as with the default
pipeline.

### Other changes

**Helm chart on foca-common 0.8.0 (no action needed):** nothing changes in
the rendered resources.

**Further stages run the `forward` phase (behaviour change):** if a plugin
starts [further stages](plugins.md#finished-stages) of tasks, proTES now
runs the `forward` phase of the task's pipeline for each of them (see
[Forward phase of later
stages](plugins.md#forward-phase-of-later-stages)). Nothing changes without
such a plugin. With one:

- `on_forward` of your plugins is called for later stages, too, with
  `ctx.stage` set and without a token in `ctx.principal`. Check that your
  plugins can handle that. If a plugin rejects or fails a stage, the task
  finishes as its last stage did, with a system log that says so.
- The data placement plugin now combines with stages: it maps the URLs of
  later stages, which 0.11.0 refused with `SYSTEM_ERROR`. A stage that the
  plugin rejects no longer gives `SYSTEM_ERROR` either.
- proTES stores a snapshot with each new task until it ends
  (`stages.forward`, see [Task stages](operations.md#task-stages)): the
  pipeline, the caller with groups but without token, and the states of the
  plugins (`ctx.state`). Plugins must keep no secrets in their state.
- Tasks created by 0.11.0 have no snapshot: they get no further stage after
  the upgrade, and finish as their current stage does. The same holds for
  tasks that instances of 0.11.0 accept during a rolling update. If that
  matters, stop accepting tasks and let the running ones end before you
  upgrade.
- Workers of 0.11.0 ignore the snapshot and send later stages without the
  `forward` phase: stop all of them before you start instances of 0.12.0.

**Executor logs that no plugin could judge (behaviour change):** if a plugin
with the hook `on_stage_finished` fails, times out or isn't loaded, or answers
`None` for a task without the view `FULL`, the owner now sees no executor logs
of the task; 0.11.0 showed all, also those that the plugin hides otherwise (see
[Executor logs that no plugin could
judge](plugins.md#executor-logs-that-no-plugin-could-judge)). If you use such a
plugin with `post_task.max_log_size: 0`, owners see no executor logs unless
the plugin names them. For tasks created by 0.11.0, any plugin that ran and
isn't loaded anymore counts as such a plugin.

**Usage records of tasks with stages:** they are now stored with the finished
task first, and moved to the collection `usage` right after (see `usage` in
[Task stages](operations.md#task-stages)). proTES creates a new sparse index of
the collection `tasks` (`stages.usage.full`) on startup; config overlays that
replace the indexes of the collection add it there too.

**Logs, outputs and events after a database failure (no action needed):** if
MongoDB fails while a worker stores a finished task, later polls now store its
logs and outputs, and tell the plugins with the hook `on_task_finished`; before,
these could be lost (see [Unfinished ends of
tasks](operations.md#unfinished-ends-of-tasks)). A poll that is run again no
longer repeats an event once the task is marked as told; plugins must still be
idempotent. A task that finishes while it is being created stays `UNKNOWN` until
its first poll, right after, which stores its final state with its logs; 0.11.0
stored the state at once. proTES creates a new
sparse index of the collection `tasks` (`tracking.missing`) on startup; config
overlays that replace the indexes of the collection add it there too. Tasks
that 0.11.0 finished are not polled again, also if their logs are missing.
During a rolling update, replace all instances soon: workers of 0.11.0 don't
know the new fields. If they get a poll of a task with an unfinished end, they
finish it, but leave `tracking.missing`, so plugins may get its event again, and
a worker of the new version may log that its logs and outputs are not stored
although they are. Tasks that finish while an instance of 0.11.0 creates them
aren't covered either.

**Rolling back to 0.11.0:** instances of 0.11.0 ignore the stored snapshots
and handle tasks with them as their own: later stages are sent without the
`forward` phase, and next stages with URLs that the data placement plugin
would map are refused (`SYSTEM_ERROR`). Remove
`plugins.defaults.refusal_retry_reasons` and the data placement plugin's
`owner_qualified_urls` from the config if you set them, and the plugin
`tes.metrics.energy-label` from `plugins.available`. Remove the presets with
`tes.metrics.usage` and `tes.cache.tasks`, let their tasks end, and then remove
the two plugins. Rebuild derived images against the image of 0.11.0. Snapshots of tasks that
end on 0.11.0 stay in the database, not served by the API. Usage records that
the workers haven't moved yet (`stages.usage`) wait in their tasks until a worker
of the new version runs again, unless the retention deletes the tasks first, and
so do finished tasks with `tracking.missing`. To remove the snapshots:

```javascript
db.tasks.updateMany(
  { "stages.forward": { $exists: true } },
  { $unset: { "stages.forward": "" } },
)
```

**Tested TES implementations:** CI tested this release against Funnel
0.12.3 (TES 1.1, by the label `tes.version` and from its service info; also
with `tes.metrics.usage` and `tes.cache.tasks`), TESP-API 0.2.0 with Pulsar
0.14.16 (TES 1.0) and tesk-api 1.1.0 with the taskmaster and filer v0.10.6
(TES 1.0), as in [Notes on TES
implementations](configuration.md#notes-on-tes-implementations). Not tested
in CI: tesk-api 2.x (TES 1.1) and Poiesis, and the two plugins on TES
instances other than Funnel.

## To version 0.11.0

**In this order** (the details are in the paragraphs below):

1. **Before the upgrade, while 0.10.0 runs, prepare:**
    - **The key secret of the plugin store**, if you will enable a plugin
      that has the hook `on_task_finished` or `on_stage_finished` and
      declares stored data (`data_stored`), with its store on: **the app and
      the worker don't start without it.** No plugin in the image has these
      hooks. With the Helm chart, create a Secret with the key
      `store-key-secret`. Don't set it yet: with it, plugins no longer find
      the entries that they stored under keys derived from users without it
      (for example, the location index of the data placement plugin).
    - **Clients of `GET /usage`:** in the totals of admins (`aggregate`),
      `wall_seconds`, `cpu_core_seconds`, `ram_gb_seconds` and
      `disk_gb_seconds` can be `null` now. Clients that refuse unknown fields
      need an update, too.
    - **Clients that read output URLs from task logs**, alerts that match log
      messages, and admin scripts that name users without the namespace of
      their issuer.
    - **Service clients that choose pipelines for users:** check that global
      role rules grant the needed roles to these users.
    - **Derived images:** resolve their plugins again, and rebuild them on the
      image of 0.11.0.
    - **Values of the Helm chart:** render the new chart with them (`helm
      template`), as it refuses some values that the chart of 0.10.0
      accepted.
2. **Stop all workers of 0.10.0, then its API instances** (for example, scale
   both to zero). The polls of running tasks wait in the queue. A rolling
   upgrade is possible, except if you ran the data placement plugin's 0.1.0,
   or can't remove `policies_revision: 2` (see step 3). But instances of
   0.10.0 that still run give no events and no stages, give admins sums that
   0.11.0 withholds, check pipelines that service clients choose for users
   against the client's roles only, and keep signed URLs in the logs of tasks
   that they finish.
3. **Start 0.11.0 with your config of 0.10.0**, with these changes only:
    - without `security.access_control.policies_revision: 2`, if you set it;
    - with `shared_work_dir: true` for the data placement plugin, if you ran
      its 0.1.0 and want to keep the shared layout.
4. **Once no instance of 0.10.0 runs anymore, add the new settings** that you
   need (0.10.0 refuses to start with them; they are listed under "Rolling
   back to 0.10.0" below), the key secret (`FOCA_PLUGINS_STORE_KEY_SECRET`
   for the app and the worker; with the Helm chart,
   `pluginStore.existingSecret`), and the plugins that need them. Restart the
   app and the worker together.

**FOCA 0.24 (all deployments):** proTES now requires FOCA 0.24.0, on the
FOCA 0.24.0 image, with the release train `foca-plugins` 0.6.0 (was 0.4.0;
its plugins `foca-plugin-generic-routing-random` and
`foca-plugin-tes-routing-distance` 0.3.0 allow FOCA 0.24 only; see FOCA's
[release notes of 0.24.0](https://github.com/elixir-cloud-aai/foca/releases/tag/v0.24.0),
its [migration guide to 0.24](https://foca.readthedocs.io/en/v0.24.0/migration-0.24/)
and the release notes of foca-plugins
[0.5.0](https://github.com/elixir-cloud-aai/foca-plugins/releases/tag/foca-plugins-v0.5.0)
and [0.6.0](https://github.com/elixir-cloud-aai/foca-plugins/releases/tag/foca-plugins-v0.6.0)).
What this changes:

- **Admin scripts (permissions API):** users without the namespace of a
  trusted issuer (for example, `user:<sub>` while the issuer namespaces its
  subjects) are refused where they would get rules or roles, with `400`
  and the code `unknown-user`. Such rules have applied to nobody since
  0.7.0 (FOCA 0.23), but were still stored; name users as
  `<namespace>|<subject>` (see [Admin
  scripts](#to-version-070)). Stored rules of such users can still be
  deleted.
- **Host name lookups:** lookups of FOCA's guarded HTTP client (requests of
  plugins, reads of registries and requests to discovered TES instances)
  share a limit of 64 at the same time per process; a request that needs
  another one while DNS is slow fails at once instead of waiting (see
  `resolve_threads` in [Plugins](configuration.md#plugins); instances of
  0.10.0 refuse this setting and `resolve_failure_ttl`).
- **Plugins:** routing works as before by default (distance routing can
  now record the input bytes of tasks per location, off by default). The
  image also contains the carbon-aware routing plugins of the train,
  `generic.routing.carbon` and `tes.routing.carbon`, which are not
  enabled. Resolving plugins that cap `foca<0.24` against this image
  fails: rebuild derived images and resolve `plugins.in` again (see
  [Plugin images](plugin-images.md)).
- **Data placement (opt-in):** the image also contains the data placement
  plugin of the train, `tes.data.placement`
  (`foca-plugin-tes-data-placement` 0.2.0, pinned directly; not the
  train's Crypt4GH plugin), which isn't enabled: without configuration,
  proTES behaves as before. To enable it, make it available and add a
  step to the pipeline (see [Data
  placement](plugins.md#data-placement-opt-in)); keep its `budget_window`
  at most the plugin store's `max_ttl` for it, else every task fails with
  `503`. It keeps each user's objects in a directory of their own below
  each Node's prefix: tools that read or write a Node's storage outside
  proTES (for example staged inputs) use `<Node prefix><owner>/...`.
  Derived images that install the plugin themselves: drop it from
  `plugins.in` (the image has it, and another version fails to resolve
  against the image).
- **Image:** FOCA's image has the fixes of OpenSSL, glibc and shadow that
  the image of proTES upgraded on top of FOCA 0.23.0's image, so it no
  longer upgrades system packages itself.

**Celery 5.7 (no action needed for most setups):** the image has Celery
5.7.0 with Kombu 5.7.0 (was 5.6.3 with 5.6.2). The task queues of proTES
and their settings stay as they are. Celery 5.7 requires exactly
`python-dateutil` 2.9.0.post0 (the image of 0.10.0 had 4.0.0): derived
images whose plugins need a later version fail to resolve (see [Plugin
images](plugin-images.md)).

**Recipe for plugin images with uv 0.14:** `examples/plugin-image/` uses uv
0.14.0 (was 0.13), which refuses wheels with several entries for the same
path, and downloads that are larger than the size that the package index
names. If a plugin is affected, rebuild its wheel, or correct the sizes
that your index names.

**Plugins learn when tasks finish (new hook and setting):** the Celery
worker calls the optional hook `on_task_finished(event, store)` of loaded
plugins once it stored the final state of a task that finished at its TES
instance (see [Finished tasks](plugins.md#finished-tasks)), each call for
at most `custom.task_events.timeout` seconds (5 by default). Nothing
changes for plugins without the hook. Stored tasks get the fields
`tracking.finished_attempts` before and `tracking.finished_notified` after
plugins were told. Workers of 0.10.0 don't call the hook, so tasks that
they finish during a rolling upgrade give no event: if a plugin must not
miss any, stop all workers of 0.10.0 before starting those of 0.11.0 (the
polls wait in the queue meanwhile). With a plugin that defines the hook, the worker loads
all plugins of `plugins.available`, so it needs their files too (for
example, a GeoIP database that only the app mounted so far). Instances of
0.10.0 refuse the new setting: add `custom.task_events` to a config that
they share only once no instance of 0.10.0 runs anymore.

**Notes of plugins in usage records (new field and setting):** the event
of a finished task has the task's tool (`tool`), and a hook may answer
with a note for the task's owner, a JSON object of at most
`custom.task_events.max_note_size` bytes (2048 by default). With
accounting on, proTES keeps it in the task's usage record (`plugin_notes`)
and serves it in `GET /tasks/{id}/usage` to the owner only (see [Notes for
the owner](plugins.md#notes-for-the-owner)); clients that check the fields
of the record strictly get the new field `plugin_notes` (empty for
earlier records). A plugin with the hook, or with `on_stage_finished`
(below), that declares stored data (`data_stored`) now needs the key secret
of the plugin store: the app and the worker refuse to start without it (see
[Data of several users](plugins.md#data-of-several-users)); set
`FOCA_PLUGINS_STORE_KEY_SECRET` (with the Helm chart,
`pluginStore.existingSecret`) before enabling such a plugin. Instances of
0.10.0 ignore the notes in records, and serve records without them; a
worker of 0.10.0 that records a finished task again (for example, a retried
poll) replaces its record without the notes, so stop all workers of 0.10.0
before plugins leave notes that owners must not miss.

**Energy labels aren't in the image:** 0.11.0 has what a plugin needs to
leave an energy label in the usage record of a task (see [Notes for the
owner](plugins.md#notes-for-the-owner)), but no plugin that makes one. The
plugins for that come with foca-plugins 0.7.0 (see
[foca-plugins#189](https://github.com/elixir-cloud-aai/foca-plugins/issues/189)),
for a derived image (see [Plugin images](plugin-images.md)).

**Estimates of energy and emissions (new settings, opt-in):** with
`custom.accounting.footprint.enabled`, usage records of finishing tasks
hold an allocation-based estimate of their energy and emissions, from the
labels `carbon.zone`, `carbon.intensity`, `energy.pue`,
`energy.power_per_core` and `energy.power_per_gb` of their TES instances
(see [Energy and emissions](configuration.md#energy-and-emissions)). It is
off by default; earlier records get no estimate. The carbon intensity of
an estimate comes from a recent live value of the TES instance's grid
zone, if `custom.accounting.footprint.live` is set (Wattnet, with the
settings of the carbon routing plugins' `live`; off by default);
otherwise from the label `carbon.intensity`, then from `intensities`.
Each estimate records the value with its source and time
(`carbon_intensity_source`, `carbon_intensity_time`; see [Live carbon
intensity](configuration.md#live-carbon-intensity)). To use live values:

1. Create a Wattnet API credential (OAuth 2.0 client credentials).
2. Store it in a Secret and pass its keys as `WATTNET_CLIENT_ID` and
   `WATTNET_CLIENT_SECRET` to the app and the worker (with the Helm
   chart, `protes.extraEnv` with `valueFrom.secretKeyRef`).
3. Set `live.zones` to Wattnet's codes of the zones of the TES instances'
   `carbon.zone` labels, and keep `intensities` as the fallback.

Each worker process sends one request per zone and refresh, on the same
rate limit of the account (60 per minute) as the routing plugins: raise
`live.request_interval` with many worker processes. With estimates on,
proTES refuses to start if a configured entry of `custom.tes.backends`
has one of the numeric labels with an invalid value (for example,
`energy.pue: "0.9"`). Instances of 0.10.0 refuse the new settings
(`custom.accounting.footprint`, with `live` and `intensities_time`): add
them to a config that they share only once no instance of 0.10.0 runs
anymore.

**New fields of `GET /usage`:** every total also holds `energy_kwh`,
`g_co2e`, `energy_tasks`, `g_co2e_tasks` and `g_co2e_live_tasks` (the
tasks of `g_co2e_tasks` whose estimate used a live carbon intensity; 0
without estimates; in the
anonymous totals of admins, the sums are `null` over fewer estimated tasks
than `min_aggregate_tasks`, and so is `g_co2e_live_tasks`, also while live
values are off). Clients that refuse unknown fields need an update.

**Anonymous totals withhold more sums (breaking change):** in the totals
of admins (`aggregate` of `GET /usage`), `wall_seconds`,
`cpu_core_seconds`, `ram_gb_seconds` and `disk_gb_seconds` can now be
`null`, too: if between 1 and `min_aggregate_tasks` minus 1 tasks have a run
time or requested the resource (`wall_seconds` also if so few tasks requested
another number of CPU cores than one). In 0.10.0, such sums told what those few
tasks used. The new sums follow the same rule, also for the differences
between sums (see [Usage](api.md#usage)). Clients that read these totals
must handle `null`; the totals of callers' own tasks don't change.

**Known limit of the totals of admins:** an admin can compare the totals of
two time ranges. If the ranges differ by a few tasks only, the difference
tells what these tasks used, although each total covers enough tasks (see
[Usage](api.md#usage) and
[#659](https://github.com/elixir-cloud-aai/protes/issues/659)).

**New endpoint and rule:** `GET /tasks/{id}/usage` serves the record of a
task to its owner (rule `owners-get-task-usage`). The rules of the base
config have revision 2 (`security.access_control.policies_revision`; 1 in
0.10.0), so instances of 0.10.0 that restart during a rolling update don't
replace the new rules. If your config still sets `policies_revision: 2`
(from the upgrade to 0.9.0), **remove** that setting with this upgrade, in
the same change as the new image: instances of 0.10.0 then run at their
base config's revision 1, lower than that of the stored rules, and keep
them, while 0.11.0 stores its rules at revision 2. Don't raise the setting
to `3` instead: instances of 0.10.0 that restart with that config would
have revision 3 as well, store their rules without
`owners-get-task-usage`, and owners would get `403 Forbidden` for their
records until the next start of 0.11.0 (if you set `3` already and no
instance of 0.10.0 runs anymore, keep it, and drop it with the next
release that raises the base config's revision to 3 or more; if one may
still restart, stop it first). If you can't remove the setting
(for example, it is shared with other changes), upgrade without a rolling
update: stop all instances of 0.10.0 first.

**Plugins see the user that a service client acts for:** when a service
client allowed to act for users names a user (header of
`custom.controllers.post_task.on_behalf_of_header`), plugins now get that
user as `Principal.acting_for` (it was always `None`; see [Acting for
users](access-control.md#acting-for-users)). The client still owns the
task: the user is attributed only, and plugins must not grant access by
it. Plugins that keep state per user and take `acting_for` into account
(for example, the location index of the [data placement
plugin](plugins.md#data-placement-opt-in), or a job cache) now keep it per
user behind such a client: state that they kept under the client alone
before the upgrade isn't found for tasks that name a user (and stays the
client's, for tasks that name none).

**Routing choices forwarded for users need the user's grants (breaking
change):** a service client that names the user it acts for
(`on_behalf_of`) may choose a pipeline (`gateway.pipeline`) only if the
named user may choose it as well, not with the client's roles alone (see
[Choices forwarded for users](plugins.md#choices-forwarded-for-users)).
Refusals are those of direct requests (`400`, problem type
`invalid-pipeline`). The named user's roles are those that global role
rules (`g`) grant to the user; roles from groups need the user's token,
which proTES doesn't get. Nothing changes without `client_pipelines`, for
clients that name no user, and for presets, plugins and
`client_pipelines` without `roles`; a client that forwards choices limited
to roles that its users get from groups is refused from now on, unless
rules grant these roles to the users. Choices of backends
(`gateway.backends`) have no roles and stay as they were.

**Helm chart on foca-common 0.7.0 (was 0.4.0; stricter checks):** the
chart's defaults render as before, except that the app's container gets
the variable `PORT` (`8080`). Values that override the defaults may fail
to render now, each with an error that says what to change, for example:

- `protes.extraEnv` must not set `PORT`, which the chart sets now, and must
  take credentials from Secrets (`valueFrom`): a literal `MONGO_URI` with
  credentials (an `@` in its value) is refused (`MONGO_PASSWORD`,
  `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND` and
  `FOCA_PLUGINS_STORE_KEY_SECRET` were refused before, as the chart sets
  them).
- A probe of the worker (`worker.readinessProbe`, `worker.livenessProbe`)
  must have exactly one handler (as before), and each handler must be a map
  or `null`; `worker.startupProbe` is checked the same way, and values of a
  disabled worker too. Helm merges the values into the default `exec`
  probes, so set `exec: null` next to a handler of another type (e.g.,
  `tcpSocket`), or the probe to `null` for none.
- The Ingress fails to render if `protes.ingress.annotations` sets
  ingress-nginx's `nginx.ingress.kubernetes.io/proxy-body-size` below the
  app's limit (`config.server.max_content_length`, 1 MiB by default) or to
  no size of ingress-nginx: raise the annotation (e.g., `8m` for
  `max_content_length: 8388608`), or set `0` for no limit. Without the
  annotation, nothing is checked.

Other checks that foca-common added since 0.4.0 (e.g., of the values of
the new settings below, or of `ingress.https` annotations naming both
issuer kinds) also fail with an error that names the value to change; see
the library's release notes ([0.5.0](https://github.com/elixir-cloud-aai/foca/blob/chart-v0.7.0/docs/releases/chart/0.5.0.md),
[0.6.0](https://github.com/elixir-cloud-aai/foca/blob/chart-v0.7.0/docs/releases/chart/0.6.0.md),
[0.7.0](https://github.com/elixir-cloud-aai/foca/blob/chart-v0.7.0/docs/releases/chart/0.7.0.md);
0.7.0 changes nothing for proTES, whose chart renders the plugin settings
itself).

New values (see the [chart's README](deployment.md#volumes-of-your-own)):
`protes.extraVolumes` and `protes.extraVolumeMounts` mount volumes of your
own into the app and, unless `worker.extraVolumes` or
`worker.extraVolumeMounts` is set, the worker (e.g., a GeoIP database for
routing by distance, which the worker needs only if a plugin defines
`on_task_finished` or `on_stage_finished`); `protes.extraEnvFrom`,
`protes.rolloutOnSecrets`, `protes.autoscaling`,
`protes.topologySpreadConstraints`, `protes.ingress.https.issuerKind` and
`worker.startupProbe`.

**Plugins see finished stages (new hook and setting):** a plugin that
defines the optional hook `on_stage_finished(event, store)` sees each
finished stage of a task before anything of it is stored, and may hide
executor logs from its owner or have proTES send one more task, a further
stage, to the same TES instance (see [Finished
stages](plugins.md#finished-stages)).
Nothing changes without such a plugin. With one, new tasks get the field
`stages`, and a cancel request is stored as `tracking.cancel_requested`
first (see [Task stages](operations.md#task-stages)); new tasks that
finish at once are `UNKNOWN` until their first poll; tasks created
before get no stages. Workers of 0.10.0 don't know stages: they would
finish such a task with its first stage and never ask the plugins, so stop
all of them before a plugin with the hook is enabled. API instances of
0.10.0 cancel such tasks without storing the request first; proTES then
sends no further stage either, but a stage being sent at that moment may
run on until its cancel, so enable the plugin after the upgrade. Instances
of 0.10.0 refuse the new setting `custom.task_stages`: add it to a config
that they share only once no instance of 0.10.0 runs anymore.

**Estimated input data transfers in usage records (new fields):** usage
records of finishing tasks hold `input_transfer_estimate`, an estimate of
the input data that the task moved between sites, if the distance routing
plugin measured the sizes of its inputs (`measure_input_bytes` of
`tes.routing.distance` 0.3.0, in the image; see
[Estimated input data
transfers](configuration.md#estimated-input-data-transfers)); `null`
otherwise, and absent in earlier records. The owner of a task gets it with
the record of the task (`GET /tasks/{id}/usage`). Every total of
`GET /usage` also holds `transfer_tasks`, `sized_inputs`, `unsized_inputs`,
`input_bytes`, `located_input_bytes`, `transfer_site_tasks`,
`local_input_bytes` and `cross_site_input_bytes` (0 without estimates; in
the anonymous totals of admins, the sums are `null` over fewer tasks than
`min_aggregate_tasks`). Clients that refuse unknown fields need an update.
Instances of 0.10.0 that still run during a rolling update ignore the new
field of records and leave the new fields out of their totals, but refuse
the plugin's new setting `measure_input_bytes`: add it to a config that they
share only once no instance of 0.10.0 runs anymore.

**Data placement and stages don't combine yet:** a plugin that starts
further stages of tasks and the data placement plugin can be enabled
together, but for tasks that the data placement plugin ran for, proTES
refuses a next stage with an input or output URL that the plugin would
rewrite or reject (the task ends as `SYSTEM_ERROR`): in the logical work
dir, at a Node's storage (unless the plugin's `shared_work_dir` is
`true`), other spellings of such URLs, or more URLs than its
`max_task_urls`. The pipeline doesn't run for later stages, so their URLs
would reach the TES instance without being mapped into the owner's
directory (see [Finished stages](plugins.md#finished-stages)).

**Deployments that ran the data placement plugin's 0.1.0** (development
images of 0.11.0, or derived images that installed it): version 0.2.0
keeps each user's objects in a directory of their own below each Node's
prefix (see [Data placement](plugins.md#data-placement-opt-in), "Owner
directories"). Objects written with 0.1.0 aren't moved, and its index
entries now point into the users' directories, where those objects
aren't. Either set `shared_work_dir: true` in the plugin's `config` to
keep the shared layout of 0.1.0 (single-tenant deployments only: any
user's tasks can then read, overwrite or delete the objects of others),
or move each user's objects into their directory at each Node (or let
them expire and run the tasks that wrote them again). Also with 0.2.0:
tasks without an owner that use the work dir or a Node's storage are
rejected (`403`; with 0.1.0 they read from the `default_node`), other
spellings of URLs at the host of a prefix are rejected (`400`, also with
`shared_work_dir: true`), and tasks with more than `max_task_urls` input
and output URLs (by default 1000) too (`422`). Tools and engines that
write or read a Node's storage outside proTES must use
`<Node prefix><owner>/...`, or keep `shared_work_dir: true`. Stop all
instances that run 0.1.0 before those with 0.2.0 start (for example by
scaling the API and the workers to zero first): both map logical paths to
different physical paths and share one index. See the plugin's
[upgrade notes](https://github.com/elixir-cloud-aai/foca-plugins/tree/foca-plugin-tes-data-placement-v0.2.0/plugins/tes/data/placement#from-010).

**Known limits of stages:** a staged task's usage record counts the run
times of all stages at the resources of its first stage; each stage gives
an [execution report](api.md#execution-reports) of its own with the
owner's tool; and a plugin whose call of `on_task_finished` or
`on_stage_finished` timed out and still runs is skipped for both hooks
(see [Finished stages](plugins.md#finished-stages)).

**Usage records after the retention of finished tasks:** once the
[retention](configuration.md#retention-of-finished-tasks) deleted a task,
its owner gets `403 Forbidden` for `GET /tasks/{id}/usage` (the owner's
role on the task is deleted with it); the record is kept and still counts
in the totals.

**Measured usage in usage records (new fields and setting, opt-in):**
usage records of finishing tasks hold `measured`, the usage that the task
reported from inside its containers (marker lines of the gateway plugin
`tes.metrics.usage` of foca-plugins, offered in an opt-in preset) or that
its TES instance measured (keys `usage.v1.*` in task log metadata), next
to the allocation-based estimate, which doesn't change; `null` otherwise,
and absent in earlier records (see [Measured
usage](configuration.md#measured-usage)). The values are reported, not
verified. The owner of a task gets them with the record of the task
(`GET /tasks/{id}/usage`). Every total of `GET /usage` also holds
`measured_tasks`, `measured_cpu_tasks` and `measured_cpu_seconds` (0
without measured tasks; in the anonymous totals of admins, the sum is
`null` over fewer tasks than `min_aggregate_tasks`). Clients that refuse
unknown fields need an update. The new setting
`custom.accounting.measured.marker_plugins` (default `[tes.metrics.usage]`)
names the plugins whose markers are read; nothing changes for deployments
that don't list such a plugin in `plugins.available` (the plugin is not
released and not in the image yet: the setting has no effect until a
derived image installs it). Listing
`tes.metrics.usage` there gives every task stages (it defines the hook
`on_stage_finished`). The execution reports of a task wrapped by a plugin of
`marker_plugins` name the tool of its first wrapped executor, not the
collector. Instances of 0.10.0
that still run during a rolling update ignore the new fields, but refuse the
new setting (`custom.accounting.measured`), also with its default value or
an empty list: add it to a config that they share only once no instance of
0.10.0 runs anymore.

**Output URLs in task logs without queries (behaviour change):** when a
task finishes, proTES now stores the URLs of HTTP(S) outputs in its logs
(`logs[].outputs[].url`) without their query and user info, and replaces
the queries of HTTP(S) URLs in its system logs with `?<redacted>` (and
drops credentials in URLs there), so that signed URLs (for example, presigned upload
URLs) aren't kept (see `post_task.max_log_size` in
[Tasks](configuration.md#tasks)). Clients that read these URLs from
`GET /tasks/{id}` or `GET /tasks` (views `BASIC` and `FULL`; system logs
only in `FULL`) get them without the query;
the task's own `outputs` are unchanged. Tasks that finished before keep
their logs as stored, as do tasks that instances of 0.10.0 finish during a
rolling update: stop them first (no rolling update) if no such logs may be
stored. The `400` responses to tasks that fail validation name the invalid
fields and the types of their errors (for example, `outputs.0.path:
missing`), no longer the messages of the validators. Log messages leave out the URLs of tasks (see
[Logs](operations.md#logs)): the message of a task stored at `DEBUG`
names only the task's identifier, no longer the whole task, and warnings
and errors describe errors differently (for example, `UnmarshalError`
without its message): adapt alerts that match their texts.

**One TES instance per request for listed service clients (new setting
and collection, opt-in):** `custom.controllers.post_task.single_attempt`
lists service clients whose tasks go to the first TES instance of their
route only, answered with `503` if it refuses, and names the tag that
identifies a task across the client's retries, so that retries skip the
TES instances that refused it (see [One TES instance per
request](configuration.md#one-tes-instance-per-request)). Without
clients (the default), nothing changes. proTES now creates the collection
`refused_backends`, with a TTL index, in the database of the tasks, also
when the setting is off; it stays empty then. During a rolling update,
instances of 0.10.0 still fail over for these clients, and those that
restart with the setting refuse it: add it only once no instance of 0.10.0
runs anymore, and check that a task of a listed
client whose first TES instance refuses it comes back with `503`.

**Rolling back to 0.10.0:** stop all instances of 0.11.0 first when tasks
with stages or a plugin with `on_stage_finished` or `on_task_finished` are
in use: workers of 0.10.0 finish a task with its current stage, without
asking the plugins, and call no hook. Before the instances of 0.10.0
start:

- remove the settings that are new in 0.11.0 from the config, also those
  with their default values: 0.10.0 refuses to start with any of them.
  These are `custom.task_events`, `custom.task_stages`,
  `custom.accounting.footprint`, `custom.accounting.measured` and
  `custom.controllers.post_task.single_attempt`, and those of FOCA 0.24,
  `plugins.defaults.http.resolve_threads`,
  `plugins.defaults.http.resolve_failure_ttl` and
  `security.access_control.api_refused_rules`;
- remove plugins that its image doesn't have (`tes.data.placement`,
  `generic.routing.carbon`, `tes.routing.carbon`) from
  `plugins.available` and the pipelines, and the settings that are new in
  `tes.routing.distance` 0.3.0 from its `config` (`local_distance_km`,
  `measure_input_bytes`, `measure_cache_ttl`, `measure_max_inputs`,
  `measure_threads` and `measure_timeout`), which its version in 0.10.0
  refuses;
- with `single_attempt` removed, tasks of the listed clients fail over
  again, so every TES instance that refuses one gets its URLs: pause these
  clients, or limit their route to one TES instance, before rolling back;
- with the Helm chart, roll back to the chart of 0.10.0 as well, and
  remove values that it doesn't know (for example, `protes.extraVolumes`, see
  above).

The stored rules stay at revision 2: instances of 0.10.0 (revision 1)
keep them, and their extra rule `owners-get-task-usage` does nothing
there, so `policies_force` isn't needed.

**What a rollback loses:**

- **Usage records of single tasks:** 0.10.0 has no `GET /tasks/{id}/usage`
  (`404 Not Found`), so owners can't get estimates and notes anymore. Stored
  records keep them, unless a worker of 0.10.0 records the task again (for
  example, after a retried poll): it replaces the record without them, for
  good. Tasks that finish on 0.10.0 never get any.
- **Stages:** tasks end with their current stage. No further stage is sent,
  so the result of such a task may be incomplete, and executor logs that a
  plugin would have hidden become visible to the owner.
- **The data placement plugin, with the separation of its users:** URLs in
  the logical work dir are forwarded as they are, and tasks don't find
  objects in the directories of their owners. URLs at a Node's storage
  aren't mapped into these directories either, so any user can read,
  overwrite or delete the objects of others there, as far as the backends'
  storage credentials allow. Before you roll back, pause the clients that
  use the plugin, or remove these credentials.
- **Checks of what clients choose for users:** pipelines that service
  clients choose for users are checked against the client's roles only.
- **Protection of totals and logs:** admins get sums again that 0.11.0
  withholds, and signed URLs are kept in the logs of tasks and may appear in
  log messages.
- **Security fixes** of the image and its dependencies (listed in the
  [release notes](releases/0.11.0.md#security)).

**Tested TES implementations:** CI tested this release against Funnel
0.12.3 (TES 1.1, by the label `tes.version` and from its service info),
TESP-API 0.2.0 with Pulsar 0.14.16 (TES 1.0) and tesk-api 1.1.0 with the
taskmaster and filer v0.10.6 (TES 1.0), as in [Notes on TES
implementations](configuration.md#notes-on-tes-implementations). Not tested
in CI: tesk-api 2.x (TES 1.1) and Poiesis.

## To version 0.10.0

**`503` from a TES instance sends the task to the next one (behaviour
change, new setting):** a TES instance that answers a request to create a
task with `503 Service Unavailable` now counts as having refused it: the
task goes to the next TES instance in the order, and the attempt is
recorded as not accepted with the reason `http_503`. Before, a `503` left
the outcome unknown: proTES stopped forwarding, stored the task as
`SYSTEM_ERROR` and answered `502 Bad Gateway`, also when other TES
instances were free. `500`, `502`, `504` and other server errors still
stop forwarding by default. The new setting `refusal_statuses` of entries of
`custom.tes.backends` (TES instances, and registries for the TES instances
they list; `refusalStatuses` in the chart's `tes.backends`) lists the
server errors that count as refusals, by default `[503]` (see [TES
instances](configuration.md#tes-instances)). No changes to configs are
needed, unless a TES instance sits behind a gateway that answers `503` also
after it forwarded the request (e.g., Envoy-based proxies such as Istio
and other service meshes, which answer `503` when the TES instance resets
the connection after it got the request): such a task may then run at
that TES instance and at the next one. Set `refusal_statuses: []` for
that entry to keep the earlier behaviour. TES instances may also answer
`503` themselves after they created part of a task: check what a `503`
of each TES instance means, and set `refusal_statuses: []` where it may
mean that the task was created. Clients see the change when
the last TES instance tried answers `503`, e.g., with a single TES
instance, when all of them answer `503`, or for tasks pinned to one
(`gateway.backends`, see [Plugins](plugins.md)): `POST /tasks` now fails with
`503 Service Unavailable` and the task is not kept, so clients may submit
it again; before, it failed with `502 Bad Gateway` and the task was kept
as `SYSTEM_ERROR`. Requests to cancel tasks are unchanged: a `503` leaves
their outcome unknown.

**Tasks stuck in `QUEUED` or `INITIALIZING` fail (behaviour change, new
settings):** tasks that their TES instance reports as `QUEUED` or
`INITIALIZING` for more than
`custom.controllers.post_task.polling.max_queued_time` or
`max_initializing_time` seconds in a row (new, default 3600 each) are now
canceled at their TES instance, set to `SYSTEM_ERROR`, with a system log
saying why, and no longer tracked (see [Task
tracking](operations.md#task-tracking)). If that cancel fails while the
task is still stuck there, or the TES instance accepts it but reports the
task as moved on, the task is `CANCELING` instead: proTES sends the
cancel again at most every `polling.max_wait` seconds, stores the final
state that the TES instance reports, or, after `max_cancel_time`, sets it
to `SYSTEM_ERROR` with a system log (it may still run there). Earlier
versions polled them until their TES instance reported another state,
however long that took. The
time counts from the first poll of the new version that reports the state,
so tasks already waiting when the workers are upgraded get the full limit.
If tasks may wait longer at one of your TES instances, e.g., in the queue of
an HPC cluster, or while TESK downloads large inputs (`INITIALIZING`),
raise the limits, or set them to `0` to keep the earlier behaviour. TESK
reports a task as `QUEUED` again after `RUNNING` while the pod of a later
executor waits for resources, so tasks with several executors can reach
`max_queued_time` between executors and lose the work of earlier ones.
For example:

```yaml
custom:
  controllers:
    post_task:
      polling:
        max_queued_time: 86400
        max_initializing_time: 0
```

**Rolling updates and rollbacks:** a rolling update from 0.9.0 is
possible (from 0.8.0, follow [To version 0.9.0](#to-version-090) first),
but finish it within `max_queued_time` and `max_initializing_time`:
workers of 0.9.0 don't start the time again after failed polls, so a task
whose TES instance was unreachable while they polled it may fail as soon
as a worker of 0.10.0 polls it again. Workers of 0.9.0 ignore the new
limits, end stuck tasks that 0.10.0 set to `CANCELING` at
`max_cancel_time` without the system log, and don't send their cancel
again. Version 0.9.0 refuses the new settings (`refusal_statuses`,
`max_queued_time`, `max_initializing_time`; in the chart,
`refusalStatuses`): don't add them in the same upgrade if pods of 0.9.0
may still restart, and remove them before you roll back to 0.9.0, or its
app and worker don't start (the chart of 0.9.0 refuses `refusalStatuses`).

**Tested TES implementations:** CI tested this release against Funnel
0.12.3 (TES 1.1, by the label `tes.version` and from its service info),
TESP-API 0.2.0 with Pulsar 0.14.16 (TES 1.0) and tesk-api 1.1.0 with the
taskmaster and filer v0.10.6 (TES 1.0), as in [Notes on TES
implementations](configuration.md#notes-on-tes-implementations). Not tested
in CI: tesk-api 2.x (TES 1.1) and Poiesis.

## To version 0.9.0

**Upgrade without a rolling update (required):** don't let instances of
0.8.0 serve while one of 0.9.0 runs. The first instance of 0.9.0 stores its
rules for all instances (collection `policy_rules`), among them
`authenticated-get-usage`, which lets every authenticated caller request
`GET /usage`; 0.9.0 gives each caller only their own totals, but instances
of 0.8.0 enforce the new rule at once and give every authenticated caller,
also one without any role, the totals of all users, and those of anyone
named in `user_id` or `acting_for`, until the last of them stops (also
while an instance of 0.9.0 fails after storing its rules and restarts).
Stop all instances of 0.8.0, the app's and the worker's, before the first
instance of 0.9.0 starts. With the Helm chart (`<app>` as in its README,
Names and labels; the app is down for the time of the upgrade, and the
workers resume tracking the tasks when they start):

1. Stop the app and the worker, and wait until their pods are gone:

    ```bash
    kubectl scale deploy/<app> deploy/<app>-worker -n <namespace> --replicas=0
    kubectl wait pod -n <namespace> --for=delete --timeout=10m \
      -l 'app.kubernetes.io/instance=<release>,app.kubernetes.io/component in (app,worker)'
    kubectl get pods -n <namespace>
    ```

    `kubectl wait` may say `no matching resources found` if the pods are
    gone already. The last command must list no pod of the app or the
    worker (only MongoDB, the broker and Flower, if enabled), also none
    terminating.

2. Upgrade the release with the chart and image of 0.9.0 (see the chart's
   README, Upgrades); Helm sets the numbers of replicas of the values file
   again:

    ```bash
    helm upgrade <release> \
      https://github.com/elixir-cloud-aai/protes/releases/download/v0.9.0/protes-0.9.0.tgz \
      -n <namespace> -f <values file> --wait
    kubectl get deploy/<app> deploy/<app>-worker -n <namespace>
    ```

    Both Deployments must show all their replicas ready (e.g., `1/1`). If
    one shows `0/0`, scale it to its number in the values file
    (`protes.replicas`, `worker.replicas`; e.g., `kubectl scale
    deploy/<app> -n <namespace> --replicas=1`).

Without downtime, upgrade in two steps instead: first to 0.9.0 with the
overlay `authenticated-get-usage: null` in `security.access_control.policies`
(`GET /usage` then gives `403 Forbidden` to everyone, on all instances,
until the second step), and, once no instance of 0.8.0 runs anymore,
without it, but with `security.access_control.policies_revision: 2` in
your config, so that pods of the first step that restart meanwhile don't
store their rules again (equal revisions replace the stored rules); drop
that setting with the next release that raises the base config's
revision. Tools that upgrade deployments automatically with a rolling
update must not apply this upgrade. From this version on, instances of earlier
versions that (re)start during an upgrade no longer replace the stored
rules (see the revision of the rules, below).

**Usage: own totals for everyone, anonymous totals for admins (breaking
change, rule renamed, new setting):** `GET /usage` no longer gives admins
the totals of single users. Every authenticated caller now gets the totals
of their own tasks and of the tasks that service clients ran for them
(`users`); service clients split theirs by named user with
`group_by=acting_for`. Admins get, besides, anonymous totals over all tasks
(`aggregate`), limited only by `since` and `until`, and withheld (`"withheld":
true`) if they cover fewer tasks than the new setting
`custom.accounting.min_aggregate_tasks` (default `5`, see [Accounting of
resource usage](configuration.md#accounting-of-resource-usage)). `user_id`
and `acting_for` may only name the caller: naming anyone else gives `403
Forbidden`, also for admins. Before, only admins could get the usage, of
every user. Scripts that read per-user totals with an admin's token get
only the anonymous totals now; per-user accounting, e.g., for billing,
needs each user's own token. Execution reports (`GET /usage/reports`) are
unchanged.

The rule `admins-get-usage` is renamed to `authenticated-get-usage` (any
authenticated caller; the controller decides what each caller gets). If a
config overlay of yours names `admins-get-usage`, proTES refuses to start:
rename the entry, or drop it (an overlay that removes it, `null`, stops the
start with FOCA's error naming the unknown rule). To keep the usage from
everyone, set `authenticated-get-usage: null`. Custom lists of
`security.access_control.policies` must replace the rule, or callers get
`403`. Instances of 0.8.0 that serve after the first instance of 0.9.0
started give every authenticated caller the totals of all users: upgrade
without a rolling update (see above).

**Provenance for owners only (breaking change, rule removed):** `GET
/tasks/{id}/provenance` is now allowed for the owner of the task only:
admins get `403 Forbidden`, like everyone else who doesn't own the task,
also for unknown tasks (before, admins got the provenance of any task, and
`404 Not Found` for unknown ones). The rule `admins-get-provenance` is
removed from the base config: the provenance tells which plugins and TES
instances processed a task and when, i.e., details of someone else's
task, which admins must not see (see [Task
ownership](access-control.md#task-ownership)). The stored rule is removed
on startup, with the other configured rules. Admins keep usage and usage
reports. Scripts or dashboards that read the provenance with an admin's
token must use the owner's token instead (e.g., a service that created the
tasks on its own client). Overlays that remove the rule
(`admins-get-provenance: null`, as these docs suggested before) stop the
start, with FOCA's error naming the unknown rule: drop that entry. An
overlay that still sets the rule stops the start, too: drop it. Custom
lists of `security.access_control.policies` (which replace the rules of the
base config) must drop it too, or admins keep the access; proTES logs a
warning on startup for every rule, named or in a list, that may give someone
else than `owner` the provenance (see [Roles](access-control.md#roles)).
Instances of 0.8.0 that start after one of 0.9.0 no longer store the rule
again (see the revision of the rules below).

**Revision of the rules (new setting):** the base config sets
`security.access_control.policies_revision: 1`. Instances with an older
revision, or none (all earlier versions), no longer replace the stored
rules when they (re)start, with the warning `Configured policy rules not
replaced`: before, an instance of 0.8.0 that restarted during a rolling
upgrade stored its rules again for all instances (e.g., admins got the
provenance again, and users `403` for `GET /usage`) until an instance of
0.9.0 started again. No changes to configs are needed. To roll back to
0.8.0, stop all instances of 0.9.0 first, and set
`security.access_control.policies_force: true` in the config of 0.8.0;
remove it before you upgrade again (see [Roles](access-control.md#roles)).

**Stale polls fenced (behaviour change, new field):** each run of a poll
claims the tracking of its task with a token of its own, stored in
`tracking.claim`, and only the run that claimed it last stores unfinished
states, ends the tracking and schedules the next poll (an earlier run may
still store the final state with its logs); unfinished states no longer
replace a final state that a poll stored, and no poll is scheduled after one
(see [Task tracking](operations.md#task-tracking)). Before, a poll that
RabbitMQ delivered again while it still ran (after `consumer_timeout`) could
store an unfinished state over the final state that the other run stored,
and reopen a finished task. No changes to configs are needed. Tasks stored
before get the field with their next poll. During a rolling upgrade, workers
of earlier versions don't check the token, so their runs can still write
over the state of upgraded workers, as before: the protection applies once
all workers are upgraded.

**Logs of polls delivered again (behaviour change, new field):** each poll
records that it started, with its attempt (retries count as attempts of
their own), in `tracking.started` of the stored task. A poll
that RabbitMQ delivers again now gets the view `FULL` of a finished task,
and stores its logs, unless it had started before (see [Task
tracking](operations.md#task-tracking)). Before, every poll delivered again
skipped that view, also one that a worker returned unstarted when it shut
down, so tasks that finished meanwhile were stored without the logs of the
view `FULL`. No changes to configs are needed. Polls that workers of
earlier versions started don't record it, so during a rolling upgrade such
a poll, if delivered again, gets the view `FULL` once more.

**Tested TES implementations:** CI tested this release against Funnel
0.12.3 (TES 1.1, by the label `tes.version` and from its service info),
TESP-API 0.2.0 with Pulsar 0.14.16 (TES 1.0) and tesk-api 1.1.0 with the
taskmaster and filer v0.10.6 (TES 1.0), as in [Notes on TES
implementations](configuration.md#notes-on-tes-implementations). Not tested
in CI: tesk-api 2.x (TES 1.1) and Poiesis.

## To version 0.8.0

**Permissions API off (behaviour change, rules removed):** FOCA's
permissions API (`/admin/access-control/permissions`) is now off
(`security.access_control.api_enabled: false`), and the rules
`admins-list-add-permissions` and `admins-manage-permissions` are removed
from the base config: the API accepts any rule, so admins could make
themselves owners of the tasks of others and read and cancel them. Its
paths now get `404 Not Found`. Admins keep usage, usage reports and the
provenance of tasks (see [Permissions
API](access-control.md#permissions-api)). Change rules in the config
instead. Overlays that remove the two rules (`null`) stop the start:
drop those entries; to keep the API, turn it on with the overlay
in [Permissions API](access-control.md#permissions-api) (proTES then warns
on startup). Scripts that used the API to give tasks without owner to users
add the owner roles in the database instead (see
[Operations](operations.md#task-owners)).

Rules added through the API earlier stay in the database (collection
`policy_rules`) and in effect. Check them in the database once no instance
of an earlier version runs anymore (those still serve the API, also during
a rolling upgrade), e.g., with `mongosh` after `use taskStore` (or the
database in `MONGO_DBNAME` if set).

First, owner roles (`g2` rules) whose subject isn't the owner of the task:
`user:` and the `user_id` of its document, or `client:<client ID>` for
[service clients](access-control.md#service-clients). Replace `user:` if
your config sets `security.access_control.subject_prefix`. Owner roles of
deleted tasks are listed, too (see [Operations](operations.md#task-owners)),
and those of users whose bare subject starts with `client:` (stored by
versions before 0.7.0, see [Operations](operations.md#task-owners)): check
the listed rules before deleting them.

```js
db.policy_rules.find({ ptype: "g2", v1: "owner" }).forEach((rule) => {
  const id = rule.v2.replace(/:cancel$/, "").split("/").pop();
  const task = db.tasks.findOne({ "task.id": id }, { user_id: 1 });
  const owner = task?.user_id?.startsWith("client:")
    ? task.user_id
    : `user:${task?.user_id}`;
  if (rule.v0 !== owner) printjson(rule);
});
```

Then, all other rules that don't come from the config, e.g., `p` rules
for task paths (`/ga4gh/tes/v1/tasks/...`), `g` rules that give roles to
users, or `g2` rules with other roles than `owner`:

```js
db.policy_rules.find({
  ptype: { $exists: true },
  configured: { $ne: true },
  $nor: [{ ptype: "g2", v1: "owner" }],
})
```

Delete those you don't want by their `_id` (`db.policy_rules.deleteMany({
_id: { $in: [...] } })`; rules added in the database directly may have no
`id`), then restart all instances of proTES.

**Listing tasks without the role `user` (behaviour change, rules
renamed):** `GET /tasks` is now allowed for every authenticated caller, also
without a role (it shows only the caller's own tasks, so nothing of others
becomes visible). The rule
`users-create-list-tasks` is split into `users-create-tasks` (`POST /tasks`,
role `user`) and `authenticated-list-tasks` (`GET /tasks`, any authenticated
caller), so that owners who lost the role `user` (e.g., whose group
membership was revoked) still list their tasks, as they could already read
and cancel them; the list still shows only the caller's own tasks. If a
config overlay of yours names `users-create-list-tasks`, proTES refuses to
start (before it stores any rule, so running instances keep theirs): a
rule under the old name would be added next to the new ones, not change
them, so the overlay that earlier versions documented to stop task
creation (`users-create-list-tasks` with `(GET)|(HEAD)` only) would let
users create tasks again. An overlay that removes it
(`users-create-list-tasks: null`) stops the start too, with FOCA's error
naming the unknown rule. Rename it; to stop task creation, set
`users-create-tasks: null`. To keep listing for the role `user` only, set
`authenticated-list-tasks: null` and add a rule of your own, e.g.,
`users-list-tasks: [p, user, /ga4gh/tes/v1/tasks, (GET)|(HEAD)]`. Every
token that your identity providers issue for proTES now reaches the task
listing, which costs more than a refusal (see
[Task ownership](access-control.md#task-ownership)): with a broad identity
provider, limit request rates at the ingress, or list for the role `user`
only as above.

**API keys for TES instances (optional):** this release adds API keys for
TES instances (`auth: api_key`), opt-in; apart from the permissions API and
the task listing above, configurations, values and stored data of 0.7.0
work unchanged. To reach a TES instance that accepts API keys but no tokens
of proTES (e.g., Poiesis), see [API keys of TES
instances](access-control.md#api-keys-of-tes-instances), and with the Helm
chart its README (`tes.backends`, Secrets).

**Execution reports without URL queries (no action needed):** [execution
reports](api.md#execution-reports) (`GET /usage/reports`) name TES
instances that are not listed in `custom.accounting.reports.backends` by
their URL as recorded. proTES records URLs normalized by FOCA, without
query, fragment and user info, so reports of 0.7.0 held none either. As a
safeguard for records that hold them anyway (e.g., imported or edited by
hand), reports now leave out query, fragment and user info, and name no
TES instance for malformed URLs and URLs with an `@` after their host (list
such TES instances in `reports.backends` to credit them); recorded URLs
are normalized to find their TES instance in `reports.backends`. This applies
when reports are made, not when tasks are recorded: stored records are not
changed, and need no migration.

**Final states checked against the view `FULL`:** when a TES instance reports
a final state, but another state in the view `FULL` that proTES gets for the
logs (e.g., a TESK that briefly answers `SYSTEM_ERROR` while the Job of a task
is finishing), proTES no longer stores the first state without logs. It
polls the task again, up to 5 times, and stores a final state once both views
agree; after that, the final state of the last poll, without logs, as before
(see [Task tracking](operations.md#task-tracking)). Stored tasks get new
fields, `tracking.disagreements` and `tracking.disagreed_poll`; tasks
finished before stay as they are.

**User identity at TES instances (opt-in):** TES instances can get the
identity of the submitter of each task as tags (`submitter.iss`,
`submitter.sub`, `submitter.sub_source`, `submitter.client_id`), for
accounting and audit: set `identity_tags: true` on their entries of
`custom.tes.backends`, or on a registry for all TES instances it lists
(Helm chart: `identityTags` in `tes.backends`). The subject of a user is
personal data: before switching it on, check that you may disclose it to
those TES instances, and update your privacy notice (see [User identity at
TES instances](access-control.md#user-identity-at-tes-instances)).

**Service clients acting for users (opt-in):** service clients with
`on_behalf_of: true` (in `security.auth.service_clients`, refused at
startup until now) may name the user that a task is for in the header of
`custom.controllers.post_task.on_behalf_of_header`. The user is recorded
with the task (`acting_for`) and passed on as `submitter.sub`; the client
stays the owner (see [Acting for users](access-control.md#acting-for-users)).
proTES refuses to start if a client may act for users without the header,
or the header is set without such a client. FOCA's
`security.auth.on_behalf_of_header` is still refused.

**Behaviour change:** tags of clients under `submitter.` are no longer
relayed to TES instances (they are still stored with the task and served
to its owner), so that nobody can pass another identity off as the one
proTES sends. If your clients use tags with that prefix for something else,
rename them.

**Usage per named user (with accounting):** the usage records of tasks
that a service client ran for a user it named (see [Acting for
users](access-control.md#acting-for-users)) now hold that user
(`acting_for`), which is personal data, as the owner (`user_id`): delete
or clear it on request as described in [Usage
records](operations.md#usage-records). Admins can split the totals of
`GET /usage` by those users (`group_by=acting_for`) or limit them to one
(`acting_for=<sub>`, see [Usage](api.md#usage); no longer since
[0.9.0](#to-version-090)); the default response is unchanged, and
execution reports still hold no personal data. Records written by
earlier versions (also by Celery workers not yet updated during a rolling
update) have no `acting_for` and count as run for no one. To
fill it in from the tasks that still exist (their documents hold
`acting_for`, see above; tasks deleted by the retention can't be filled
in), run this once all workers are updated:

```js
db.tasks.find(
  { acting_for: { $type: "string" }, deleted_at: { $exists: false } },
  { "task.id": 1, acting_for: 1 }
).forEach((t) => db.usage.updateOne(
  { _id: t.task.id, acting_for: { $exists: false } },
  { $set: { acting_for: t.acting_for } }
))
```

proTES creates a new index of the collection `usage` (`acting_for`,
`finished_at`) on startup; config overlays that replace the indexes of the
collection (e.g., for a TTL index, see [Usage
records](operations.md#usage-records)) add it there too.

**Task times of the TES instance:** once proTES has stored the logs of a
finished task, `start_time` and `end_time` of each task log are now those
that the TES instance reports, in UTC, no longer when proTES received and
forwarded the task (see [Tasks](api.md#tasks), also for the exceptions);
`creation_time` still says when proTES received it. Clients that read the
first log's times as proTES's own get the run time of the task instead.
Tasks finished before the upgrade keep proTES's times; the retention of
finished tasks (`custom.retention`) is not affected, as it counts from their
final state at the earliest.

**Tasks that TES instances no longer have (behaviour change):** an
unfinished task that its TES instance keeps answering it no longer has
(`404 Not Found` or `410 Gone`) is now set to `SYSTEM_ERROR` after
`custom.controllers.post_task.polling.max_gone_time` seconds (default 3600),
with a system log, and no longer tracked; before, it was `UNKNOWN` after
`polling.attempts` failed polls and polled every `polling.max_wait` seconds
forever. The time counts from the first such answer after the upgrade, so
tasks that TES instances lost before end `max_gone_time` seconds after the
upgraded workers first poll them; nothing needs to be done for them. During
a rolling upgrade, workers of the earlier version don't reset the time when
the TES instance answers again, so finish the upgrade within
`max_gone_time`. Raise `max_gone_time` if a TES instance
may answer `404` for longer while it still has a task (e.g., during an
outage of its database); see [Task tracking](operations.md#task-tracking).

**Polls delayed in RabbitMQ (broker change):** proTES now sends its polls
to its own queue, `protes`, a quorum queue on the topic exchange `protes`,
and RabbitMQ keeps scheduled polls until they are due (Celery's native
delayed delivery, in the delay queues `celery_delayed_0` to
`celery_delayed_27`), instead of the workers holding them: polls that back
off no longer delay the polls of other tasks (see [Task
tracking](operations.md#task-tracking)). With the bundled RabbitMQ of the
Helm chart or of Docker Compose, nothing needs to change. An external
broker must be RabbitMQ 3.10 or later and give proTES's user the
permissions listed in [Task tracking](operations.md#task-tracking); workers
that can't set up the delay queues don't start. Workers of this version log
a warning when they start (`Exchange celery is a direct exchange ...`),
which is expected (it is about the queue `celery`, see the next
paragraph). The prefetch window (`--prefetch-multiplier`, 32 by default) now
holds polls that are due only, apart from those in the queue `celery`;
values and overlays that set it keep working.

Earlier versions sent polls to Celery's default queue, `celery` (a classic
queue, which can't become a quorum queue). Workers of this version consume
it as well, so that polls that the app and the workers of the earlier
version scheduled there still run, also during a rolling upgrade; they hold
those until they are due, as before. Once no instance of an earlier
version runs anymore, no new polls go to `celery`, and it is empty after at
most `polling.max_wait` seconds (600 by default). A later release will
stop consuming it: after upgrading to that release, delete the queue if it
is empty, e.g., for the bundled RabbitMQ of the Helm chart (release
`protes`, broker `protes-broker`):

```bash
kubectl exec statefulset/protes-broker -n <namespace> -- \
  rabbitmqctl delete_queue --if-empty celery
```

or with Docker Compose: `docker compose exec rabbitmq rabbitmqctl
delete_queue --if-empty celery`. If the command reports messages, polls
are still waiting there: wait `polling.max_wait` seconds and run it again
(polls deleted with the queue are not lost for good: the workers resume the
tracking of their tasks, see [Task tracking](operations.md#task-tracking)).

To downgrade to an earlier version, note that its workers consume neither
`protes` nor the delay queues: the polls that this version scheduled there
are not run, and the workers of the earlier version resume the tracking of
the tasks after three times `polling.max_wait` seconds (30 minutes by
default; see [Task tracking](operations.md#task-tracking)). Delete the queue
`protes` then (`rabbitmqctl delete_queue protes`).

**Worker prefetch (no action needed for most setups):** the Celery worker
now reserves 32 messages per process (`worker_prefetch_multiplier`, was 1),
and the Helm chart's `worker.command` passes `--prefetch-multiplier=32`.
With RabbitMQ 4 (as in the chart and Compose; RabbitMQ 3 was not
affected), the worker's window didn't grow for polls it holds until they
are due, so two tasks whose polls backed off (e.g., while their TES
instance was down) stopped the polls of all other tasks, including new
ones, for up to `polling.max_wait` seconds. As RabbitMQ now delays
scheduled polls (above), the window holds such polls only for the queue
`celery` (see [Task tracking](operations.md#task-tracking), also for the
limits of larger values). Deployments that set their own
`worker.command` (or run the worker with another command) without
`--prefetch-multiplier` get the new default from the worker; those that set
a lower value size it to the number of tasks each worker process tracks at
once, within the limits in [Task tracking](operations.md#task-tracking).

**Tested TES implementations:** CI tested this release against Funnel
0.12.3 (TES 1.1, by the label `tes.version` and from its service info),
TESP-API 0.2.0 with Pulsar 0.14.16 (TES 1.0) and tesk-api 1.1.0 with the
taskmaster and filer v0.10.6 (TES 1.0), as in [Notes on TES
implementations](configuration.md#notes-on-tes-implementations). Not tested:
tesk-api 2.0.0 (TES 1.1) and Poiesis (CI checks API keys against a
stand-in TES instance only).

## To version 0.7.0

**FOCA 0.23 (all deployments):** proTES now requires FOCA 0.23.0, on the FOCA
0.23.0 image, with the release train `foca-plugins` 0.4.0 (was 0.3.0; its
plugins `foca-plugin-generic-routing-random` and
`foca-plugin-tes-routing-distance` 0.2.0 allow FOCA 0.19 to 0.23; see FOCA's
[release notes of 0.23.0](https://github.com/elixir-cloud-aai/foca/releases/tag/v0.23.0)
and its [migration guide to 0.23](https://foca.readthedocs.io/en/v0.23.0/migration-0.23/)).
What this changes:

- **Owners with one trusted issuer (action needed):** users are now
  namespaced by their issuer (`<issuer>|<sub>`) also if only one issuer is
  trusted. Until now, deployments with a single issuer stored bare subjects:
  as owners of tasks (`user_id` and the owner roles), in the counts of
  [task limits](configuration.md#task-limits) and in accounting records. Without
  action, users would no longer see or cancel their earlier tasks, and
  limits and usage would count them as new users. Keep the subjects bare
  with `namespace: ""` for the issuer, a map instead of the URL in
  `security.auth.issuers` (with the Helm chart, in
  `config.security.auth.issuers`):

  ```yaml
  security:
    auth:
      issuers:
        - issuer: https://login.example.org/oidc/
          namespace: ""
  ```

  This release has no tool to rewrite stored subjects: FOCA's `foca
  namespace-subjects` rewrites the owner roles only, not `user_id` of tasks
  and accounting records, so don't run it on proTES' database. Deployments
  with several trusted issuers already namespaced their subjects and are
  not affected. Rules of your overlays that name bare users (`user:<sub>`)
  stop the start unless the issuer keeps them bare. An issuer that is its
  own namespace (no `namespace` set) must not contain `|`, `,` or line
  breaks, nor be longer than 256 characters, or the app doesn't start.
- **Pins to unknown TES instances:** a task whose `gateway.backends` is an
  `allow` of identifiers only, none of which names a TES instance of
  proTES (configured, or discovered and verified), is now rejected with
  `400 Bad Request` (problem type `invalid-backends`) instead of `503
  Service Unavailable` (see [Choices of
  clients](plugins.md#choices-of-clients)). Pins to TES instances that
  can't run the task still get `400` naming its fields.
- **Request bodies:** on endpoints that require a token, the token is
  checked before the body is read, so anonymous requests with bodies larger
  than `server.max_content_length` get `401` instead of `413`.
- **Plugin store:** the entries of each namespace (the plugins of one
  distribution share one) are limited to 16 MiB in all
  (`max_namespace_size` of `plugins.defaults.store` or
  `plugins.available.<id>.store`; with the Helm chart,
  `plugins.available.<id>.store.maxNamespaceSize`; see
  [Plugins](configuration.md#plugins)). Their sizes are kept in the new
  collection `plugin_store_sizes`: a database user whose roles are limited
  to certain collections needs it too.
- **Admin scripts:** users in rules, in the permissions API and in the
  `user_id` filter of usage reports are now namespaced (`<issuer>|<sub>`,
  URL-encoded in queries) unless the issuer keeps them bare; the
  permissions API answers invalid rules, identifiers and pages with
  problems of type `invalid-request` that list the invalid fields
  (`errors`).
- **Patterns:** a `$` at the end of a `pattern` of the API specification (or
  of your patches of it) matches only at the end of the value, so values
  with a trailing newline are rejected with `400`.
- **Plugins:** resolving plugins that cap `foca<0.23` against this image
  fails; ask their authors for a release.
- **Routing by distance (opt-in, with `provider: dbip`):**
  `foca-plugin-tes-routing-distance` 0.2.0 keeps the locations of
  addresses in the plugin store (with a database, in the collection
  `plugin_store`, shared by all replicas, as personal data with hashed
  keys, for up to `cache_ttl` or a day) instead of per process, and limits
  each caller to 100 uncached lookups per day (`dbip_user_daily_lookups`
  in the plugin's `config`; `null` turns the limit off). Before upgrading,
  set the key secret of the plugin store (`plugins.defaults.store.key_secret`;
  with the Helm chart, `pluginStore.existingSecret`) and review `max_ttl`
  (see [Plugins](configuration.md#plugins)). Deployments without the
  opt-in are not affected.

**Tokens per TES instance (optional):** proTES can request an access token
of its own for each TES instance, so that TES instances (also those
discovered in service registries) can't use their tokens at each other.
Nothing changes unless you set it: by default, all TES instances with `auth:
client_credentials` still get the same token. To use it, your identity
provider must issue tokens for a requested audience, and your TES instances
must check it; then set `custom.tes.client_credentials.audience_parameter`
to the parameter that your identity provider reads (`resource`, RFC 8707,
or `audience`), and, for TES instances that expect another audience than
their URL, `audience` in their entries (`tes.backends[].audience` with the
Helm chart):

```yaml
custom:
  tes:
    backends:
      - type: ga4gh-tes
        url: https://tes.example.org
        audience: urn:example:tes
    client_credentials:
      issuer: https://login.example.org/oidc/
      audience_parameter: resource
```

See [Tokens per TES
instance](access-control.md#tokens-per-tes-instance) for what to check
before relying on it.

**Accounting of resource usage (opt-in):** the Celery workers can now record
the run time and requested resources of each task that finishes at its TES
instance, with its owner, and admins get the totals per user at `GET /usage`
(`custom.accounting.enabled`); off by default, so nothing is recorded unless
you set it (see [Accounting of resource
usage](configuration.md#accounting-of-resource-usage)). Tasks that finished
before are not recorded. The endpoint needs the new rule `admins-get-usage`
of the base config: overlays whose policies are a list (which replaces all
rules) must add it, or admins get `403`. Since [0.9.0](#to-version-090), the
rule is named `authenticated-get-usage` instead, and overlays that still
name `admins-get-usage` stop the start. proTES creates the collection
`usage` with two indexes (`finished_at`; `user_id`, `finished_at`) on its
first start, also while accounting is off; the records are kept until you
delete them (see [Usage records](operations.md#usage-records)).

**Service clients (optional):** apps with client-credentials tokens of their
own (e.g., a workflow engine) can now create tasks and own them, if listed
in `security.auth.service_clients` (with their `issuer`) and mapped to the
role `user` in `security.access_control.client_mapping` (see [Service
clients](access-control.md#service-clients)). Nothing changes without them.
Configs that list service clients without `issuer` or without the role
`user` still don't start, now with a message that says what is missing; the
header naming users (`security.auth.on_behalf_of_header`) and clients acting
for users (`on_behalf_of`) are still refused. If a client's identity
provider puts only the client's own ID into `aud`, add that ID to
`security.auth.audience`: proTES accepts it for that client's own service
tokens only. Tasks of service clients belong to `client:<client ID>`
(`user_id` of their documents, and their owner roles). So users whose
subject starts with `client:` (possible only with an issuer whose subjects
are not namespaced) can no longer create tasks (`401`), also without service
clients, as they couldn't be told apart from clients; check for tasks of
such users before upgrading (see [Task owners](operations.md#task-owners));
their earlier tasks and usage records keep their `user_id`, which usage and
reports then count together with a service client of the same ID.

**Execution reports (with accounting):** admins can now get the usage
records as execution reports of the Tool Execution Report format of ELIXIR
Compute, version 0.0.2, without personal data (`GET /usage/reports`, see
[Execution reports](api.md#execution-reports)). Nothing else changes
for deployments without accounting. With accounting, the records of tasks that
finish from now on also hold the tool of the task (from the image of its
first executor, without version if the image is given with a digest, and
its tags `biotools_id` and `rrid`, which are reported only while listed in
`custom.accounting.reports.tags`, by default both), the times and total
output size of each attempt, and the version of proTES; records of earlier
tasks give no reports. Only tasks that completed, of images in trusted
namespaces, are reported (by default Docker Hub's official images and BioContainers). To
name your organization and the location of your TES instances in the
reports, or to trust further image namespaces, set
`custom.accounting.reports` (see
[Execution reports](configuration.md#execution-reports)). The endpoint needs
the new rule `admins-get-usage-reports` of the base config: overlays whose
policies are a list (which replaces all rules) must add it, or admins get
`403`.

**Worker probes (Helm chart):** the worker's container now has a readiness
and a liveness probe by default: the worker must answer `celery inspect
ping` through the broker (see the chart's README, Probes). Upgrades of the
chart then wait until the new worker answers (up to about 30 seconds more),
a worker that doesn't start keeps the rollout from replacing the old one,
and a worker that doesn't answer for 10 minutes is restarted. While the
broker is down, the worker pods are unready, so upgrades with `--wait`
time out then. Each check
takes about 0.4 CPU seconds of the worker's resources. What to check in
your values:

- `worker.readinessProbe: {}` or `worker.livenessProbe: {}` (the former
  defaults) now get the new probes, as Helm merges values into the
  defaults: set them to `null` to keep a worker without probes.
- Probes of your own are merged into the new ones: one with an `exec`
  command replaces the command and keeps the defaults' timings unless it
  sets them; one of another type (e.g., `tcpSocket`) also needs `exec:
  null`, or rendering fails.
- If `worker.command` sets the worker's node name (`--hostname`), change the
  probes' command to ping that name.
- With an external broker whose Celery transport has no remote control
  (e.g., Amazon SQS), the ping gets no answer: set both probes to `null`
  or replace them.

**Tested TES implementations:** CI tested this release against Funnel
0.12.3 (TES 1.1, by the label `tes.version` and from its service info),
TESP-API 0.2.0 with Pulsar 0.14.16 (TES 1.0) and tesk-api 1.1.0 with the
taskmaster and filer v0.10.6 (TES 1.0), as in [Notes on TES
implementations](configuration.md#notes-on-tes-implementations). Not tested:
tesk-api 2.0.0 (TES 1.1).

## To version 0.6.0

**FOCA 0.22 (all deployments):** proTES now requires FOCA 0.22.0, on the FOCA
0.22.0 image (see FOCA's release notes of
[0.21.0](https://github.com/elixir-cloud-aai/foca/releases/tag/v0.21.0) and
[0.22.0](https://github.com/elixir-cloud-aai/foca/releases/tag/v0.22.0), and
its [migration guide to 0.22](https://foca.readthedocs.io/en/v0.22.0/migration-0.22/)).
What this changes:

- **Discovery:** FOCA reads `serviceId`, which Cloud Registry 1.0.0rc2 has in
  `GET /verifications`, so TES instances are found with that version again.
- **Configuration files:** `${...}` now references an environment variable, and
  an unset variable or an invalid form stops the app. In your overlays, write
  `$$` for a literal `$` in these two cases.
- **Request identifiers:** responses have the header `X-Request-ID`. proTES now
  generates the identifier and ignores the client's, also in the field
  `request_id` of records. Behind a proxy that replaces or rejects clients'
  values, set `server.request_id.trust_incoming`.
- **Requests:** query parameters on operations without parameters, such as `GET
  /service-info?x=1` or `POST /tasks?x=1`, now fail with `400 Bad Request`, which
  may affect probes and clients that add a query string. So do unpaired surrogates
  in JSON, and, if your overlays patch the specs, values that don't fit the
  formats `date-time`, `date` or `uri`.
- **Workers:** the Celery worker now stops on invalid access control settings, as
  the app does. The chart and Docker Compose give both the same config; check
  this if you run workers with an overlay of their own.
- **Logging:** a `log` section naming filters or handlers that it doesn't configure
  stops the app, instead of falling back to the default logging.
- **MongoDB:** clients time out after 5 seconds when selecting a server and
  connecting; set `db.client_options` if your database needs longer.
- **Indexes:** documents that violate a unique index now stop the start with
  FOCA's `IndexConflictError`, with another message.
- **Validation errors:** requests that fail the validation of the API
  specification keep the validator's reason as `detail`
  (`exceptions.validation_reasons`). Where the invalid fields are known, their
  responses gain the members `type` (FOCA's problem type, a URL ending in
  `/problems/invalid-request/`), `code` (`invalid-request`) and `errors`, which
  lists them.
- **Plugin gateway:** refusals of per-request pipelines and backends (`400`,
  problem types `invalid-pipeline`, `invalid-backends` and `reserved-tag`,
  unchanged) and of `GET /plugins/{plugin_id}` get other messages, which name
  fields, settings and the positions of steps instead of the client's values,
  e.g., `Invalid pipeline: 0.alternatives.0.plugin (value_error)` (see FOCA's
  [plugin gateway
  messages](https://foca.readthedocs.io/en/v0.22.0/migration-0.22/#plugin-gateway-messages));
  with `exceptions.validation_reasons`, errors of the JSON parser keep the
  parser's message. Update clients that check these messages.
- **Logs:** requests (`Incoming request`) and denials of access control name the
  route instead of the path, and rejected requests are logged by the locations
  and codes of their invalid fields (otherwise the mapped `detail`) instead of
  the validator's reason; paths and reasons are logged only at `DEBUG`, so check
  log checks that rely on them. FOCA warns once per worker of what it deprecates ahead of its release on ASGI (e.g., of the
  werkzeug classes in the app's exception map).
- **Plugins:** resolving plugins that cap `foca<0.22` against this image fails. Ask
  their authors for a release. The image contains the release train
  `foca-plugins` 0.3.0 (was 0.2.0), whose plugins
  `foca-plugin-generic-routing-random` and `foca-plugin-tes-routing-distance`
  0.1.3 allow FOCA 0.18 to 0.22; they change nothing else.

**Docker Compose:** the Compose setup now runs the images of the Helm chart,
pinned to patch versions: RabbitMQ 4.3.7 (was the latest 4.1) and MongoDB
7.0.45 (was the latest 7.0). The database is not affected. Before upgrading,
stop submitting tasks and let the queue drain: if RabbitMQ doesn't start on
the data of 4.1 (`docker compose logs rabbitmq`), stop the stack and remove
RabbitMQ's volume, which holds the queued messages and is recreated with the
credentials on the next start (`docker compose down`, then `docker volume rm
<project>_rabbitmq-data`, with the Compose project's name, by default the name
of the directory).

**Service infos of TES instances:** proTES now reads the service infos of TES
instances (for their TES versions) without credentials, as they are public,
instead of with its access token or Basic credentials. TES instances that
refuse anonymous reads with `401` or `403` count as TES 1.0, with a warning
in the logs. Set their label `tes.version`, or set
`custom.tes.probe_with_token: true` to read service infos with credentials
as before, which sends proTES' token also to TES instances that tasks
aren't routed to (see [TES versions](configuration.md#tes-versions)).

**Tasks being canceled:** a task that is still `CANCELING`
`custom.controllers.post_task.polling.max_cancel_time` seconds after its cancel
(default 3600) is now set to `SYSTEM_ERROR` and no longer tracked, with a
warning in the logs of the Celery worker; before, it was polled until its TES
instance reported a final state, possibly forever. proTES now stores the time of
each cancel (`tracking.canceled_at`); for tasks that are `CANCELING` when you
upgrade (or that instances of the earlier version cancel during a rolling
upgrade), the time counts from when the upgraded workers next resume the
tracking of tasks (on their start, then every `polling.max_wait` seconds; see
[Task tracking](operations.md#task-tracking)). If a worker of the earlier
version stores another state over `SYSTEM_ERROR` during a rolling upgrade,
the upgraded workers set it back then. Raise the setting for TES
instances that take longer to cancel tasks (see
[Tasks](configuration.md#tasks)).

**API paths of discovered TES instances:** proTES now takes the URL that a
service registry lists as the base of the TES API of a discovered TES
instance if its service info is there (`GET <url>/service-info`), and
appends `/ga4gh/tes/v1` only otherwise; before, it always appended it. So
discovered TES instances that serve the TES API elsewhere (e.g., TESP-API,
listed as `https://tesp.example.org/v1`) no longer need an entry of their
own with `api_path`. Each process reads that service info once per
`custom.tes.version_cache_ttl` seconds per discovered TES instance, without
credentials unless `custom.tes.probe_with_token` is set; while it can't be
read, tasks go to other TES instances (see [API
paths](configuration.md#api-paths)). During a rolling upgrade, workers of
the earlier version poll tasks that upgraded instances forwarded to such a
TES instance at the default path, which fails: the tasks may become
`UNKNOWN` meanwhile, until upgraded workers poll them again.

**`.netrc` files:** requests to configured TES instances no longer get
credentials from a `.netrc` file of the environment (`~/.netrc`, or the file
of `NETRC`): before, `requests` added its Basic credentials to requests
without credentials (`auth: none`, and reads of service infos), put them in
place of proTES' access token, and looked them up again after redirects.
Requests to discovered TES instances never got them. If a TES instance
relied on them, set `auth: basic` for it instead (see [Credentials of TES
instances](access-control.md#credentials-of-tes-instances)).

**Size of responses of TES instances:** proTES now reads at most
`custom.tes.max_response_size` bytes of each response of a TES instance
(default 10 MiB), configured or discovered; larger responses fail, with an
error in the logs. Before, only the responses of discovered TES instances,
and those with the logs of finished tasks (view `FULL`), were limited, to
64 MiB. So tasks whose logs, as the TES instance returns them, are larger
than 10 MiB are now finished without them, and a TES instance that answers a
request to create a task with more than that leaves the task in
`SYSTEM_ERROR`, as its outcome is unknown. Raise the setting (from 1 MiB to
256 MiB), and the memory of the Celery worker with it (about 7 times the
limit per worker process), to keep larger logs (see [TES
instances](configuration.md#tes-instances)).

**Limits of the tasks per user (opt-in):** proTES can now limit the number
of unfinished and of stored tasks of each user
(`custom.controllers.post_task.limits`); off by default, so nothing changes
unless you set them (see [Task limits](configuration.md#task-limits)). proTES
creates a new index on the tasks (`user_id`, `task.state`) on its first start,
which takes a moment for large collections.

**Retention of finished tasks (opt-in):** the Celery workers can now delete
finished tasks `custom.retention.finished_days` days after they finished,
with their owner roles; off by default, so nothing changes unless you set it
(see [Retention of finished
tasks](configuration.md#retention-of-finished-tasks)). Deleted tasks leave
tombstones (documents with `task.id` and `deleted_at` only): exclude them
from your own queries of the tasks. Retention needs the image's base config
(`jobs.include` lists `pro_tes.retention.tasks`): overlays that replace
`jobs.include` must list it too. During a rolling upgrade, instances of the
earlier version don't know tombstones: until they are replaced, a request of
the owner of a deleted task to such an instance may fail with `500`. Tasks
tracked before version 0.3.0, and tasks failed by recovery before 0.6.0,
count from when they were forwarded or created, not from when they
finished: set `finished_days` with that in mind. proTES creates a new index
on the tasks (`task.state`, `_id`) on its first start, for the retention.

**Size of pages of the view `FULL`:** pages of `GET /tasks?view=FULL` now
also end before their tasks exceed
`custom.controllers.list_tasks.max_page_bytes_full` bytes (default
10 MiB, and 4 MiB in the Helm chart; a page has at least one task), besides
`max_page_size_full` tasks.
So pages with large tasks (e.g., long logs) hold fewer tasks than before,
and clients that page with `next_page_token` get all tasks as before; a
client that reads only the first page may get fewer tasks. Raise the setting
with the memory of the app to keep larger pages (see
[Tasks](configuration.md#tasks)).

## To version 0.5.0

**Routing default:** 0.4.0 routed tasks by the distance to their input data
by default, and so looked up the public IP addresses of the hosts of inputs
(and of TES instances without a configured `location`) at DB-IP and
Nominatim, third-party services, without the admin choosing it. In 0.5.0,
those lookups become an opt-in: the default pipeline is random routing
(`generic.routing.random`), and no addresses are sent to third parties. The plugin
`tes.routing.distance` is still installed in the image, but not enabled.
During a rolling upgrade, pods of 0.4.0 that still serve requests keep
looking up addresses until they stop; if that matters, scale the old
Deployment to 0 first (at the cost of a short downtime).

Deployments that relied on the default of 0.4.0 (or 0.3.0) now route in
random order. To get the behavior of 0.4.0 back, enable the plugin and put
it before the random routing in the pipeline (overlays replace lists, so
repeat the random step; see [Plugins](plugins.md#pipelines) for what is
sent to whom, and for the offline provider, which sends nothing):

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

With the Helm chart, set the same under `plugins` in your values (`available`
with `distribution` and `config.provider`, and `pipeline`; see the chart's
README). Overlays and values that set `plugins.pipeline` or list their own
plugins are not affected, except that `tes.routing.distance` is no longer
available unless you list it: a pipeline that uses it makes the app refuse to
start, naming the plugin; add the `available` entry above.

**Service info:** the new setting `custom.service_info.list_backends` (default:
`true`, as before) leaves the TES instances out of the public service info, and
keeps its field `gateway`; see [Service info](configuration.md#service-info).
No change is needed.

**Image (all deployments):** the image installs exactly the dependencies
locked in `uv.lock`, hash-checked, with uv instead of pip (see
[Dependencies](development.md#dependencies)); before, pip installed the
newest versions in the ranges of `pyproject.toml` at build time. So package
versions in the image may differ from those of an earlier image, and a
rebuild of the same commit gets the same packages. Building the image
yourself needs BuildKit (the default builder of Docker since version 23, or
`docker buildx`).

**FOCA 0.20 (all deployments):** proTES now requires FOCA 0.20.0 and
`foca-plugins` 0.2.0, on the FOCA 0.20.0 image (see [FOCA's migration
guide](https://foca.readthedocs.io/en/v0.20.0/migration-0.20/)). What this
changes:

- **No pip in the image:** `pip install` in an image derived from that of
  proTES, and any init script that runs pip in a container of it, now fail.
  Install with uv, mounted in the build, as the updated recipe does (see
  [Plugin images](plugin-images.md)); take `resolve.sh`, `download.sh`,
  `common.sh`, the `Dockerfile` and its `.dockerignore` from the release that
  you build on, and re-resolve `plugins.in`. For another index, `resolve.sh`
  now takes uv's variable (e.g., `UV_DEFAULT_INDEX`), which must also serve
  the dependencies that the image has, and `download.sh` both pip's
  (`PIP_INDEX_URL`) and uv's. The build argument `PLUGINS` works as before,
  with uv.
- **Your scans:** remove what you accepted for packages vendored by pip
  (setuptools 70.3.0, urllib3 2.7.0, msgpack 1.1.2) from your own
  `.trivyignore.yaml`, as the image no longer has them.
- **Plugins:** resolving plugins that cap `foca<0.20` against this image
  fails; foca-plugins allows FOCA 0.20 from its plugins' versions 0.1.2 and
  its release train 0.2.0 on. Ask the authors of other plugins for a release.
- **Provenance:** packages installed with uv record `uv` as their installer,
  so the `RECORD` digests in plugin provenance change once, for the same
  plugin versions.
- **Failed runs:** records in `failed_runs` (with
  `plugins.provenance.record_failed`) are now keyed by `run-<run ID>`, so a
  client's `X-Request-ID` can no longer overwrite one; look them up by the
  field `request_id`. Records written by earlier versions keep their keys
  until they expire, so cover both `_id` and `request_id` until then.
- **Failover on errors before sending:** with discovered TES instances, proTES
  now tries others when a TLS handshake fails or a request is invalid, as
  nothing was sent; before, this counted as outcome unknown. Redirect bodies
  above the size limit now fail without being read whole.
- **Validation errors:** startup errors of the config no longer show the
  invalid input, only the setting and the reason. Their `__cause__` is now a
  plain `ValueError`, for code that reads it.
- **Identity provider:** `client_credentials.issuer` and `token_endpoint` with
  user info (e.g., `https://user:password@idp.example.org/`) now stop the app
  at startup, as they would end up in the logs, and token endpoints with user
  info in a discovery document are refused. Authenticating at the identity
  provider uses `PROTES_CLIENT_ID` and `PROTES_CLIENT_SECRET`.
- **Plugin store:** `pluginStore.existingSecret` (see **Helm chart** below) and
  `plugins.defaults.store.key_secret` are available from this version on.
- **Dependencies:** FOCA requires `urllib3>=2.8` and `pymongo>=4.18.3`, which
  matters only if you pin older versions in a derived image.

**TES 1.1 (clients):** proTES serves [TES
1.1.0](api.md), so its service info reports `type.version: 1.1.0`, and it
accepts the filters `state`, `tag_key` and `tag_value` of `GET /tasks`, and
`path_prefix` in outputs. The fields `ignore_error`, `streamable` and
`backend_parameters` were accepted before. Clients that accept only the states
of TES 1.0 (e.g., py-tes before 1.1) need an update, as tasks may now be
`PREEMPTED` or `CANCELING`: after a request to cancel it, a task is `CANCELING`
until its TES instance reports its final state, where it was `CANCELED` right
away before. No data changes: stored tasks are valid as they are, and tasks
stored as `CANCELED` by earlier versions stay so until their TES instance has
finished them. The filters `tag_key` and `tag_value` need MongoDB 5.0 or later
(the chart and Compose use 7.0); other requests are not affected.

**Helm chart:** the chart now uses the library chart foca-common 0.4.0 (see
[FOCA's migration guide](https://foca.readthedocs.io/en/v0.20.0/migration-0.20/)).
Rendering now also fails on a global `config.security.auth.audience` that
FOCA wouldn't use, if it is invalid and each issuer has its own, and if
`protes.extraEnv` sets `FOCA_PLUGINS_STORE_KEY_SECRET`. New values are
optional, and without them the chart otherwise renders as before:

- `pluginStore.existingSecret`: an existing Secret with the key
  `store-key-secret`, the key secret of the plugin store. **Setting it makes
  existing entries that plugins keyed with `key_for()` unreachable.** See the
  [chart's README](https://github.com/elixir-cloud-aai/protes/blob/dev/deployment/README.md#secrets).
- `protes.replicas` and `protes.podDisruptionBudget`: several pods of the app.
- `protes.startupProbe`, `protes.readinessProbe` and `protes.livenessProbe`:
  replace the default probes of the app's container.

**TES 1.1 (operators):** proTES now adapts tasks to the TES version of each TES
instance (see [TES versions](tes-versions.md)). Tasks with features that TES
1.0 can't express (`ignore_error: true`, strict `backend_parameters`, wildcards
in output paths) are no longer sent to TES 1.0 instances; if none of TES 1.1 is
selected, they are rejected with `400 Bad Request`. Before, TESK rejected such
fields and ignored strict parameters. proTES reads the version from the service
info of each TES instance; **set the label `tes.version: "1.1"` for Funnel**,
and for other TES instances that report no valid TES version, as they count as
TES 1.0 otherwise (see [TES versions](configuration.md#tes-versions)). Plugins
get tasks in TES 1.1, as before, and route only among TES instances that can run
them.

**Logs in the view `FULL`:** proTES now gets a finished task once more from its
TES instance in the view `FULL`, and stores its standard output and error and
system logs, at most `post_task.max_log_size` per task (1 MiB by default; `0`
turns it off, see [Tasks](configuration.md#tasks)). Their owners can read them,
and stored tasks and pages of the view `FULL` get larger. Tasks that finished
before keep what they have.

**Outputs with wildcards:** proTES now rejects outputs with wildcards in their
`path` and without `path_prefix` (`400 Bad Request`), as TES 1.1 requires it (see
[TES versions](tes-versions.md)). That includes paths that mean `*`, `?` or
`[...]` literally (e.g., `/data/sample[1].txt`): as TES 1.1 has no way to escape
them, set `path_prefix` for them.

**Paths in tasks:** proTES now rejects tasks with a path over 4096 bytes (`400
Bad Request`; `path` of inputs and outputs, `path_prefix`, `volumes`, and
`workdir`, `stdin`, `stdout` and `stderr` of executors; see
[API](api.md)).

**API paths:** TES instances that serve the TES API elsewhere than at
`/ga4gh/tes/v1`, such as TESP-API at `/v1`, can now set `api_path` (`apiPath` in
the chart; see [API paths](configuration.md#api-paths)). No change is needed
otherwise.

**Tested TES implementations:** this version ran against real instances of Funnel
0.11.14 and TESP-API 0.2.0 in CI, but not against TESK or on Rahti (see [Notes on
TES implementations](configuration.md#notes-on-tes-implementations)).

**Rolling upgrades:** Celery workers of 0.4.0 can turn `CANCELING` back to
`RUNNING` until they stop, which corrects itself once the task is final. If its
TES instance deletes it instead, the task ends up `UNKNOWN`, until it is canceled
again. If that matters, scale the old worker Deployment to 0 first.

**Chart:** the chart now sets
`config.custom.controllers.list_tasks.max_page_size_full` to 6 instead of the
app's 64, as one page of the view `FULL` could exceed its memory limit of 256 MiB; clients
get smaller pages, and follow `next_page_token`. To keep 64, also raise
`protes.resources` (see [Tasks](configuration.md#tasks)). `config.custom: null`
and `helm upgrade --reuse-values` leave the app's 64.

## To version 0.4.0

Check each item; the sections below have the details.

1. **Image and chart:** deploy the image and the Helm chart of this release
   together; both are built on FOCA 0.19 (see [FOCA 0.18 and
   0.19](#foca-018-and-019) for the config changes of FOCA, and [Image and
   chart](#image-and-chart)).
2. **Plugins instead of middlewares:** `custom.middlewares` is refused at
   startup; remove it and configure the top-level section `plugins` (see
   [Plugins](#plugins)). Custom middlewares must be ported to FOCA plugins.
3. **Routing default:** as in 0.3.0, tasks go to the TES instance closest to
   their input data, with random order as the fallback, now with the plugins
   `tes.routing.distance` and `generic.routing.random` of foca-plugins, which
   the image contains. With the default settings, the hosts of inputs are
   still looked up at DB-IP and Nominatim; see [Routing](#routing) for the
   offline alternative and for FOCA's ordered failover. **0.5.0
   changes this default:** lookups are an opt-in (see [To version
   0.5.0](#to-version-050)).
4. **TES instances:** `custom.tes.service_list` and `custom.tes.discovery`
   are replaced by `custom.tes.backends` (in the Helm chart, by
   `tes.backends`); with a service registry, set the public URL of proTES
   (see [TES instance list](#tes-instance-list)).
5. **Access control rules:** custom lists of
   `security.access_control.policies` must add the new rules
   `users-list-plugins`, `users-get-plugins` and `owners-get-provenance`,
   or users get `403` (see [Task provenance](#task-provenance)); overlays
   that change rules by name keep them. The rule `admins-get-provenance`
   of 0.4.0 is removed again in later versions: leave it out, or admins
   can read the provenance of any task (see [To version
   0.9.0](#to-version-090)).
6. **Database:** proTES uses new collections in the database of the tasks:
   `plugin_builds`, `pipelines` and `failed_runs` (see [Task
   provenance](#task-provenance)) and `plugin_store` (see [Plugin
   store](#plugin-store)), and creates indexes on startup: the database
   user of proTES needs the right `createIndex` (part of `readWrite`).
   Custom configs used instead of the base config must declare the new
   collections. The collection `middlewares` is no longer used and can be
   dropped (see [Middleware management API](#middleware-management-api)).
7. **Clients:** tasks that no TES instance accepts fail with `503` (was
   `500`), requests that already passed proTES with `508 Loop Detected`
   (if loop detection is configured), and tasks with tags under `gateway.`
   other than `gateway.backends` (and `gateway.pipeline`, if enabled) with
   `400`, which affects clients that submit fetched tasks again (see
   [Plugins](#plugins) and [Task provenance](#task-provenance)). The plugin
   listing has new required fields (see [Plugin store](#plugin-store)).
8. **Forwards in task logs:** `logs[].metadata.forwarded_to` is removed,
   without a deprecation period: tasks are served without it, also those
   stored by earlier versions. Clients read the TES instance and the remote
   identifier of a task from its gateway tags `gateway.backend` and
   `gateway.backend_task_id` instead. `custom.storeLogs` is refused at
   startup, also by the Helm chart: remove it (see [Forwards in task
   logs](#forwards-in-task-logs)).
9. **Code that uses proTES as a library** (e.g., custom controllers):
   `TaskRuns.create_task()`, `TesClient` and the exceptions changed (see
   [Plugins](#plugins)), the TES instances are read with `get_backends()`
   (see [TES instance list](#tes-instance-list)), and the models
   `TesForward` and `Metadata` are removed (see [Forwards in task
   logs](#forwards-in-task-logs)).
10. **Tasks stored before 0.3.0:** unfinished ones are not resumed for
    tracking: they keep their last state (see [Task
    tracking](#task-tracking)).

### FOCA 0.18 and 0.19

proTES runs on FOCA 0.19 (was 0.17). Custom configs must apply the config
changes of FOCA 0.18 and 0.19 (see the FOCA release notes and migration
guides). With FOCA 0.18, settings and checks that proTES had of its own are
FOCA's:

- `custom.access_control.require_admin` moved to
  `security.access_control.require_admin` (`true` in the base config, as
  before); the old key is refused, also by the Helm chart.
- FOCA refuses group mappings without a group claim
  (`security.access_control.claim_groups`) with a `ValueError` (before, a
  warning, and proTES then refused to start without admins), and counts
  configured rules (`security.access_control.policies`) that grant the role
  `admin` as admins, too.
- FOCA warns of values of the service info in reserved example domains
  (e.g., `id`, `organization.url`), and no longer of `organization.name`.
- Requests rejected by the validation of the API specification (e.g., a task
  with an invalid field) get the reason as `detail` (e.g., `'none' is not of
  type 'array' - 'executors'`) instead of `The request is malformed.`
  (`exceptions.validation_details`).
- Rules of access control changed in the database directly (e.g., with
  `mongosh`) apply only after a restart of proTES (see [Task
  owners](operations.md#task-owners)). Instances of earlier versions don't
  record their changes of rules, and proTES adds owner roles with each new
  task: once all instances run this version, restart them once more (e.g.,
  `kubectl rollout restart deployment/<app>` with the Helm chart, `<app>` as
  in its README, Names and labels), so that they apply the owner roles of
  tasks created during the rolling update; until then, owners of such tasks
  may get `404` from instances of this version. To avoid this window, stop
  the instances of the earlier version before starting those of this version
  (e.g., scale the app's Deployment to 0 first), at the cost of a short
  downtime (see FOCA's [migration guide to
  0.18](https://foca.readthedocs.io/en/latest/migration-0.18/)).
- With several trusted issuers (`security.auth.issuers`), subjects are now
  namespaced by issuer (`<issuer>|<sub>`), so that equal subjects of
  different issuers are different users. Owners of stored tasks
  (`user_id`, owner roles) and roles granted to users via the permissions
  API are stored with bare subjects and then no longer apply: list the
  issuer whose users own the stored tasks with `namespace: ""` (e.g.,
  `issuers: [{issuer: "https://login.example.org/oidc/", namespace: ""},
  "https://other.example.org/"]`, also in the Helm chart's
  `config.security.auth.issuers`), or rewrite
  the stored subjects to the namespaced form, both the owner roles
  (`policy_rules`, `user:<issuer>|<sub>`) and the owners of the tasks
  (`user_id` of the documents in `tasks`, `<issuer>|<sub>`): access depends
  on the owner roles, and operators find tasks by `user_id` (see FOCA's [migration
  guide](https://foca.readthedocs.io/en/latest/migration-0.18/#subjects-of-several-issuers)).
  The owners of tasks created since are stored in the namespaced form, too
  (see [Task owners](operations.md#task-owners)).
  Deployments with a single trusted issuer are not affected.

### TES instance list

TES instances are listed in `custom.tes.backends`, a typed backend list of
FOCA, in order (see [TES instances](configuration.md#tes-instances)): TES
instances (`type: ga4gh-tes`) and service registries whose verified TES
instances are used in their place (`type: ga4gh-service-registry`). It
replaces `custom.tes.service_list` and `custom.tes.discovery` (of 0.3.0), which stop
the app with a hint of the mapping: first the entries of `service_list`, in
order, each with `type: ga4gh-tes` (and its `url`, `auth` and `basic`),
then the registry of `discovery`, if any, as one entry with `type:
ga4gh-service-registry`, its `registry_url` as `url`, and its other
settings (`refresh_interval`, `timeout`, `versions`, `environments`,
`auth`, `allow_private_addresses`), which keeps the order of earlier
versions. For example, this config of 0.3.0:

```yaml
custom:
  tes:
    service_list:
      - url: https://tes.example.org
      - url: https://tes.example.com
        auth: none
    discovery:
      registry_url: https://registry.example.org/ga4gh/registry/v1
      environments: [prod]
    client_credentials:
      issuer: https://login.example.org/oidc/
```

becomes:

```yaml
server:
  public_url: https://protes.example.org/
custom:
  tes:
    backends:
      - type: ga4gh-tes
        url: https://tes.example.org
      - type: ga4gh-tes
        url: https://tes.example.com
        auth: none
      - type: ga4gh-service-registry
        url: https://registry.example.org/ga4gh/registry/v1
        environments: [prod]
    client_credentials:
      issuer: https://login.example.org/oidc/
```

With a registry, set the public URL of proTES (`server.public_url`; the Helm
chart sets it from `hostName` or `publicUrl`): proTES refuses to start
without it. TES instances at or below the public URL are never used, also
without registries, and proTES refuses to start if one of the configured TES
instances is (e.g., `https://<hostName>/funnel` behind the same ingress, if
proTES is served at `https://<hostName>/`: serve proTES under a host or path
prefix of its own, and set `publicUrl` to it, or move the TES instance to
another host). `url_schemes` is set per entry: entries with `http` URLs (for
local tests only) need `url_schemes: [https, http]`;
`custom.tes.url_schemes` applies to the identity provider only. A registry
whose last good read is older than `max_stale` seconds (default: 3600)
yields no TES instances until it can be read again (earlier versions kept
its last list indefinitely), and its own host must have public addresses,
unless `registry_allow_private_addresses` is set. The service info lists the
TES instances as objects (`backends`: `id`, `url`, `source`, `group` and
`labels` of each) instead of URLs.

### Plugins

FOCA's plugin engine replaces the middlewares of proTES (see
[Plugins](plugins.md)). The packages `pro_tes.middleware` and
`pro_tes.plugins` are removed, and with them the distance-based and random
task distribution and the dependency `geopy`.

- `custom.middlewares` is refused: the app stops with a hint to the
  top-level section `plugins`. Remove it from custom configs; set
  `plugins.pipeline` instead (see [Plugins](plugins.md)). The Helm chart
  sets the plugins from the values `plugins` (e.g., `plugins.pipeline`,
  with camelCase keys, see the chart's [README](deployment.md)) and refuses
  `config.custom.middlewares`.
- Tasks go to the TES instance closest to their input data by default,
  with random order as the fallback, as before (0.5.0 changes this
  default, see [To version 0.5.0](#to-version-050)), but with plugins
  instead of middlewares (see [Routing](#routing)).
- Tasks that no TES instance accepts fail with `503 Service Unavailable`
  (was `500 Internal Server Error`), also if no TES instance is configured,
  and if none accepted within `plugins.defaults.forward_timeout` (20 seconds
  in the base config, so that forwarding a task and getting its state fit
  into 60 seconds, apart from other work such as registry reads; see [TES
  instances](configuration.md#tes-instances));
  errors of the plugin engine have a `problem_type`. Tasks with tags under
  `gateway.` other than `gateway.backends` (and `gateway.pipeline`, if
  enabled) are rejected with `400 Bad Request`; TES instances get the tasks
  without these tags. If the public URL of proTES
  (`server.public_url`) or `plugins.gateway_id` is set (the Helm chart sets
  the former), requests to TES instances carry a `Via` header, and requests
  that already passed proTES are refused with `508 Loop Detected` (see
  [Plugins](plugins.md#how-a-task-is-processed)).
- Custom middlewares must be ported to FOCA plugins (see FOCA's
  documentation): installed packages with entry points of the group
  `foca.plugins`.
- Code that calls `TaskRuns.create_task()` directly (e.g., custom
  controllers) passes the inbound request and the caller
  (`inbound=foca.plugins.adapter.inbound_from_request(task)`,
  `principal=foca.plugins.adapter.current_principal()`), and gets the
  response body and headers (`(body, headers)`) instead of the body.
  `TesClient.create_task()` is replaced by `TesClient.forward()`, and the
  exceptions `NoTesInstancesAvailable`, `MiddlewareException`,
  `InvalidMiddleware`, `InputUriError`, `IPDistanceCalculationError` and
  `TesUriError` are removed (FOCA's `NoBackendAvailable` and other
  `GatewayError`s take their place).

Code that calls `TaskRuns` directly passes the request path of the tasks:
`create_task(task=…, collection=…, …)` and `list_tasks(collection=…, …)`;
`TaskRuns` no longer reads them from the request.

### Routing

!!! note "Changed in 0.5.0"

    The default described here is that of 0.4.0 only. In 0.5.0, the
    default pipeline becomes random routing, and distance routing with
    lookups at DB-IP and Nominatim becomes an opt-in (see [To version
    0.5.0](#to-version-050)).

0.3.0 sent each task to the TES instance closest to its input data
(middleware `TaskDistributionDistance`, which located TES instances and
inputs with DB-IP and Nominatim), with random order as the fallback
(`TaskDistributionRandom`). This version does the same with the routing
plugins of [foca-plugins](https://foca-plugins.readthedocs.io/en/latest/),
which the image contains (the release train `foca-plugins` 0.1.0, with
`foca-plugin-tes-routing-distance` and `foca-plugin-generic-routing-random`
0.1.1): the default pipeline is `tes.routing.distance`, then
`generic.routing.random`, and the plugins' defaults in the base config
(`provider: dbip`) locate addresses as 0.3.0 did, so the default behavior
and the data sent to third parties are those of 0.3.0 (see
[Plugins](plugins.md#pipelines)). Check:

- Nothing to change if you relied on the default of 0.3.0. Overlays that set
  `plugins.pipeline` replace the default pipeline (lists are replaced), and
  `plugins.available` is merged with the base config's.
- Offline lookups without third parties: set `provider: offline` and a GeoIP
  database that you add in a derived image (see
  [Plugins](plugins.md#pipelines) and [Plugin images](plugin-images.md)).
- To route by order instead (the TES instances in the order of
  `custom.tes.backends`, those of each registry shuffled, the next one if a
  TES instance doesn't accept the task), set the pipeline to FOCA's
  `foca.routing.ordered`:

```yaml
plugins:
  pipeline:
    - id: route
      alternatives:
        - plugin: foca.routing.ordered
```

### Task provenance

New tasks have the provenance of their plugin pipeline in `provenance` of
their document (see [Task provenance](operations.md#task-provenance));
tasks stored by earlier versions have none, and are read, tracked and
canceled as before. proTES declares three collections in the database of the
tasks: `plugin_builds`, `pipelines` and `failed_runs`, whose TTL index on
`failed_at` (30 days) it creates on startup; MongoDB creates the
collections with their first document. Custom configs that are used
instead of the base config (not as overlays, which keep its collections)
must declare them, too. Records of failed runs are stored only with
`plugins.provenance.record_failed: true`; without it, `failed_runs` stays
empty.

Owners and admins get the provenance with `GET /tasks/{id}/provenance`
(rules `owners-get-provenance` and `admins-get-provenance` of the base
config; custom lists of `security.access_control.policies` must add them;
admins no longer get it since [0.9.0](#to-version-090)).
New tasks have the gateway tags of FOCA (`gateway.pipeline_source`,
`gateway.backend`, ...; see [Gateway tags](api.md#gateway-tags)), served
with the task: clients that submit a fetched task again must drop the tags
under `gateway.` other than `gateway.backends` and `gateway.pipeline`, or
it is rejected (`400`). These tags replace `logs[].metadata.forwarded_to`
(see [Forwards in task logs](#forwards-in-task-logs)).

Users list what they may choose per task with `GET /plugins`, and the
service info has a field `gateway` (see [Choices of
clients](plugins.md#choices-of-clients)). Custom lists of
`security.access_control.policies` must add the rules of the base config,
or users get `403`:

```yaml
security:
  access_control:
    policies:
      users-list-plugins: [p, user, /ga4gh/tes/v1/plugins, (GET)|(HEAD)]
      users-get-plugins: [p, user, "/ga4gh/tes/v1/plugins/:id", (GET)|(HEAD)]
```

### Forwards in task logs

proTES no longer records the TES instance and the remote identifier of a
task in its logs (`logs[].metadata.forwarded_to`, a list of `tesForward`
objects with `id`, `url` and `forward_time`), and the API specification no
longer has `tesForward`. This field was not TES-compliant: `metadata` is a
map of strings, so strict clients could fail on tasks. It is removed in
0.4.0 without a deprecation period. Clients that read it use the gateway
tags of the task instead (see [Gateway tags](api.md#gateway-tags)), served
in the views `BASIC` and `FULL`:

- `forwarded_to[-1].url`: `gateway.backend`;
- `forwarded_to[-1].id`: `gateway.backend_task_id`;
- `forwarded_to[-1].forward_time`: `gateway.forwarded_at`.

Tasks stored by earlier versions have no gateway tags; they are served
without `forwarded_to` and the other backend references of earlier versions
in their log metadata (`remote_task_id`, `tes_uri`), and without other
metadata that isn't strings; string metadata is served as stored. They are
still canceled at the TES instance they were forwarded to (by
`tes_endpoint.task_id`, or by the forwards or `remote_task_id` that stay in
the database, for tasks stored before 0.3.0; tasks with malformed forwards
can't be canceled, `409`), and tracked if they have `tes_endpoint.task_id`:
unfinished tasks stored before 0.3.0 keep their last state (see [Task
tracking](#task-tracking)). Their final logs are stored without the forwards
once they have finished.

The setting `custom.storeLogs` (`execution_trace`), which only switched
these forwards, is removed: the app refuses to start with it, and the Helm
chart refuses to render with `config.custom.storeLogs`; remove it from
custom configs and overlays.

In code that uses proTES as a library, the models `TesForward` and
`Metadata` (of `pro_tes.ga4gh.tes.models`) and the function
`flatten_forwards()` (of `pro_tes.ga4gh.tes.task_runs`) are removed;
`TesTaskLog.metadata` is a map of strings (`dict[str, str]`), and drops
values that aren't strings.

### Plugin store

FOCA 0.19 gives plugins a key-value store (`ctx.store`, e.g., for caches
and per-user counters; see [Plugin store](operations.md#plugin-store)).
proTES keeps its entries in the collection `plugin_store` of the database of
the tasks and creates its indexes on startup, so the database user of
proTES needs the right to create indexes (`createIndex`, part of the role
`readWrite`, which the Helm chart grants its app user; for an external
MongoDB, check the roles of the user). Without it, proTES starts anyway and
logs an error, and writes of plugins to the store fail. The new settings
`plugins.defaults.store` and `plugins.available.<id>.store` (`enabled`,
`max_entry_size`, `max_ttl`; see [Plugins](configuration.md#plugins)) have
defaults, so configs need no change.

The plugin listing (`GET /plugins`, `GET /plugins/{plugin_id}`) has two new
required fields per plugin, from version 1.1.0 of FOCA's specification of
the listing on: what the plugin keeps in its store (`data_stored`) and the
store's mode (`storage`: `shared`, `local` or `off`). Clients that validate
listings against an earlier specification must accept them.

### Middleware management API

The middleware management API is no longer registered, and its
specification is removed: plugins are configured only (see
[Plugins](plugins.md)). Its collection (`middlewares`) is no longer
created, so it can be dropped.

### Image and chart

The image serves the app with FOCA's Gunicorn settings for containers
(`gunicorn --config python:foca.gunicorn_config 'pro_tes.app:init_app()'`,
its default command); `pro_tes.gunicorn_config` of 0.3.0 is gone, so
deployments that override the command must change the module. The Helm
chart of this release needs the image of this release.

TES instances are listed in the chart's value `tes.backends`, with the
chart's camelCase keys (e.g., `urlSchemes`, `basic.usernameEnv`), instead
of `config.custom.tes.service_list` and `discovery`, on which rendering
fails (see the chart's README, Configuration). The chart sets the public URL
of proTES (`server.public_url`) to `https://<hostName>/`, or to `publicUrl`
if set.

## From versions before 0.3.0

Deployments from before 0.3.0 (images tagged by date, FOCA 0.12) apply the
steps of [To version 0.4.0](#to-version-040), too, and those of this part.

### Configuration

proTES runs on Python 3.13. Custom configs must apply the
config changes of FOCA 0.14 to 0.17 (see the FOCA release notes and
migration guides), e.g., `exceptions.mapping` instead of the old exception
members, and no `validation_methods`, `validation_checks`, `environment` or
`use_reloader`.

The service info is configured in `service_info.service` (see [Service
info](configuration.md#service-info)); it is no longer stored in the
database, so the `service_info` collection can be dropped.

Unknown keys in `custom` are errors: the app and the Celery worker refuse
to start with them, naming them, instead of ignoring them (e.g., a
misspelled list of TES instances, which left it empty).
Remove the keys that had no effect from config overlays: all of
`custom.celery` (`custom.celery.monitor.timeout` and
`custom.celery.message_maxsize`) and of `custom.controllers.celery`
(`custom.controllers.celery.monitor.timeout` and
`custom.controllers.celery.message_maxsize`).

API specifications (`api.specs`) and access control rules
(`security.access_control.policies`) of the base config are named entries
(the spec `tes`; rules `users-create-list-tasks` (split in 0.8.0, see
[To version 0.8.0](#to-version-080)),
`owners-get-cancel-tasks`, `owners-get-provenance`, `admins-get-provenance`
(removed, see [To version 0.9.0](#to-version-090)),
`users-list-plugins`, `users-get-plugins`, `admins-list-add-permissions`
and `admins-manage-permissions`; the last two removed in 0.8.0, see
[To version 0.8.0](#to-version-080)), which overlays change by name (see
[Roles](access-control.md#roles)); overlays that give lists still replace
them. The configured rules replace the stored ones atomically on startup,
and stored configured rules are removed if an overlay sets no rules. During
a rolling update, instances of earlier versions don't get this guarantee:
update all instances before changing the configured rules, and don't start
earlier versions again afterwards (see FOCA's [migration guide to
0.17](https://foca.readthedocs.io/en/latest/migration-0.17/), also for
downgrades).

### Authentication

The TES API requires access tokens of trusted issuers, and roles from groups
of the identity provider (see [Access control](access-control.md)); before,
anyone could create, list, read and cancel all tasks. Deployments must set
the trusted issuers (`security.auth.issuers`), the audience
(`security.auth.audience`) and the groups of the roles
(`security.access_control.claim_groups` and `group_mapping`, at least one
group of the role `admin`): proTES doesn't start without them (unless
`security.access_control.require_admin` is false). Clients send
`Authorization: Bearer <token>` with each request. HTTP Basic credentials of
requests are no longer passed through to TES instances: proTES uses
credentials of its own for them (see [TES instances and their
credentials](#tes-instances-and-their-credentials)). The Helm chart sets the
config overlay from the value `config`.

Only access tokens as per RFC 9068 (`typ` header `at+jwt`) are accepted;
other tokens of the trusted issuers, such as ID tokens, are rejected with
`401` (see [Authentication](access-control.md#authentication) for identity
providers that set another `typ` header, or none). The challenge of `401`
responses for invalid tokens has an `error_description`, too. The new
option `security.auth.clients` limits the accepted tokens to those of
certain clients (by default, clients are not restricted).

### Task ownership

Users see, read and cancel only their own tasks, and admins no longer may do
everything: they can't see the tasks of others, and only manage the access
control rules (see [Task ownership](access-control.md#task-ownership)).
Tasks of others and unknown tasks get `403 Forbidden` (was `404 Not Found`
for unknown tasks). The rule `users-get-cancel-tasks` is replaced by
`owners-get-cancel-tasks`, and the access control model
(`pro_tes/access_control/model.conf`) has owner roles (`g2`) and no longer
lets admins do everything: overlays naming the old rule, or custom models,
must be updated. Rules added via the permissions API are kept: check that
none of them gives users or admins access to all tasks (e.g., `p, user,
/ga4gh/tes/v1/tasks/:id, GET`).

proTES refuses to start if access control is not enabled and enforced, or
if service clients are configured (`security.auth.service_clients`,
`on_behalf_of_header`, `security.access_control.client_mapping`), which it
doesn't support yet.

Tasks stored by earlier versions have no owner, so nobody can see them
through the API; operators can give them to their users, or purge them (see
[Task owners](operations.md#task-owners)). Each new task adds two rules to
the access control database.

### Task identifiers

Task identifiers (`task.id`) are unique in the database: on startup,
proTES creates a unique index on them (and an index on `worker_id`), and
drops the index of earlier versions (`task_id_1_worker_id_1`), which never rejected a task identifier
that was used already. While stored tasks share identifiers, the index
can't be created, and proTES (the API and the Celery workers) refuses to
start: the error names the shared identifiers (up to 10), and how many
tasks have each. proTES doesn't change these tasks; resolve the duplicates in the
database of the tasks (`taskStore`, unless `MONGO_DBNAME` names another),
e.g., with `mongosh` (`use <database>`), and start proTES again:

1. Back up the tasks, e.g., with
   `mongodump --db <database> --collection tasks`.
2. Find the shared identifiers (`_id: null` stands for tasks without
   identifier, which the API can't serve anyway):

    ```js
    db.tasks.aggregate([
      { $group: { _id: "$task.id", n: { $sum: 1 } } },
      { $match: { n: { $gt: 1 } } },
    ])
    ```

3. List the tasks of each shared identifier:

    ```js
    db.tasks.find(
      { "task.id": "<id>" },
      { "task.id": 1, "task.state": 1, "task.creation_time": 1, user_id: 1 },
    )
    ```

4. Keep one task under the identifier, and either delete each of the
   others, or give it an identifier that is used neither by a task nor by
   owner roles (and tell its owner the new identifier, as the old one now
   leads to the task kept):

    ```js
    db.tasks.deleteOne({ _id: ObjectId("<_id>") })
    db.tasks.updateOne(
      { _id: ObjectId("<_id>") },
      { $set: { "task.id": "<new id>" } },
    )
    ```

5. If the tasks have owners (`user_id`), check the owner roles on the
   identifier: they gave each owner access to all tasks of the identifier.
   Delete those of the owners of the other tasks, and give the owners of
   renamed tasks roles on the new identifiers (see [Task
   owners](operations.md#task-owners)):

    ```js
    const paths = ["/ga4gh/tes/v1/tasks/<id>", "/ga4gh/tes/v1/tasks/<id>:cancel"]
    db.policy_rules.find({ ptype: "g2", v2: { $in: paths } })
    // the roles of a user who doesn't own the task kept
    db.policy_rules.deleteMany({ ptype: "g2", v0: "user:<sub>", v2: { $in: paths } })
    ```

### TES instances and their credentials

TES instances are listed in `custom.tes.backends` (see [TES instance
list](#tes-instance-list)).

Each entry of a TES instance has the URL of the TES instance (`url`) and how
proTES authenticates at it (`auth`), instead of a URL; `auth` defaults to
`client_credentials`, an access token of proTES itself (see [Credentials of
TES instances](access-control.md#credentials-of-tes-instances)). For each
URL of the old list, add an entry, e.g., `- type: ga4gh-tes` with `url:
https://tes.example.org`, and choose its `auth`:

- `client_credentials` for TES instances that accept tokens of proTES' own
  client: register a client for the client credentials grant at the
  identity provider, set its issuer (or token endpoint) in
  `custom.tes.client_credentials`, and its ID and secret in the environment
  variables `PROTES_CLIENT_ID` and `PROTES_CLIENT_SECRET` of the app and the
  Celery worker;
- `basic` for TES instances that require HTTP Basic credentials, with the
  names of the environment variables that hold them (`basic.username_env`
  and `basic.password_env`), set for the app and the Celery worker;
- `none` for TES instances that need no credentials.

proTES creates, gets and cancels tasks with a single request each, to
`<url>/ga4gh/tes/v1` only (earlier versions also tried `<url>/v1` and
`<url>`, and the next path or TES instance after timeouts and server
errors, so that TES instances could get a task more than once). TES
instances must serve the API at `/ga4gh/tes/v1` of their configured URL;
requests to create and cancel tasks don't follow redirects.
Tasks that a TES instance may have accepted without confirming it fail
with `SYSTEM_ERROR` and `502 Bad Gateway`, instead of being sent to the next
TES instance (see [TES instances](configuration.md#tes-instances)).
Requests to TES instances time out after `custom.tes.timeout` seconds
(default: 15, instead of 5); `custom.controllers.post_task.timeout`
(`post`, `poll` and `job`), which had no effect, was removed: remove it
from config overlays.

The base config no longer lists public TES instances; deployments list
their own. URLs of TES instances must use `https`, unless the entry's
`url_schemes` allows `http`, and must not have credentials; duplicate
entries (with the same identifier, by default the normalized URL) are
rejected. Tasks are only forwarded to configured and discovered TES
instances; plugins can only choose among them. Code that reads the TES
instances gets them from
`pro_tes.ga4gh.tes.backends.get_backends()` (FOCA's `Backend`s, in order),
instead of `custom.tes.service_list`; `get_backend(url)` returns the
backend together with its entry of `custom.tes.backends` (`(backend,
entry)`), and `TesClient` takes both.

Tasks with credentials in the URLs of their inputs or outputs
(`https://user:password@host/...`) are rejected with `400 Bad Request`, for
all TES instances (Funnel instances got them before); set
`custom.controllers.post_task.url_credentials` to `strip` to remove the
credentials instead.

On startup, proTES removes the HTTP Basic credentials of callers that
earlier versions stored with each task (`basic_auth`), and credentials in
the URLs of inputs and outputs of stored tasks (also of the outputs that
TES instances logged). The Celery worker refuses to start, too, if
credentials of TES instances are missing. Stored tasks are still tracked
and canceled with the credentials now configured for their TES instance.
The Celery task that tracks tasks no longer takes credentials
(`user`, `password`), so the new worker rejects tracking jobs that earlier
versions queued but no worker started yet: upgrade while no tasks are being
submitted, so that the queue is empty.

### Errors

Errors are [problem details](api.md#errors) (`title`, `status`, `detail`)
instead of objects with `message` and `code`.

### Stored tasks

`logs[].metadata.forwarded_to` of tasks is a list of forwards (`id`, `url`,
`forward_time`), in the order of forwarding, instead of a nested
`tesNextTes` object. Tasks stored by earlier versions are still read, and
can be canceled as before (unfinished ones keep their last state, see
[Task tracking](#task-tracking)). Since the move to plugins, forwards are no longer
recorded or served (see [Forwards in task logs](#forwards-in-task-logs)).

Earlier versions kept polling tasks that their backend reported as
`PREEMPTED`, which is a final state. These tasks are stored as `PREEMPTED`
already, but their final logs are not. The upgrade ends this polling, as
it ends all tracking by the old Celery worker; the logs of these tasks
aren't fetched again.

Tasks that no TES instance accepts (`503`), and tasks that plugins make
invalid or reject, are no longer kept: they are deleted, with
their owner's roles on them, instead of being stored as `SYSTEM_ERROR`, so
that failed requests don't fill the database. Tasks that a TES instance may
have accepted (`502`) are still stored as `SYSTEM_ERROR`. Tasks stored as
`SYSTEM_ERROR` by earlier versions are kept.

### Task tracking

Tasks are tracked by short polls that schedule the next one, instead of one
Celery task per task that held a worker process until the task finished (see
[Task tracking](operations.md#task-tracking)), so a few worker processes
track many tasks. Polls are acknowledged after they ran, and workers resume
the tracking of stored unfinished tasks when they start: restarts and
upgrades of the workers no longer stop the tracking of tasks. Only tasks
with a remote identifier in `tes_endpoint.task_id` (see [Task times and
remote identifiers](#task-times-and-remote-identifiers)) are resumed:
unfinished tasks stored by earlier versions keep their last state.

Failed polls no longer make a task fail: after
`custom.controllers.post_task.polling.attempts` consecutive failed polls
(not failed polls over the task's whole life), its state is `UNKNOWN` until
the TES instance answers again, and polls back off up to
`polling.max_wait` seconds (new, default 600); the first poll is retried,
too, and so are polls of tasks whose TES instance is not (or no longer)
configured or discovered. `polling.wait` and `polling.attempts` must be
positive, and `wait` and `max_wait` below 1800. The workers no longer set
`INITIALIZING` when they start tracking a task: the state is the one
reported by its TES instance.

### Task times and remote identifiers

Times of tasks (`creation_time`, and `start_time` and `end_time` of the
logs) are in UTC, in RFC 3339 format (e.g.,
`2026-10-22T12:34:56.789012+00:00`), instead of local-time strings such as
`10-22-2026 14:34:56`; times of tasks stored by earlier versions are served
as stored. proTES sets `creation_time`, and rejects tasks that set it
(`400`), as the TES specification marks it read-only.

The identifier of a
task at its TES instance is also stored in `tes_endpoint.task_id` (not
served), so that tasks can be canceled without forwards in their logs.

New tasks are stored with the state that their TES instance reports when
they are forwarded (e.g., `QUEUED`), instead of `UNKNOWN` until the Celery
worker tracks them. Tasks in state `UNKNOWN` are canceled at their TES
instance too (canceling them returned `200` without effect); tasks that
have not finished, but whose identifier at their TES instance is unknown,
can't be canceled (`409 Conflict`; was `500`, or `200` without effect
for tasks in state `UNKNOWN`). Tasks in state `UNKNOWN` without
identifier at a TES instance (also none in their logs) that were stored
more than `custom.controllers.post_task.max_create_time` seconds ago
(default 3600) are set to `SYSTEM_ERROR` by the Celery workers, also those
stored by earlier versions (see [Task
tracking](operations.md#task-tracking)).

### Task listing

`GET /tasks` returns an empty `next_page_token` on the last page (it
returned the last task's identifier, so clients kept paging), and an empty
page instead of an error if no task matches; invalid page tokens and page
sizes are rejected (`400`). Pages have 256 tasks by default (was 5) and at
most 2047 (`custom.controllers.list_tasks`, see
[Tasks](configuration.md#tasks)). `name_prefix` is taken literally, not as a
regular expression. proTES no longer starts if
`custom.controllers.list_tasks.default_page_size` exceeds `max_page_size`.
Pages of the view `FULL` have at most 64 tasks
(`custom.controllers.list_tasks.max_page_size_full`), also by default:
clients that list full tasks must follow `next_page_token`.

Tasks with an inline content of an input (`inputs[].content`) of more than
128 KiB (`custom.controllers.post_task.max_inline_content`) are rejected
with `413 Content Too Large`; raise the limit (and
`server.max_content_length`) if needed, or use inputs with URLs.

### Image

The image installs proTES as a package: it serves the app with `gunicorn
--config python:foca.gunicorn_config 'pro_tes.app:init_app()'` (its
default command, with FOCA's settings for containers; earlier images of this
layout loaded the same settings from `pro_tes.gunicorn_config`, which is
gone), and runs the Celery worker with `celery --app
pro_tes.celery_worker worker`. `/app/pro_tes`, `gunicorn.py` and `wsgi.py` are
gone, and the environment variables `GUNICORN_PROCESSES` and
`GUNICORN_THREADS` are replaced by `GUNICORN_CMD_ARGS` (see
[Server](configuration.md#server)). The Helm chart of this version needs
images of this version, and the legacy chart (versions 2 and 3.0.0) needs
earlier images. Released charts have the version of their release, so chart versions
restart below 3.0.0.

Images are tagged `dev` and `sha-<commit>` for commits on `dev`, and `X.Y.Z`
for releases; `latest` is the highest stable release, no longer the latest
commit on `dev`, and date tags are no longer pushed (see [Versioning and
releases](development.md#versioning-and-releases)). The Helm chart takes
the image tag from `protes.tag`, which defaults to the chart's `appVersion`:
`dev` in the repository, the release version in released charts (see
[Image](deployment.md#image)). `protes.image` may still include a tag (e.g.,
`elixircloud/protes:{{ version }}`); the Celery worker runs the app's image.

### Helm chart

The Helm chart is replaced by a chart on FOCA's library chart `foca-common`
(see [Deployment](deployment.md)): other values (camelCase, e.g., `hostName`
instead of `applicationDomain`), resource names and selectors, Secrets of
your own for MongoDB and the broker instead of credentials in the values
(the broker's user was `guest:guest`), Flower off by default and with
credentials from a Secret (was always on, with `admin:admin`),
NetworkPolicies, pinned images, and an Ingress for all paths (was
`/ga4gh/tes/v1` only), or a Gateway API HTTPRoute. The chart has no defaults
for a particular ingress controller: to enable the app's NetworkPolicy
(`protes.networkPolicy.enabled`), set its peers
(`protes.networkPolicy.ingressFrom`, none by default), and with
ingress-nginx, raise its body size limit by an annotation if you raise
`config.server.max_content_length` above 1 MiB (see [Exposing the
app](deployment.md#exposing-the-app)). Releases of the legacy
chart can't be upgraded: uninstall them and install the new chart, keeping
the data as described in [From the legacy
chart](deployment.md#from-the-legacy-chart).

### Docker Compose

Docker Compose runs MongoDB 7.0 (was 3.6, which current PyMongo releases
can't connect to), and keeps the data in named volumes instead of
`PROTES_DATA_DIR` (default `../data/pro_tes`), whose data is not migrated.
MongoDB can't upgrade data files from 3.6 to 7.0 directly: dump the data with
the old version (`mongodump`) and restore it into the new one
(`mongorestore`), or start with an empty database. Only proTES (and Flower,
now opt-in) are published, on `127.0.0.1`.
