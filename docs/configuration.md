# Configuration

The app is configured by
[`pro_tes/config.yaml`](https://github.com/elixir-cloud-aai/protes/blob/dev/pro_tes/config.yaml),
the base config, which documents its values. It is a
[FOCA](https://foca.readthedocs.io/) config: the sections `server`,
`security`, `db`, `api`, `log`, `jobs`, `service_info` and `exceptions` are
described in the [FOCA documentation](https://foca.readthedocs.io/en/latest/),
the app's own settings are in section `custom` (validated on startup by
[`pro_tes.config_models.CustomConfig`](reference.md#pro_tes.config_models.CustomConfig);
unknown keys, e.g., misspelled ones, are errors, so that the app and the
Celery worker don't start with settings they ignore).
To override some values, write them to a config overlay file and list it in
environment variable `FOCA_CONFIG_OVERLAY` (several files separated by `:`);
FOCA merges overlays into the config on startup (see the [FOCA deployment
guide](https://foca.readthedocs.io/en/latest/deployment/)). The Celery worker
reads the same config.

## Local overrides

Docker Compose mounts
[`config.dev.yaml`](https://github.com/elixir-cloud-aai/protes/blob/dev/config.dev.yaml),
an overlay for local development (see [Getting
started](getting-started.md#usage)), into the app and the Celery worker. To
override values locally without changing it, put them in
`config.local.yaml` and mount it in a `docker-compose.override.yaml` (both
are ignored by Git), for both services:

```yaml
services:
    protes:
        environment:
            FOCA_CONFIG_OVERLAY: /etc/protes/config.dev.yaml:/etc/protes/config.local.yaml
        volumes:
            - ./config.local.yaml:/etc/protes/config.local.yaml:ro
    protes-worker:
        environment:
            FOCA_CONFIG_OVERLAY: /etc/protes/config.dev.yaml:/etc/protes/config.local.yaml
        volumes:
            - ./config.local.yaml:/etc/protes/config.local.yaml:ro
```

## TES instances

Tasks are forwarded to the TES instances of the backend list,
`custom.tes.backends`, in order (a typed backend list of FOCA,
`foca.plugins.backends`). Each
entry is either a TES instance (`type: ga4gh-tes`), with its base URL
(`url`, without the API path `/ga4gh/tes/v1`; see [API paths](#api-paths) for
TES instances that serve it elsewhere) and how proTES authenticates
at it (`auth`: with its own access token, the default, with HTTP Basic
credentials from environment variables, with an API key from an environment
variable, or not at all; see [Credentials of TES
instances](access-control.md#credentials-of-tes-instances) and [API keys of
TES instances](access-control.md#api-keys-of-tes-instances)), or a
service registry, whose verified TES instances are used in its place (`type:
ga4gh-service-registry`, see [Discovery in a service
registry](#discovery-in-a-service-registry)). The base config lists none;
deployments set their own list, e.g.:

```yaml
custom:
  tes:
    backends:
      - type: ga4gh-tes
        url: https://tes.example.org
        # Labels and location, e.g., for routing
        labels: {region: eu-north}
        location: {latitude: 60.17, longitude: 24.94}
      - type: ga4gh-tes
        url: https://tes.example.com
        auth: none
      # A TES instance that serves the TES API at another path, e.g., TESP
      - type: ga4gh-tes
        url: https://tesp.example.org
        api_path: /v1
      # A TES instance that accepts API keys, not tokens, e.g., Poiesis: the
      # key comes from the variable `TES_POIESIS_API_KEY` (or the file of
      # `TES_POIESIS_API_KEY_FILE`), sent as `Authorization: Bearer <key>`
      - type: ga4gh-tes
        url: https://poiesis.example.net
        auth: api_key
        api_key:
          key_env: TES_POIESIS_API_KEY
    # Identity provider of proTES, for the TES instances with
    # `auth: client_credentials` (the default)
    client_credentials:
      issuer: https://login.example.org/oidc/
```

By default, all TES instances with `auth: client_credentials` get the same
access token of proTES; with `client_credentials.audience_parameter`
(`resource` or `audience`), each gets a token for its own audience: the
`audience` of its entry, or else its URL (see [Tokens per TES
instance](access-control.md#tokens-per-tes-instance)). Entries with the same
`audience` share a token, so give each TES instance an audience of its own
if they must not accept each other's tokens.

TES instances see proTES, not the user who submitted a task. Entries with
`identity_tags: true` (TES instances, or registries for the TES instances
they list; off by default) get the identity of the submitter of each task
as tags (`submitter.iss`, `submitter.sub`, `submitter.sub_source`,
`submitter.client_id`), for accounting and audit; the subject of a user is
personal data, see [User identity at TES
instances](access-control.md#user-identity-at-tes-instances).

URLs are normalized (e.g., lowercase host, without default port and trailing
slashes) and must use one of the schemes of the entry's `url_schemes`
(default: `https` only; add `http` for local tests only, as credentials are
sent unencrypted), without user info. Each entry has an identifier (`id`, by
default its normalized URL); entries with the same identifier are rejected,
and a URL listed twice is used once, at its first place. Clients may pin
tasks to an entry by its identifier (see
[Pinning tasks to a TES instance](plugins.md#pinning-tasks-to-a-tes-instance)).
`custom.tes.url_schemes` applies to the identity provider of
`custom.tes.client_credentials` only. The [plugins](plugins.md)
decide which of the TES instances are tried, and in which order (see
[Tasks](api.md#tasks)). The service info, which anyone can read, lists the
TES instances (`backends`: identifier, URL, source, group and labels of
each, without credentials; the group of discovered TES instances is the
identifier of their registry entry, by default its URL, so set `id` for
registries at internal URLs), unless you [hide them](#service-info). TES
instances at or below the public URL of proTES (`server.public_url`, if set;
the Helm chart sets it from `hostName`) are never used, so that proTES never
forwards tasks to itself: proTES refuses to start if a configured one is.

proTES reads at most `custom.tes.max_response_size` bytes of each response
of a TES instance (default: 10485760, i.e., 10 MiB; from 1 MiB to 256 MiB),
configured or discovered: a larger response fails, with an error in the logs
(`Response of TES backend larger than ...`), and the rest of it is not read
(error answers of configured TES instances, with statuses other than 2xx,
are cut off instead, as their status decides, and the bodies of redirects
that are followed are not read; compressed responses count with their
decompressed size). For discovered TES instances,
error answers over the limit fail too (FOCA's guarded HTTP client), so that
a refusal with a large body (e.g., the error page of a gateway) counts as an
unknown outcome.
This bounds the memory that each request takes, as a response is held in
memory while it is parsed, which takes about 7 times its size. A larger
response to a request to create a task counts as an unknown outcome, as the
TES instance got the request (see below), and so does one to a request to
cancel a task; one to a request for a task's state counts as a failed poll;
one with the logs of a finished task leaves the task without them (see
[Tasks](#tasks)); one with the service info of a discovered TES instance,
read for its API path, means that the API path is unknown, so that tasks go
to other TES instances (see [API paths](#api-paths)). Raise the limit, and the memory
of the app and of the Celery worker with it, for TES instances whose logs
proTES should store in full (`post_task.max_log_size`).

Requests to configured TES instances time out after `custom.tes.timeout`
seconds without data (default: 15), and after 5 seconds while connecting.
Requests to discovered TES instances must end within `custom.tes.timeout`
seconds as a whole (resolving, connecting, sending and reading), and
connecting within 10 seconds (FOCA's guarded HTTP client). proTES creates, gets
and cancels tasks with a single request each, to the API path of the URL
(`<url>/ga4gh/tes/v1`, see [API paths](#api-paths)), and never sends a request
to create or cancel a task again, so that no TES instance gets a task twice; these requests don't
follow redirects. It tries the next TES instance only if a TES instance
certainly did not accept the task: it was not reached (connection refused,
host not resolved, connection timed out, certificate not accepted), there
were no credentials for it, it answered with a status other than 2xx and
5xx (e.g., `400` or `401`, or a redirect, e.g., of an authentication
gateway or from `http` to `https`: configure the URL that the redirect
leads to), or with a server error that its entry lists as a refusal
(`refusal_statuses`, by default `[503]`: `503 Service Unavailable`, which
reverse proxies without a ready TES instance, maintenance pages and TES
instances that shed load answer; the attempt is recorded with the reason
`http_503`). If
it may have accepted the task, because the response timed out, the
connection was lost after the request was sent, or it answered with
another server error (e.g., `500`, `502` or `504`; gateways answer them
also when the TES instance behind them got the request), the task is not
sent to other TES instances, as it may run already: it fails with
`SYSTEM_ERROR` (see [Tasks](api.md#tasks)). `refusal_statuses` takes
server errors (`500` to `599`) only, each at most once, for TES instances
and registries (for the TES instances they list); set it to `[]` for a TES
instance behind a gateway that answers `503` also after it forwarded a
request, as such a task would otherwise also be sent to the next TES instance, and could run
twice: e.g., Envoy-based proxies (Istio and other service meshes, Contour,
Envoy Gateway) answer `503` when the TES instance resets the connection
after it got the request (e.g., a restarting pod). TES instances may also
answer `503` themselves after they created part of a task, e.g., an
implementation that answers `503` when the API of its cluster fails midway,
after it stored the task's volume or job: the task may then run there
too. Check what a `503` of each TES instance (and of every gateway in
front of it) means, and set `refusal_statuses: []` for those whose `503`
may mean that the task was created. Requests to cancel
tasks never count a server error as a refusal. For configured TES
instances, other failures of TLS handshakes (e.g., an `https` URL of a plain HTTP port) and of proxies count
as unknown outcomes too, so they stop the failover: check their URLs. For
discovered ones, failed handshakes mean that nothing was sent, so that the
next TES instance is tried. Set the
timeout long enough for slow TES instances, but keep the duration of a
request to create a task below the read timeout of a reverse proxy in front
of proTES (e.g., 60 seconds by default for ingress-nginx): clients that
retry requests that timed out may create tasks twice. Forwarding attempts
start within `plugins.defaults.forward_timeout` seconds (20 in the base
config; see [Plugins](plugins.md#how-a-task-is-processed)), but the last
attempt may still take up to the timeout to be answered, and getting the
state of the accepted task up to 5 seconds to connect and the timeout
again, so a request takes up to `forward_timeout + 2 * timeout + 5`
seconds (55 with the defaults), plus the time of the plugins (up to
`plugins.defaults.pipeline_timeout` before and the timeouts of the
`response` steps after forwarding; the default pipeline's plugin takes
almost none). Not included are: reads of service registries that are due
(`refresh_interval`), which the request that finds them due makes before
forwarding (up to twice the registry entry's `timeout` per registry);
getting an access token of proTES (up to `client_credentials.timeout` per
request to the identity provider); connecting to each address of a host
in turn (e.g., IPv6, then IPv4); TES instances that send their answers
slowly (the timeout counts time without data); and writes to the
database. Reading the API path of a discovered TES instance whose path
isn't cached takes up to 5 seconds of the time left to forward (see [API
paths](#api-paths)). Raise the
proxy's timeout, or lower these settings together.

The shorter `forward_timeout`, the fewer TES instances are tried when some
are unreachable: with the defaults, about 4 configured TES instances that
don't answer while connecting (up to 5 seconds each), or 2 discovered ones
(up to 10 seconds each), use up the 20 seconds, and the task fails with
`503` without trying the next ones. Reading the service info of a TES
instance for its version (see [TES versions](#tes-versions)) takes up to 5 more
seconds if the instance can't be reached (and as long again if it accepts the
connection, but doesn't answer), at most once a minute per process, so
the first requests after that get to about half as many instances; for a
discovered TES instance whose API path isn't cached, reading the path takes
up to 5 seconds more. Order
`custom.tes.backends` so that
reliable TES instances come first, or raise `forward_timeout` (and the
proxy's timeout) for long lists of unreliable TES instances.

Requests in flight when an instance of proTES stops are cut off after
Gunicorn's graceful timeout (20 seconds in the chart).

### API paths

proTES appends the API path of the TES specification, `/ga4gh/tes/v1`, to the
URL of a TES instance. TES instances that serve the TES API elsewhere set
`api_path` in their entry (`/` if they serve it at the URL itself). It must be
an absolute path of unreserved characters, without segments `.` or `..`, and
applies to all requests to the TES instance. For configured TES instances, a
path in `url` is no alternative, as the default API path is appended to it
(discovered ones are different, see below).

[TESP](https://github.com/CESNET/tesp-api) (TESP-API with Pulsar) serves the
TES API at `/v1` only, so a configured TESP needs `api_path: /v1`, unless a
proxy in front of it rewrites the default path; one listed in a service
registry with its path (e.g., `https://tesp.example.org/v1`) is found there.
proTES also ignores the fields that TESP adds to tasks (see [TES versions](tes-versions.md#fields-that-tes-instances-add)).

Plugins always see the path of the API of proTES (`/ga4gh/tes/v1/tasks` in
outbound requests, which they can't change): proTES applies `api_path` when it
sends the request, and [task provenance](operations.md#task-provenance) doesn't
show it.

Service registries list the URL of each TES instance, not its API path, so
proTES takes the URL that the registry lists as the base of the TES API of
a discovered TES instance: if `GET <url>/service-info` answers with the
service info of a TES service (`type.group` `org.ga4gh`, `type.artifact`
`tes`), the TES API is at the URL itself (e.g., TESP listed as
`https://tesp.example.org/v1`). If the answer settles that no TES service
info is there (`404` or `410`, or the service info of another service),
proTES appends the default API path. FOCA removes the default API path from
the URLs that registries list, so for a TES instance listed as
`https://tes.example.org/ga4gh/tes/v1`, proTES first tries
`https://tes.example.org/service-info`, then uses the default path.

The service info is read as for [TES versions](#tes-versions): without
credentials unless `custom.tes.probe_with_token` is set, within 5 seconds,
and the path is cached per process for `custom.tes.version_cache_ttl`
seconds. A TES instance that refuses anonymous reads at its URL (`401` or
`403`) gets the default path, with a hint in the logs, and is asked again
after 60 seconds. Other answers (e.g., redirects, `429`, server errors, or
JSON that isn't a service info) and failed requests leave the path unknown.
While a refusal or an unknown answer follows a path that was settled
before (by a TES service info, `404` or `410`, or another service info),
proTES keeps that path, and asks again every 60 seconds; a default path
taken after a refusal is not kept this way. Otherwise, while the path is
unknown, proTES sends no request to the TES instance, and caches nothing,
so that tasks
go to other TES instances, and tracking tries again with its next poll (a
request to a wrong path could make a task count as gone). The version of a
discovered TES instance is then read below the path found, so its first
read takes two requests. A URL that is also listed as an entry of its own
uses the settings of that entry, including its `api_path`.

### TES versions

proTES serves TES 1.1, and relays tasks to TES instances of TES 1.0 and 1.1
(see [TES versions](tes-versions.md)). It needs to know which one each TES
instance implements: the label `tes.version` of its entry (`"1.0"` or `"1.1"`;
other versions make the app refuse to start) wins; otherwise, proTES reads
`GET <url>/ga4gh/tes/v1/service-info` (or below its `api_path`, or that
found for a discovered TES instance; see [API paths](#api-paths)), without
credentials (see below), with timeouts of 5 seconds (to connect and to
answer), and caches the result per process for
`custom.tes.version_cache_ttl` seconds (default: 3600; failures for 60
seconds). It reads `type.version` leniently (e.g., `TES`, `1.0`, `v1.1.0`), if
`type.group` is `org.ga4gh` and `type.artifact` is `tes`. A TES instance that
reports no version that proTES supports, or never answered, counts as TES 1.0
(with a warning in the logs); one that stops answering keeps the version read
before.

The service info is read when a task needs the version: for the TES instance
that a task goes to, and, for the first task with fields that TES 1.0 can't
express, from all TES instances of the list without a label, also from those
that the task doesn't go to. The service info is public in the TES
specification, so proTES reads it anonymously by default
(`custom.tes.probe_with_token: false`): TES instances that tasks don't go to
don't get proTES' access token, and an outage of the identity provider
doesn't make TES instances of TES 1.1 count as TES 1.0. A TES instance that
refuses anonymous reads (`401` or `403`, logged with a hint) counts as TES
1.0: set its label `tes.version` (preferred), or set
`custom.tes.probe_with_token: true`, so that proTES reads service infos with
the credentials of each TES instance (its access token, or Basic
credentials). With it, every TES instance without a label gets proTES' token
when such a task arrives, also those that the task isn't routed to (e.g.,
all verified TES instances of a registry; see [Credentials of TES
instances](access-control.md#credentials-of-tes-instances)), and failing to
get a token makes those whose version wasn't read before count as TES 1.0
until the next read.

**Set the label for Funnel before 0.12.3:** Funnel implements TES 1.1, and
version 0.12.3 reports it (type `org.ga4gh`, `tes`, `1.1.0`), but version
0.11.14 reports an empty `type.version` (`""`), so it would count as TES 1.0:

```yaml
custom:
  tes:
    backends:
      - type: ga4gh-tes
        url: https://funnel.example.org
        auth: none
        labels:
          tes.version: "1.1"
```

The label of a registry entry applies to all TES instances that it discovers.
To tell the versions in a registry apart, use one entry per version, with its
`versions` and label (`versions: ["1.1"]` and `tes.version: "1.1"`).

### Notes on TES implementations

What was seen when running these versions through proTES; other versions may
behave differently. CI runs tasks on real instances of Funnel 0.12.3 and
TESP-API 0.2.0 with Pulsar, and of TESK with tesk-api 1.1.0 (see
[Testing](development.md)). A deployment on Rahti, CSC's OpenShift, was not
tested; [Testing a deployment](development.md#testing-a-deployment) has the
checks to run on one.

[TESP-API](https://github.com/CESNET/tesp-api) 0.2.0:

- It serves the TES API at `/v1`, so set `api_path: /v1`, unless a proxy in
  front of it rewrites the path (see [API paths](#api-paths)).
- It reports TES 1.0.0, so don't set the label `tes.version` to `"1.1"`. A task
  with fields of TES 1.1 only gets `400 Bad Request` if no allowed TES instance
  implements TES 1.1, e.g., if TESP-API is the only one.
- With Pulsar 0.15 or later, it was seen returning empty stdout and stderr;
  Pulsar 0.14.16 works.
- It reports a task as `CANCELED` while its container kept running for minutes;
  check on the Pulsar side whether it has stopped.
- It writes one executor log for all executors of a task.

[Funnel](https://github.com/calypr/funnel) 0.12.3:

- It was seen reporting TES 1.1.0 in its service info, so it needs no label
  `tes.version` (see [TES versions](#tes-versions)); CI runs it both with and
  without the label (see [Testing](development.md)).
- With `ignore_error: true` on an executor that fails, it runs the next
  executors and ends the task in `COMPLETE`.
- It drops keys of `backend_parameters` that it doesn't list in its service
  info (`tesResources_backend_parameters`) from tasks with
  `backend_parameters_strict: false`, as TES 1.1 allows; clients still get the
  task back from proTES as they sent it.

Funnel 0.11.14, tested with proTES 0.5.0 and 0.6.0:

- It reports an empty `type.version`, so set the label `tes.version: "1.1"`.
- The executor log of a canceled task shows `exit_code: 0`.
- With `ignore_error: true` on an executor that fails, it runs the next
  executors, but ends the task in `EXECUTOR_ERROR`, not `COMPLETE`. Upgrade
  to 0.12.3 or later for such tasks.

[TESK](https://github.com/elixir-cloud-aai/TESK) with tesk-api 1.1.0, the
taskmaster and filer v0.10.6, on Kubernetes 1.36:

- With the default of its chart, the taskmaster v0.10.2, all tasks end in
  `SYSTEM_ERROR` on Kubernetes 1.31 or later (system log: `Cancelling taskmaster:
  Got status Error`). Set `tesk.taskmaster_image_version` and
  `tesk.taskmaster_filer_image_version` to v0.10.6, or later, in the chart's
  values.
- It reports TES 1.0, so don't set the label `tes.version` to `"1.1"`. It rejects
  fields it doesn't know with `400 Bad Request`, which proTES avoids by adapting
  tasks (see [TES versions](tes-versions.md)).
- An executor's log has both streams in `stdout`, and no `stderr`.
- It refuses to cancel a task that has finished, with `400 Bad Request`; proTES
  answers such cancels with `200 OK`, and leaves the task as it is.
- A task canceled before its taskmaster's pod runs is reported as `CANCELED`,
  but keeps running: its executor runs to its end, using its resources. A task
  canceled later stops. Neither proTES nor clients can tell from the state.
  tesk-api 1.2.0 and later stop such tasks, too.
- Tasks with inputs, outputs or volumes need a default storage class, or the
  chart's value `storageClass`.

TESK with tesk-api 2.0.0 (the default of TESK's chart from 0.4.0 on), as its
[API docs](https://github.com/elixir-cloud-aai/tesk-api/blob/v2.0.0/docs/api.md)
and [upgrade
notes](https://github.com/elixir-cloud-aai/tesk-api/blob/v2.0.0/docs/upgrading.md#to-200)
describe it; CI doesn't run it yet:

- It reports TES 1.1.0, so it needs no label `tes.version`, and `"1.1"` is
  right for it. `ignore_error: true` needs a taskmaster of
  [tesk-core](https://github.com/elixir-cloud-aai/tesk-core) >= 0.12.0
  (the default of the chart 0.4.0), and outputs with wildcards and
  `path_prefix` a filer of that release, too: with an older taskmaster, such
  tasks end in `SYSTEM_ERROR`, or their matches aren't uploaded. Set the label
  `tes.version: "1.0"` for such a TESK, so that proTES sends these tasks to
  other TES instances, or rejects them (see [TES versions](tes-versions.md)).
- It accepts the fields of TES 1.1, but still rejects other fields it doesn't
  know with `400 Bad Request`. It also rejects `backend_parameters_strict:
  true` with `backend_parameters` (it supports none), with `400 Bad Request`;
  proTES then tries the next TES instance (see [TES
  versions](tes-versions.md)). Other `backend_parameters` it ignores, and lists
  their keys in the task's system logs.
- An executor's log has both streams in `stdout`, and no `stderr`, and no
  `exit_code` until the executor's container has ended.
- A canceled task is `CANCELING` while pods of its taskmaster, executors or
  outputs filer still run, and `CANCELED` once they have ended; a task
  canceled before its taskmaster's pod runs is stopped, too. It refuses to
  cancel a task that has finished, with `400 Bad Request`; proTES answers such
  cancels with `200 OK`, and leaves the task as it is.
- A task whose failed executors Kubernetes all disrupted (e.g., preempted or
  evicted) is `PREEMPTED`.
- Tasks with inputs, outputs or volumes need a default storage class, or the
  chart's value `storageClass`.

[Poiesis](https://github.com/JaeAeich/poiesis), as its [docs on API
keys](https://poiesis.jaeaeich.com/docs/concepts/api-keys.html) describe it;
CI doesn't run it yet:

- It accepts no client-credentials tokens of proTES (it requires an
  entitlement claim that they don't carry), but API keys: set `auth:
  api_key` with the default header, as it takes keys as `Authorization:
  Bearer <key>` (see [API keys of TES
  instances](access-control.md#api-keys-of-tes-instances)).
- Tasks created with a key belong to the user who minted it, so all tasks
  of proTES there belong to that account.
- Keys expire; rotate them in time.

In general, if no selected TES instance accepts a task, clients get a generic
`503 Service Unavailable`, without the reason of the refusal.

### Discovery in a service registry

proTES can also take TES instances from service registries implementing the
[GA4GH Service Registry
API](https://github.com/ga4gh-discovery/ga4gh-service-registry) with a list
of verified services, such as the [Cloud
Registry](https://github.com/elixir-cloud-aai/cloud-registry)
(`GET /verifications`), so that new TES instances are used once they are
registered and verified, without config change. Each registry is an entry
of `custom.tes.backends` (`type: ga4gh-service-registry`), whose TES
instances take its place in the list; there is no default registry. With
registries, proTES needs its public URL (`server.public_url`, e.g.,
`https://tes.example.org/`; the Helm chart sets it from `hostName` or
`publicUrl`), and refuses to start without it: TES instances at or below it
are never used, so that proTES never forwards tasks to itself:

```yaml
server:
  public_url: https://protes.example.org/
custom:
  tes:
    backends:
      - type: ga4gh-tes
        url: https://tes.example.org
      - type: ga4gh-service-registry
        # Identifier, e.g., in the service info (`group` of its TES
        # instances); by default, the normalized URL
        id: cloud-registry
        url: https://registry.example.org/ga4gh/registry/v1
        # Seconds between reads of the registry
        refresh_interval: 300
        # Seconds that the last good list is used while the registry can't
        # be read; at least `refresh_interval`
        max_stale: 3600
        # Timeout of each request to the registry, in seconds
        timeout: 10
        # Accepted TES versions, as prefixes (`1.1` accepts `1.1.0`)
        versions: ["1.0", "1.1"]
        # Accepted environments of services (`environment`); any if empty
        environments: [prod]
        # How proTES authenticates at discovered TES instances:
        # `client_credentials` (the default) or `none`
        auth: client_credentials
        # For local setups only: TES instances at private addresses (their
        # URLs must still be `https`)
        allow_private_addresses: false
        # For a registry at a private address, e.g., in the same cluster
        registry_allow_private_addresses: false
        # Labels of the discovered TES instances, e.g., for routing
        labels: {source: cloud-registry}
    client_credentials:
      issuer: https://login.example.org/oidc/
```

Anyone who can register services in the registry could point an entry at a
malicious or internal endpoint, which would receive tasks, their input
locations and proTES' access token. So the registry, set by the deployment,
is the trust anchor, and a registered service is only used if all of the
following hold:

- the registry lists it as verified by an admin, with its current
  identifier, URL and API type (`type.group`, `type.artifact`, and the
  version offered);
- it is a TES service (`org.ga4gh` `tes`) of one of the `versions`, and, if
  `environments` is set, of one of the `environments`;
- its URL is a valid `https` URL without user info (`url_schemes` of the
  entry applies to the registry only); the URL is normalized, and the API
  path `/ga4gh/tes/v1`, which registries list as part of the URL, is
  removed (proTES then finds the API path of the TES instance at that URL;
  see [API paths](#api-paths));
- its host has public addresses only: hosts with private, loopback,
  link-local or other special-purpose addresses (e.g., `10.0.0.1`,
  `localhost`, `169.254.169.254`) are rejected, unless
  `allow_private_addresses` is set. Hosts are checked on discovery, and
  the address of each connection to the TES instance is checked again
  (FOCA's guarded HTTP client), so that hosts whose addresses change after
  the check (DNS rebinding) can't lead requests, and proTES's credentials,
  to such addresses. Requests to discovered TES instances don't follow
  redirects, and their responses are limited as those of configured TES
  instances are (`custom.tes.max_response_size`).

The registry is read without access token (its reads are public), over a
URL with a scheme of the entry's `url_schemes`, at public addresses (unless
`registry_allow_private_addresses`, e.g., for a registry in the same
cluster); redirects are not followed. Each process (each Gunicorn worker and
Celery worker) reads it every `refresh_interval` seconds, and keeps the
last good list while the registry is unreachable or returns invalid
responses, for `max_stale` seconds at most, retrying after 30 seconds at
most; then, and before the first good read, the registry yields no TES
instances. TES instances whose hosts can't be resolved for the time being
are kept for one more read. A process that doesn't know the TES instance
of a task (e.g., the Celery worker, for a TES instance that the app's
process discovered first) reads the registries again, at most every 10
seconds; polls of a task whose TES instance is unknown fail like other
polls, so its tracking goes on (see `post_task.polling` in
[Tasks](#tasks)). A service whose verification is removed is no longer
used once the registry has been read again. Changes of the list and
rejected verified services are logged. TES instances listed in
`custom.tes.backends` themselves keep their settings, also where a
registry lists them, too; a TES instance listed by several registries is
used once, at its first place. Discovered TES instances get the
credentials of the registry entry's `auth` (see [Credentials of TES
instances](access-control.md#credentials-of-tes-instances)); tasks of a TES
instance that is no longer discovered can't be tracked or canceled (their
state becomes `UNKNOWN` until it is discovered again).

## Plugins

The top-level section `plugins` sets which installed plugins are available
(`available`) and the pipeline of steps that process each new task
(`pipeline`): by default, random order, with the routing plugin that the
image contains (no third-party location lookups). Distance routing, which
looks up the hosts of inputs in a GeoIP database (the plugin's default) or,
with `provider: dbip`, at DB-IP and Nominatim, is an opt-in; see
[Plugins](plugins.md#pipelines). So is the data placement plugin
(`tes.data.placement`: a logical work dir and a location index, kept in
the plugin store), whose `budget_window` must not exceed the store's
`max_ttl` for it; see [Data placement](plugins.md#data-placement-opt-in).
The energy label plugin (`tes.metrics.energy-label`: grades of the requested
energy and emissions of finished tasks, for their owners) is an opt-in, too:
it needs accounting with estimates and the key secret of the plugin store,
but no pipeline step; see [Energy labels](plugins.md#energy-labels-opt-in).
Two more opt-ins add executors to tasks and are offered as presets:
`tes.metrics.usage` (what tasks really use, see [Measured
usage](plugins.md#measured-usage-opt-in)) and `tes.cache.tasks` (counts repeated
tasks, see [Counting repeated tasks](plugins.md#counting-repeated-tasks-opt-in)).
The former `custom.middlewares` is refused: the app stops with a hint to
`plugins` (see [Upgrading](upgrading.md#plugins)).

The provenance of each task's pipeline run is stored with the task (see
[Task provenance](operations.md#task-provenance)). Records of failed runs
(e.g., tasks rejected by a plugin, which leave no task) are stored only
with `plugins.provenance.record_failed: true`, for 30 days; headers whose
values must not be guessable from the hashes of changes (e.g., API keys
that plugins add for TES instances) belong in
`plugins.provenance.secret_headers`:

```yaml
plugins:
  provenance:
    record_failed: true
    secret_headers: [X-Api-Key]
```

Plugins keep their data in FOCA's key-value store (see [Plugin
store](operations.md#plugin-store)), in the database of the tasks. Its
settings apply to all plugins (`plugins.defaults.store`), or to one plugin
(`plugins.available.<id>.store`, replacing the defaults key by key):
whether the plugin keeps its entries in the database (`enabled`, by
default `true`; with `false`, each process keeps them in memory, so
counters and caches hold per process only), the maximum size of values
(`max_entry_size`, bytes of compact JSON, by default 4096), the maximum
size of all entries of a namespace (shared by the plugins of one
distribution; `max_namespace_size`, in bytes, by default 16 MiB; writes
beyond it raise FOCA's `StoreFullError`), and the maximum time to live of
entries (`max_ttl`, in seconds, by default 30 days, at most 10 years); set
the same `enabled` for all plugins of a distribution, which share their
entries. For example:

```yaml
plugins:
  defaults:
    store:
      max_ttl: 86400
  available:
    tes.routing.distance:
      store:
        enabled: false
```

Host name lookups of FOCA's guarded HTTP client (requests of plugins, reads
of registries and requests to discovered TES instances) share one limit per
process (`plugins.defaults.http`, FOCA 0.24): at most `resolve_threads`
lookups at the same time (by default 64); a request that needs another one
while DNS is slow fails at once (FOCA's `ResolverBusy`) instead of waiting,
and a warning naming `resolve_threads` is logged. `resolve_failure_ttl`
(in seconds, by default 0, i.e., off) remembers failed lookups for that
long. For example:

```yaml
plugins:
  defaults:
    http:
      resolve_threads: 128
```

A plugin can ask in its `forward` hook (`ctx.retry_on_refusal()`) that a
task that the TES instance refuses is sent to the same instance once more,
without the plugin's change (`ctx.refusal_retry` is then `True`). This
happens only for the reason codes in
`plugins.defaults.refusal_retry_reasons` (FOCA 0.25), by default the
refusals of the request's content; `[]` turns such retries off. The retry
counts as a forwarding attempt within `forward_timeout`:

```yaml
plugins:
  defaults:
    refusal_retry_reasons: [http_400, http_413, http_422]
```

Plugins that define the hook `on_task_finished` are told when tasks finish
at their TES instances (see [Finished tasks](plugins.md#finished-tasks)).
The Celery worker calls them in turn, each for at most
`custom.task_events.timeout` seconds (more than 0, at most 60; 5 by
default), so a finished task may take this long times the number of such
plugins before its poll ends; calls that time out or fail are logged. With
accounting on, a hook may answer with a note for the task's owner, a JSON
object of at most `max_note_size` bytes as compact JSON (2 to 65536; 2048
by default), which proTES keeps in the task's usage record and serves only
to the owner (`plugin_notes` of `GET /tasks/{id}/usage`; see [Notes for
the owner](plugins.md#notes-for-the-owner)); larger or invalid answers are
logged, without their content, and dropped:

```yaml
custom:
  task_events:
    timeout: 2
    max_note_size: 4096
```

A plugin with this hook or `on_stage_finished` (below) that declares stored
data (`data_stored`) keeps
data of all users' tasks: proTES then refuses to start without the key
secret of the plugin store (`plugins.defaults.store.key_secret` or
`FOCA_PLUGINS_STORE_KEY_SECRET`), unless that plugin's store is turned off
(see [Data of several users](plugins.md#data-of-several-users)).

Plugins that define the hook `on_stage_finished` see each finished stage of
a task before anything of it is stored, and may start another stage at the
same TES instance (see [Finished stages](plugins.md#finished-stages)).
`custom.task_stages` sets the most stages of one task, the first one
included (`max_stages`, 1 to 10; 2 by default), and how long each call may
take (`timeout`, more than 0, at most 60 seconds; 5 by default). Only tasks
created while such a plugin is configured have stages; the settings are
ignored otherwise. With `max_stages: 1`, tasks accepted meanwhile never get
a further stage, also if you raise the setting later:

```yaml
custom:
  task_stages:
    max_stages: 2
    timeout: 2
```

## Tasks

`custom.controllers` sets how tasks are created and listed:

- `post_task.db.insert_attempts`: how often proTES tries to store a new task
  with a newly generated identifier if the identifier exists already;
- `post_task.task_id`: the characters (`charset`) and the length (`length`)
  of task identifiers;
- `post_task.polling`: how the Celery workers track a forwarded task: they
  poll the TES instance for the task's state every `wait` seconds (default
  3) until the task has finished. After `attempts` consecutive failed polls
  (default 100; a successful poll resets the count), the task's state is
  `UNKNOWN`, and the polls back off, doubling the interval up to `max_wait`
  seconds (default 600), until the TES instance answers again: failed polls
  never make a task fail, as it may still be running (see [Task
  tracking](operations.md#task-tracking)). `wait` and `max_wait` must be
  below 1800 seconds, RabbitMQ's default acknowledgement timeout
  (`consumer_timeout`), as polls are acknowledged when they run, and workers
  hold scheduled polls until they are due where RabbitMQ doesn't delay them
  (see [Task tracking](operations.md#task-tracking)).
  `max_cancel_time` (default 3600, at most 31536000, i.e., a year) is the
  number of seconds after a cancel at which a task still being canceled
  (`CANCELING`: its TES instance reported neither a final state nor that it
  no longer has the task) is set to `SYSTEM_ERROR`, no longer tracked, and
  logged with a warning, e.g., if its TES instance was decommissioned or keeps
  failing; the task may still run there. The next poll after that time ends
  it, so with failing polls, up to `max_wait` seconds later.
  `max_gone_time` (default 3600, at most 31536000) is the number of seconds
  after which an unfinished task that its TES instance keeps answering it no
  longer has (`404 Not Found` or `410 Gone` for every poll since the first
  such answer; any other answer, also another error, starts the time again)
  is set to `SYSTEM_ERROR`, with a system log saying why, no longer tracked,
  and logged with a warning, e.g., if the TES instance lost the task or
  deleted it; the next poll after that time ends it, so up to `max_wait`
  seconds later (tasks being canceled are `CANCELED` at the first such
  answer instead).
  `max_queued_time` and `max_initializing_time` (default 3600 each, at most
  31536000; `0` turns a limit off) are the numbers of seconds for which the
  TES instance may report a task as `QUEUED` or `INITIALIZING` in a row
  (counted from the first poll that reports the state; another state starts
  the time again, as does an answer after `attempts` consecutive failed
  polls, so that tasks don't fail all at once after an outage; fewer failed
  polls in between don't). Then, e.g., if the TES instance accepted the task
  but stalled, the next poll cancels the task at the TES instance; if the
  TES instance accepted the cancel, the task is set to `SYSTEM_ERROR`, gets a
  system log naming the state, the setting and the TES instance, its
  tracking ends, and a warning is logged (`no longer tracked`). If the cancel
  failed (logged as `Task not canceled at its backend`), and the TES
  instance doesn't report the task as canceled, the task may still run: it
  is `CANCELING`, and tracked on until the TES instance reports a
  final state or `max_cancel_time` passes, and the cancel is sent again at
  most every `max_wait` seconds; a task that the TES instance reports in
  another state after the cancel (e.g., `RUNNING`) is `CANCELING` too if the
  TES instance accepted the cancel, and tracked on as before if not (see
  [Task tracking](operations.md#task-tracking)). Tasks being
  canceled are left to `max_cancel_time`. TES instances may report tasks as
  `INITIALIZING` while they download their inputs (e.g., TESK), and as
  `QUEUED` while they wait for resources (e.g., in the queue of an HPC
  cluster, or within a namespace quota; TESK also between two executors, so
  a task may go from `RUNNING` back to `QUEUED`): raise the limits (or turn
  them off) where tasks may take longer. The limits apply to all TES
  instances;
- `post_task.url_credentials`: what happens to tasks with credentials in the
  URLs of their inputs or outputs (`https://user:password@host/...`): they
  are rejected with `400 Bad Request` (`reject`, the default), or the
  credentials are removed (`strip`); credentials are never stored or
  forwarded, and those that plugins add are always removed;
- `post_task.on_behalf_of_header`: the header in which service clients
  allowed to act for users (`on_behalf_of`) name the user that a task is for,
  e.g., `X-On-Behalf-Of` (default: none, off; names with `_` are refused, as
  many proxies drop such headers); for accounting, audit and plugins
  (as `Principal.acting_for`), and the client's routing choices then need
  the named user's grants too; the client stays the owner (see
  [Acting for users](access-control.md#acting-for-users));
- `post_task.max_inline_content`: the maximum size of the inline content
  of each input of a task (`inputs[].content`), in bytes of UTF-8 (default
  131072, i.e., 128 KiB, the minimum that the TES specification recommends
  per input; all contents together are limited by the [request size
  limit](#request-size-limit)); tasks with larger contents are rejected
  with `413 Content Too Large`, also if plugins added the contents. With
  `tes.cache.tasks`, don't set it below the plugin's `max_task_bytes` (by
  default the same), or tasks can be refused because of the plugin's step;
- `post_task.max_log_size`: the maximum size of the logs of a TES instance
  that are stored per task, i.e., of the standard output and error of executors
  and the system logs together (not of the system logs that proTES adds
  itself, for example why it ended a task), in bytes of UTF-8 (default 1048576, i.e., 1 MiB;
  at most 8 MiB, as documents in MongoDB have at most 16 MB, with the task as
  received and as forwarded). Small logs are kept; what they leave is shared
  among the longer ones, which keep their end, where errors usually are. proTES
  gets them once when a task has finished (`GET /tasks/{id}?view=FULL` at the TES
  instance), and holds them in memory in the Celery worker meanwhile: a task
  whose response is larger than `custom.tes.max_response_size` (10 MiB by
  default), or takes longer than `custom.tes.timeout` as a whole, stays without
  them, with an error in the logs. A response takes a worker process about 7
  times its size, so that two of 64 MiB at once would exceed the 512 MiB of the
  [Helm chart](deployment.md)'s worker: raise its memory with the limit (if a
  worker process runs out of memory, the broker delivers the poll again, and
  proTES finishes the task without its logs). If a task would still exceed the
  limit of MongoDB (e.g., with very many short logs), proTES stores it without
  these logs, or if need be also without the executors' logs and the outputs, and
  logs an error. Their owners can read them in the view `FULL`, so
  TES instances should keep secrets out of them. Before it stores them,
  proTES removes the query and user info of HTTP(S) URLs (for example, the
  signatures of presigned URLs) from the URLs of the outputs
  (`logs[].outputs[].url`, also of the files of directory outputs) and from
  the system logs (queries as `?<redacted>`); other URLs (for example,
  `s3://` ones, whose object keys may contain `?`) lose only their user
  info (in system logs, only user info with a password, as in
  `docker://image@sha256:...` it names no user). Plugins see the logs of finished stages in the same way. The
  standard output and error of executors are stored as the TES instance
  serves them. With `0`, proTES neither gets nor stores them;
- `post_task.max_create_time`: the number of seconds (default 3600, at
  most 31536000, i.e., a year) after which tasks that are still being
  created, i.e., in state `UNKNOWN` without identifier at a TES instance
  (e.g., because proTES stopped while forwarding them, as in a rolling
  upgrade), are set to `SYSTEM_ERROR` by the Celery workers (see [Task
  tracking](operations.md#task-tracking)).
  It must be longer than creating a task may take: the plugins, the
  requests to MongoDB, the connect timeout (currently 5 seconds) of each TES
  instance that is tried, the token requests
  (`client_credentials.timeout`), and `tes.timeout`, for the TES instance
  that accepts the task;
- `list_tasks.default_page_size`: the number of tasks per page of
  `GET /tasks` if the request sets no `page_size` (default 256, as in the
  TES specification);
- `list_tasks.max_page_size`: the maximum number of tasks per page; larger
  `page_size`s are reduced to it (default and upper limit 2047: the TES
  specification requires fewer than 2048);
- `list_tasks.max_page_size_full`: the maximum number of tasks per page of
  the view `FULL` (default 64; 6 in the [Helm chart](deployment.md), with its
  memory limit of 256 MiB), whose tasks may be large (e.g., with inline
  contents of inputs and logs); larger `page_size`s, and the default page
  size, are reduced to it. It limits the number of tasks, not the size of
  a page (that is `max_page_bytes_full`): a task may be as large as the
  [request size limit](#request-size-limit) (1 MiB by default), plus its logs
  (`post_task.max_log_size`, 1 MiB by default), so a page of the view `FULL`
  may be about `max_page_size_full` times that size (128 MiB with the app's
  defaults). A Gunicorn worker holds about 3 times the size of a page in
  memory while serving it, as the documents, their JSON and the encoded body
  exist at the same time, for each request that it serves at once (one per
  thread). Set it and the memory limit together: about 36 MiB per request with
  6, and about 384 MiB with 64, on top of about 90 MiB of the app; more if logs
  hold text that JSON escapes (up to 6 times its size, e.g., control
  characters), but never much more than `max_page_bytes_full` allows;
- `list_tasks.max_page_bytes_full`: the maximum size of the tasks of a page
  of the view `FULL`, in bytes of the response body (indented JSON; default
  10485760, i.e., 10 MiB; 4 MiB in the [Helm chart](deployment.md)),
  whatever their number: a page ends before the task
  that would exceed it, and its `next_page_token` continues with that task.
  A page always has at least one task, which may be larger (up to the size
  of a stored task). It bounds the response, not the memory: a request of a
  page of the view `FULL` takes about 3 times this size in memory, plus one
  task (about 30 MiB by default), for tasks with large texts (e.g., logs,
  also with text that JSON escapes), and up to about 7 times for tasks with
  many small fields (e.g., thousands of inputs or tags); lower it with the
  memory limit;
- `post_task.limits`: limits of the tasks per user, off by default (see [Task
  limits](#task-limits));
- `post_task.single_attempt`: service clients whose tasks go to one TES
  instance per request, without failover, off by default (see [One TES
  instance per request](#one-tes-instance-per-request)).

### Task limits

Deployments can limit the number of tasks of each user, so that a single user
can't occupy the TES instances, the Celery workers or the database. All limits
are off by default (`null`), as many deployments must keep all tasks, e.g., for
accounting and audits:

```yaml
custom:
  controllers:
    post_task:
      limits:
        max_unfinished: 100
        max_stored: 10000
        exempt_roles: [admin]
```

- `max_unfinished`: the maximum number of unfinished tasks per user, i.e., in
  any state but `COMPLETE`, `CANCELED`, `EXECUTOR_ERROR`, `SYSTEM_ERROR` and
  `PREEMPTED` (also `UNKNOWN`, e.g., tasks being created, and `CANCELING`);
- `max_stored`: the maximum number of stored tasks per user, finished or not.
  Users can't delete tasks: unless finished tasks are deleted (by an operator,
  see [Task owners](operations.md#task-owners)), a user who reaches it can't
  create tasks any more, so set it well above the number of tasks a user
  creates over the time that tasks are kept;
- `exempt_roles`: roles whose users are not limited (default: none), e.g.,
  `admin` for admins who also have the role `user` (see [Access
  control](access-control.md)). The roles are those that access control
  applies to the request: opt-in roles (`access_control.opt_in_roles`) count
  only if the request activates them.

A new task of a user who has as many tasks as a limit allows is rejected with
`429 Too Many Requests`, before the plugins run; its problem details name the
limit (`detail`, e.g., ``Limit of unfinished tasks per user reached: at most
100 (`max_unfinished`)``), and it is neither stored nor forwarded. Tasks count
for their owner (`user_id`); tasks of earlier versions without owner don't
count. The limits are soft: proTES counts the tasks of the user, then stores
the new one, so concurrent requests of the same user can each pass the check
and exceed a limit by up to one task per concurrent request. Each check counts
the tasks of the user up to the limit, using the index on owner and state of
the tasks (`db` in `config.yaml`).

### One TES instance per request

proTES relays a new task to the TES instances of its route in turn, until
one accepts it, so every TES instance that refuses the task gets it too,
with every URL in it. Some clients put bearer URLs into their tasks (for
example, capability URLs of a storage gateway that are valid only for the
client's current attempt) and retry refused tasks themselves, with new URLs.
For such [service clients](access-control.md#service-clients), each attempt
at a TES instance has to be an attempt of the client. Operators list them,
by the issuer and client ID of their service tokens; off by default (no
clients):

```yaml
custom:
  controllers:
    post_task:
      single_attempt:
        clients:
          - issuer: https://login.example.org/oidc/
            client_id: my-engine
        task_tag: my_engine_task_id
```

- `clients`: the service clients whose tasks go to the first TES instance
  of the route only (after the `route` phase and the client's choice of TES
  instances). If it refuses the task, the request fails with `503 Service
  Unavailable`, as when no TES instance accepted a task, the task isn't
  kept, and no other TES instance sees it: the task waits for the client's
  next retry. Only the clients' service tokens
  count: tasks of users, also with tokens that the identity provider issued
  to a listed client, and of other clients keep the failover. A TES
  instance whose answer leaves open whether it accepted the task (for
  example, a timeout) fails the request with `502`, as for all tasks. Each
  entry must be a service client of `security.auth.service_clients` with
  the same issuer, else proTES refuses to start (an entry that matched no
  token would turn the setting off without anyone noticing); the listed
  clients are logged on startup;
- `task_tag`: the tag of the clients' tasks that names the same task across
  their retries (for example, the client's own task identifier; default:
  none). On a retry of a task with the same client and the same value of
  the tag, proTES leaves out the TES instances that did not accept the task
  before (also those it could not send the task to, for example, as a
  plugin of the `forward` phase failed or their credentials are missing),
  so that a fixed order of the route (for example, by distance) doesn't send
  every retry to the same refusing TES instance. A TES instance that accepts
  the task clears its record; when the record would leave no TES instance,
  it is cleared and the route is tried from the top again, so that every
  retry tries at least one TES instance, and one that recovered, or the only
  one a task is pinned to (`gateway.backends`), is tried again. Without the
  setting, or for tasks without the tag or with an empty value (which
  would put all such tasks into one record), no TES instance is left out. The
  client must set the tag itself (a value that its workflows can't choose),
  as the records of a client are shared by all its tasks with the same
  value.

The records are stored in MongoDB, in the collection `refused_backends` of
the database of the tasks, so that all workers and replicas share them: one
document per client, tag value and named user, keyed by a hash of issuer, client ID,
tag name, tag value and the user that the client names for the task, if
any (see [Acting for users](access-control.md#acting-for-users); so that
no value of a task is stored, and users never share records), with the
identifiers of the TES instances that did not accept the task (`refused`)
and the time of the
last refusal (`updated_at`). A TTL index deletes them an hour after the last
refusal (`db` in `config.yaml`). They are an aid to routing only: if
MongoDB can't read or write them, tasks of the listed clients still go to
one TES instance per request, and an error is logged.

The provenance of a task of a listed client (see [Task
provenance](operations.md#task-provenance)) records the whole route
(`candidates_in` and `candidates_out`, the TES instances before and after
the `route` phase), as for all tasks, and the single attempt: the TES
instance in `attempts` is the only one that saw the task in that request.
On a retry, it may not be the first of `candidates_out`: TES instances that
refused the task before are skipped, which the provenance doesn't record.

## Retention of finished tasks

Deployments can delete finished tasks some days after they finished, so that
the database and the rules of access control stay bounded: each task has two
owner roles, and their number slows down every request. Retention is off by
default (`finished_days: null`), as many deployments must keep all tasks,
e.g., for accounting and audits:

```yaml
custom:
  retention:
    finished_days: 90
    interval: 3600
    batch_size: 500
```

- `finished_days`: the number of days after which finished tasks
  (`COMPLETE`, `CANCELED`, `EXECUTOR_ERROR`, `SYSTEM_ERROR` and
  `PREEMPTED`) are deleted, counted from the end time of their last log
  (`logs[].end_time`), or, without one, from their creation
  (`creation_time`), but at the earliest from when their tracking stored
  their final state (the last poll, `tracking.polled_at`, or recovery,
  `tracking.finished_at`, e.g., for tasks whose creation was cut off). The
  end times of logs are those of the TES instance, or else when proTES
  forwarded the task (see [Tasks](api.md#tasks)), so tasks that ran for
  longer than `finished_days` are kept that long after they finished, too.
  Tasks tracked by proTES before version 0.3.0 have no last poll, so their
  time counts from when they were forwarded, and that of tasks failed by
  recovery in versions up to 0.5.0 from when they were forwarded or created.
  Unfinished tasks are never deleted;
- `interval`: seconds between runs of the purge in each Celery worker
  (default 3600); the first run is when the worker starts;
- `batch_size`: the maximum number of tasks deleted per run (default 500),
  the oldest first, so that a first run on a large database doesn't hold a
  worker for long. Each deleted task is 2 changes of the rules of access
  control, and app instances that miss more than the last 100 changes (FOCA)
  load all rules again on their next request: with many tasks to delete
  (e.g., on the first run), a smaller `batch_size` (at most 50) avoids
  that, at the cost of more runs.

The Celery workers delete the tasks:

- **Several workers:** each worker purges every `interval` seconds, so with
  several workers, the purge runs that many times more often and deletes up
  to that many times `batch_size` tasks per `interval`. Runs of several
  workers don't interfere, as a task is only replaced while it is still
  finished and not yet deleted; runs at the same time (e.g., when workers
  start together) may remove the same owner roles more than once, which
  adds changes of the rules (see `batch_size`).
- **Deletion:** for each task, the workers remove its owner roles, on the
  default path of the TES API (`/ga4gh/tes/v1/tasks/...`), as the policies
  of `config.yaml` grant them. Then they replace its document by a
  tombstone that keeps only the task's identifier (`task.id`) and the time
  of the deletion (`deleted_at`), so that the identifier is never used for
  another task. The API treats tombstones as tasks that don't exist
  (`404 Not Found`, never listed).
- **What is kept:** tasks are deleted, not archived: keep a backup of the
  database if you need them later. The provenance of a deleted task goes
  with it; the plugin builds and pipelines that tasks refer to are kept.
- **Cost:** each run reads only finished tasks stored more than
  `finished_days` days ago, oldest first, by an index (`task.state`,
  `_id`) that leaves out unfinished tasks and tombstones.

## Accounting of resource usage

Deployments can record which resources the tasks of each user used: each
caller gets the totals of their own tasks, and admins anonymous totals over
all tasks (see [Usage](api.md#usage)). Accounting is off by default:

```yaml
custom:
  accounting:
    enabled: true
```

With `enabled: true`, the Celery workers record each task that finishes at
its TES instance (any final state that the TES instance reports:
`COMPLETE`, `EXECUTOR_ERROR`, `SYSTEM_ERROR`, `CANCELED` or `PREEMPTED`),
right before they store its final state (for tasks with
[stages](plugins.md#finished-stages), right after; see `usage` in [Task
stages](operations.md#task-stages)):

- **Run time:** the time between the start and the end of the task in the
  logs of its TES instance (`logs[].start_time` and `end_time`, or else the
  earliest start and the latest end of its executors), summed up over its
  attempts (task logs). Tasks whose TES instance logged no start or no end
  count 0 seconds, and are counted as `untimed_tasks`. The times come from
  the view `FULL` of the task, or, without it (`post_task.max_log_size: 0`,
  or a poll that the broker delivers again), from the view `BASIC`, which
  also holds them; a record without times never replaces one with times.
- **Resources:** the CPU cores, RAM and disk that the task requested
  (`resources.cpu_cores`, `ram_gb` and `disk_gb`, as proTES stored the
  task), each times the run time (`cpu_core_seconds`, `ram_gb_seconds`,
  `disk_gb_seconds`). TES instances don't report the resources that tasks
  consumed, so these are allocations, not measurements; resources that a
  task doesn't request (the TES instance applies its defaults) count 0, as
  do amounts that are not finite, non-negative numbers, or whose product
  with the run time would not be finite.
- **Not recorded:** tasks that never reached a TES instance, tasks whose
  final state proTES set itself (e.g., `SYSTEM_ERROR` after
  `max_cancel_time`, `max_gone_time`, `max_queued_time`,
  `max_initializing_time` or `max_create_time`, or `CANCELED`
  when the TES instance no longer has a canceled task), tasks that
  finished while accounting was off, and tasks whose record failed, also
  by any other error of the MongoDB client than a lost connection (e.g., a refused
  write or a timeout that MongoDB reported; logged as `Usage of the task
  not recorded`). If MongoDB can't be reached, the poll is retried until it
  can, and the task is recorded then.

Each record (collection `usage` of the database of the tasks) holds the
owner of the task (`user_id`, as in the task document, see [Task
owners](operations.md#task-owners)), the user that a service client ran the
task for (`acting_for`, as in the task document, see [Acting for
users](access-control.md#acting-for-users); `null` for other tasks), the
task identifier, the URL of the TES instance, the final state, the times,
the requested resources and the products above, the estimate of the input
data that the task moved between sites, if measured (see [Estimated input
data transfers](#estimated-input-data-transfers)), the usage that the task
or its TES instance reported, if any (see [Measured
usage](#measured-usage)), and, for [execution
reports](#execution-reports), the tool (name, version and identifiers, from
the image of the first executor (of a task wrapped by a plugin of
`measured.marker_plugins`, see [measured usage](#measured-usage), the first
wrapped one), with no version if it is given with a
digest, and the tags `biotools_id` and `rrid` of the task), the start, end
and total size of the outputs of each attempt (task log), and the version of
proTES; nothing else of the task (no commands, environment variables, URLs
or paths of inputs and outputs, or other tags). The records are kept when
tasks are deleted by the [retention of finished
tasks](#retention-of-finished-tasks), until operators delete them (see
[Usage records](operations.md#usage-records)). Turning accounting off stops
the recording; stored records are still served: in the totals, and as
execution reports, but the owner of a deleted task gets `403 Forbidden`
for its own record (`GET /tasks/{id}/usage`, see [Usage of a
task](api.md#usage-of-a-task)), as the owner's role on the task is
deleted with it.

Admins get the totals over all tasks only if they cover at least
`min_aggregate_tasks` tasks (default `5`; at least `1`); totals over fewer
tasks, e.g., of a narrow time range with one user's tasks, are withheld,
so that they don't tell what single users did, as are single sums that,
alone or by their difference to another sum, would tell what fewer tasks did
(`null`, see [Usage](api.md#usage)). The minimum counts tasks,
not users, and doesn't stop admins from comparing overlapping time ranges
(see [Usage](api.md#usage)). It protects only the totals of `GET
/usage`: admins still get one [execution report](#execution-reports) per
finished task (with times, resources, TES instance, tool and output size,
but no user identifiers). A minimum of 1 withholds nothing but empty
totals, so admins can read the totals of single tasks in narrow time
ranges:

```yaml
custom:
  accounting:
    enabled: true
    min_aggregate_tasks: 20
```

### Energy and emissions

With accounting, proTES can also estimate the energy and the greenhouse gas
emissions of each task (off by default). These are **allocation-based
estimates**, not measurements: TES instances don't report what tasks
consumed, so the CPU cores and RAM that a task requested count as fully
used for its whole run time. Each caller gets the sums with their totals,
admins with the anonymous totals, under the same rules (see
[Usage](api.md#usage)); the owner of a task gets its estimate (see [Usage
of a task](api.md#usage-of-a-task)).

```yaml
custom:
  accounting:
    enabled: true
    footprint:
      enabled: true
      # gCO2e/kWh, life-cycle, yearly averages of 2024: Electricity Maps
      # (2025), via Green Algorithms' data (ODbL); see "Data" below
      intensities:
        SE: 22.6
        FI: 75.71
        DE: 333.77
  tes:
    backends:
      - type: ga4gh-tes
        url: https://tes.example.org
        auth: none
        labels: {carbon.zone: SE, energy.pue: "1.2"}
      - type: ga4gh-tes
        url: https://tes.example.com
        auth: none
        labels: {carbon.zone: DE}
      - type: ga4gh-tes
        url: https://tes.example.net  # location unknown: energy only
        auth: none
```

The model (`CFP = E x PUE x C`) is that of [Green
Algorithms](https://www.green-algorithms.org/) (Lannelongue, Grealey and
Inouye 2021, [doi:10.1002/advs.202100707](https://doi.org/10.1002/advs.202100707)),
applied to allocations: the requested CPU cores and RAM count as fully used
for the whole run time, and each estimate is labelled as such
(`estimate: allocation-based`):

- energy (kWh) = (CPU cores x power per core + RAM (GB) x power per GB) x
  PUE x run time (h) / 1000;
- emissions (gCO2e) = energy x carbon intensity of the grid (gCO2e/kWh).

Embodied emissions of the hardware (manufacturing, transport, disposal) are
not included. Tasks whose TES instance has no known carbon intensity get the
energy only. Tasks of unknown run time, without valid requested CPU
cores, or with an invalid amount of requested RAM, get no estimate (it
would be 0 or too low, not unknown); RAM that a task doesn't request
counts 0.

The values of each TES instance are labels of its entry in
`custom.tes.backends` (for TES instances discovered in a service registry,
of the registry's entry), the same that the carbon routing plugins of FOCA
read (`tes.routing.carbon` of foca-plugins). Routing and footprints use the
same values only if you give both the same settings: the same static
`intensities` and, for [live carbon intensities](#live-carbon-intensity),
the same `live` settings. Even then, a footprint may use another live value
than the routing of its task did: the routing used the value when the task
was created, the footprint uses the newest one when the task finished, and
each process refreshes its values on its own. Labels are strings (numbers
written as such, for example, `"1.2"`) and public in the service info (unless `service_info.list_backends` is off).
With estimates on, proTES refuses to start if a configured entry has an
invalid value; a discovered TES instance with an invalid value gets no
estimate (logged as `Footprint of the task not estimated`). A zone that
`intensities` doesn't list is not invalid: the TES instance then has no
known carbon intensity, as for the carbon routing plugins.

| Label | Unit | Description |
| --- | --- | --- |
| `carbon.zone` | | grid zone of the TES instance, a key of `intensities` (e.g., a country code), compared without regard to case and surrounding spaces |
| `carbon.intensity` | gCO2e/kWh, 0 to 5000 | carbon intensity of its electricity; takes precedence over the zone's entry in `intensities`, for example, for a data centre with its own supply, but not over a live value of the zone (see [Live carbon intensity](#live-carbon-intensity)) |
| `energy.pue` | 1 to 10 | power usage effectiveness of its data centre; default `pue` |
| `energy.power_per_core` | W, above 0 to 1000 | power draw per CPU core, e.g., the CPU's TDP divided by its cores; default `power_per_core` |
| `energy.power_per_gb` | W/GB, 0 to 100 | power draw per GB of memory; default `power_per_gb` |

| Setting (`custom.accounting.footprint.`) | Default | Description |
| --- | --- | --- |
| `enabled` | `false` | whether records of finishing tasks get estimates (with `custom.accounting.enabled`) |
| `intensities` | `{}` | carbon intensity of each grid zone, in gCO2e/kWh (0 to 5000); zones are 1 to 32 letters, digits, `_` and `-`, starting with a letter or digit (e.g., `FI`, `SE-SE3`) |
| `pue` | `1.56` | PUE of TES instances without `energy.pue` |
| `power_per_core` | `12.0` | power draw per core, in W, of TES instances without `energy.power_per_core` |
| `power_per_gb` | `0.3725` | power draw per GB of memory, in W/GB, of TES instances without `energy.power_per_gb` |
| `intensities_time` | `null` | time that the values of `intensities` refer to, a date-time with a time zone (for example, `2024-01-01T00:00:00Z` for the yearly averages of 2024), recorded with each estimate that uses them (`carbon_intensity_time`); unknown if `null` |
| `live` | `null` | live carbon intensities of grid zones (see [Live carbon intensity](#live-carbon-intensity)); off if `null` |

The defaults are those of Green Algorithms, as in the carbon routing
plugins: PUE 1.56, the global average of the [Uptime Institute's 2024
survey](https://datacenter.uptimeinstitute.com/rs/711-RIA-145/images/2024.GlobalDataCenterSurvey.Report.pdf)
([`v3.1/data-centres/default-PUE_2024.csv`](https://github.com/Cambridge-Sustainable-Computing-Lab/Green-Algorithms-data/blob/0a1d169b22af38e020fadc5c61409030a8d086ca/v3.1/data-centres/default-PUE_2024.csv)),
12 W per core for an unknown CPU
([`v2.2/CPUs.csv`](https://github.com/Cambridge-Sustainable-Computing-Lab/Green-Algorithms-data/blob/0a1d169b22af38e020fadc5c61409030a8d086ca/v2.2/CPUs.csv), model `Any`) and 0.3725 W per GB
of memory ([`v3.1/hardware-impacts.csv`](https://github.com/Cambridge-Sustainable-Computing-Lab/Green-Algorithms-data/blob/0a1d169b22af38e020fadc5c61409030a8d086ca/v3.1/hardware-impacts.csv),
`memoryPower`). Replace them with the values of your TES instances where you
know them (e.g., the PUE that the data centre publishes, and the TDP of its
CPUs). There are no default carbon intensities, and proTES contains no
carbon data: leave out the labels of a TES instance whose location or
electricity you don't know, rather than guess.

**Data:** use static values that you may publish (labels are public) and
cite their source, one basis (direct or life-cycle, one year) for all
zones, and the same values in the carbon routing plugins. For example, the
yearly averages per zone of [Electricity
Maps](https://www.electricitymaps.com/), direct and life-cycle, for 2024
under the [Open Database
License](https://opendatacommons.org/licenses/odbl/1-0/), as redistributed
by Green Algorithms
([`v3.1/carbon-intensity/electricitymap/CI-electricitymap-yearly_2024.csv`](https://github.com/Cambridge-Sustainable-Computing-Lab/Green-Algorithms-data/blob/0a1d169b22af38e020fadc5c61409030a8d086ca/v3.1/carbon-intensity/electricitymap/CI-electricitymap-yearly_2024.csv);
attribution: "Electricity Maps (2025). 2024 Yearly Carbon Intensity Data
(Version January 27, 2025)"). Its life-cycle values (gCO2e/kWh) of some
European countries:

| Zone | Life-cycle | Direct |
| --- | --- | --- |
| `CH` | 40.76 | 18.63 |
| `CZ` | 480.57 | 439.39 |
| `DE` | 333.77 | 276.61 |
| `FI` | 75.71 | 43.35 |
| `FR` | 33.44 | 18.4 |
| `GR` | 325.55 | 261.85 |
| `NL` | 262.93 | 199.15 |
| `SE` | 22.6 | 4.09 |

Each record holds the estimate with the values it used (`footprint`, see
[Usage of a task](api.md#usage-of-a-task)), so later changes of the values
don't change earlier estimates. The carbon intensity comes with its source
(`carbon_intensity_source`: `wattnet` for a live value, `label` for the
label `carbon.intensity`, `settings` for `intensities`) and the time that
it refers to (`carbon_intensity_time`: of a live value, the start of its
15-minute interval, not when it was fetched; for `intensities`, their
`intensities_time`; else `null`). Records of tasks that finished while
estimates were off, or before the upgrade [to version
0.11.0](upgrading.md#to-version-0110), have none, and count 0 in the sums
(`energy_tasks` and `g_co2e_tasks` count the tasks with estimates).

#### Live carbon intensity

With `live`, the estimates take the carbon intensity of the grid zones that
it lists from a live source, as the carbon routing plugins do with their
setting `live` (foca-plugins 0.5.0; proTES uses their module of live
values, so the settings, the source and the order are the same). The first
source is [Wattnet](https://wattnet.eu), a service of the Spanish National
Research Council (CSIC) that computes the carbon intensity of electricity
per ENTSO-E zone in 15-minute steps.

```yaml
custom:
  accounting:
    enabled: true
    footprint:
      enabled: true
      # the fallback: yearly averages of 2024 (see "Data" above)
      intensities: {FI: 75.71, CZ: 480.57, DE: 333.77, FR: 33.44}
      intensities_time: "2024-01-01T00:00:00Z"
      live:
        provider: wattnet
        zones: [FI, CZ, DE, FR]
        # refresh_interval: 900
        # max_age: 10800
        wattnet:
          client_id_file: /var/run/secrets/wattnet/client_id
          client_secret_file: /var/run/secrets/wattnet/client_secret
```

- **Which value:** for a TES instance whose `carbon.zone` has a live value
  at most `max_age` (3 hours) old when the task finishes, counted from the
  time that the value refers to, the live value counts; otherwise the label
  `carbon.intensity`, then the zone's entry in `intensities`; without any,
  the task gets the energy only (unrated). A TES instance with
  `carbon.intensity` and no `carbon.zone` always keeps its label. Keep
  static values for all zones as the fallback. Wattnet's newest values are
  about an hour old or more, as ENTSO-E's data are due within an hour after
  each period.
- **Refresh:** each Celery worker process refreshes all zones of
  `live.zones` in a background thread, from when it starts (after 1 to 5
  seconds), then every `refresh_interval` (15 minutes, plus up to 10% at
  random). The estimates read the newest values from memory: a task never
  waits on Wattnet to finish, and tasks that finish before the first
  refresh, or while Wattnet fails, get the static values. A failed request
  is logged as a warning, without credentials; the zone keeps its last
  value until it is older than `max_age`, and the next refresh comes sooner
  (after 1 minute at first, doubling up to `refresh_interval`). Requests go
  through FOCA's guarded HTTP client (`https` only, public addresses, no
  redirects), each within `live.wattnet.timeout` (10 seconds).
- **Zones:** use Wattnet's codes ([zone
  list](https://github.com/wattnet/wattnet-docs/blob/main/docs/methodology/zone-definition.md#current-zone-list))
  in `live.zones`, `carbon.zone` and `intensities`: mostly country codes,
  but, for example, `SE3`, not `SE`, for Stockholm.
- **Credentials:** an account at Wattnet's [developer
  portal](https://developers.wattnet.eu) and an API credential (OAuth 2.0
  client credentials). proTES reads the client ID and secret from the
  environment variables `WATTNET_CLIENT_ID` and `WATTNET_CLIENT_SECRET`
  (names in `live.wattnet.client_id_env` and
  `live.wattnet.client_secret_env`), or from files, for example, the keys of
  a mounted Kubernetes Secret (`live.wattnet.client_id_file`,
  `live.wattnet.client_secret_file`, which take precedence); never put them
  in the configuration, which refuses fields for them. With the Helm chart,
  see [Secrets](deployment.md#secrets).
  The access token that Wattnet issues is kept in memory and renewed before
  it expires.
- **Rate limits:** Wattnet's free level allows 60 requests per minute,
  counted per account. Each worker process sends one request per zone and
  refresh, and so does each process of the app that runs a carbon routing
  plugin with `live` (each plugin on its own). Worker processes that load the
  plugins (with energy labels, measured usage, the count of repeated tasks or
  another plugin for finished tasks or stages) also send those of each such
  routing plugin, and need its credentials and access to Wattnet. With many
  worker processes or zones, or the same account for routing, raise `request_interval` (least
  seconds between two requests of a refresh, default 1) or
  `refresh_interval`.

| Setting (`custom.accounting.footprint.live.`) | Default | Description |
| --- | --- | --- |
| `provider` | `wattnet` | source of the values |
| `zones` | (required) | 1 to 32 zones to refresh, as in `carbon.zone`, with the provider's codes; compared without regard to case |
| `refresh_interval` | `900` | seconds between refreshes (60 to 86400) |
| `max_age` | `10800` | seconds after the time of a value up to which it is used (7200 to 86400); at least 1.1 times `refresh_interval` plus 3600, plus `request_interval` per zone after the first |
| `request_interval` | `1.0` | least seconds between two requests of a refresh (0 to 60) |
| `wattnet.scope` | `life-cycle` | scope of Wattnet's carbon footprint: `life-cycle` (with the emissions of building the plants, closer to life-cycle yearly averages) or `operational` |
| `wattnet.client_id_env`, `wattnet.client_secret_env` | `WATTNET_CLIENT_ID`, `WATTNET_CLIENT_SECRET` | environment variables with the credentials |
| `wattnet.client_id_file`, `wattnet.client_secret_file` | `null` | files with the credentials; take precedence over the variables |
| `wattnet.timeout` | `10.0` | seconds per request (above 0 to 60) |
| `wattnet.api_url`, `wattnet.token_url` | Wattnet's | `https` URLs of the API (version 1) and of the token endpoint |

**Terms of Wattnet's values:** they come under the [Wattnet
terms](https://wattnet.eu/terms), not an open data licence. Wattnet asks
for attribution and gives no guarantee of accuracy or availability (it is a
research tool, not a certified measurement service): attribute the values
where you show or report estimates that use them, for example,
"Carbon intensity: Wattnet (wattnet.eu), CSIC". Wattnet was built in the
GreenDIGIT project (Horizon Europe, grant 101131207), whose funding ends on
**28 February 2027**; if the service ends, the estimates fall back to the
static values, and the log warns at each refresh.

**Data transfers:** with `live`, Wattnet (`auth.wattnet.eu` and
`api.wattnet.eu`, or the URLs set) gets your API credentials and the zones
of `live.zones`, from each worker process; nothing about tasks, users or
TES instances.

### Estimated input data transfers

Records also hold an **estimate** of the input data that each task moved
between sites (`input_transfer_estimate`), if the [distance routing
plugin](plugins.md#routing-by-distance-to-the-data-opt-in) measured the
sizes of its inputs when it routed the task: the plugin's setting
`measure_input_bytes` (from `foca-plugin-tes-routing-distance` 0.3.0, in
the image) must be on, in the pipeline that routed
the task (the default pipeline or a preset):

```yaml
plugins:
  available:
    tes.routing.distance:
      distribution: foca-plugin-tes-routing-distance
      config:
        provider: offline
        database: /opt/geoip/dbip-city-lite.mmdb
        measure_input_bytes: true
```

The plugin then asks the servers of the task's `https` inputs (also `http`
ones, if `plugins.defaults.http.allow_http` is true) for their sizes and
records, in the provenance of the task, the bytes of the inputs in total, of
those whose host it located, and of the located ones near each TES instance
it ranked (within its `local_distance_km`, by default 50 km; see the
[plugin's
README](https://github.com/elixir-cloud-aai/foca-plugins/tree/foca-plugins-v0.5.0/plugins/tes/routing/distance#input-bytes-per-location-opt-in)).
When the task finishes, proTES takes the TES instance that accepted it from
the provenance and records, as the plugin's README defines them:

- `local_input_bytes`: the bytes of the located inputs near that TES
  instance;
- `cross_site_input_bytes`: the bytes that had to move to it, that is, of
  the inputs with a size that are not near it, located or not
  (`input_bytes - local_input_bytes`);
- `input_bytes`, `located_input_bytes`, `sized_inputs` and
  `unsized_inputs`: the bytes of the inputs with a size and of the located
  ones, and the numbers of input URLs with and without a size.

The site of a task (`local_input_bytes` and `cross_site_input_bytes`) is
unknown (`null`) if:

- no input has a size;
- the TES instance that ran it is no TES instance that the plugin listed
  (only the first 16 candidates are) or has no location;
- a later call of the `route` phase ordered the TES instances again;
- the route in the provenance has fewer TES instances than the plugin listed
  (tasks of [listed service clients](#one-tes-instance-per-request) that a
  development image before 0.11.0 created and that finished after the
  upgrade; records stored before keep their numbers);
- the client chose TES instances (`gateway.backends`), which may change the
  order after routing.

Tasks that the plugin didn't measure (other pipelines, the measurement
off, or the plugin didn't apply, for example, as no input could be
located) have no estimate (`null`), not zeros; so do tasks whose
provenance is missing or too large to keep the annotations. The estimate
holds counts and bytes only: no hosts, URLs, locations of inputs or TES
instances.

These are estimates, not measurements of transfers:

- sizes are what the servers of the inputs say, and clients choose those
  servers, so sizes can be inflated (the estimates can be gamed);
- locations come from a GeoIP database (to a city, at best);
- inputs without a size (for example, `s3://` URLs, or servers that don't
  give one) are only counted;
- the TES instance may fetch inputs from elsewhere (for example, a cache).

Totals hold the sums (see [Usage](api.md#usage)): the number of tasks
with an estimate (`transfer_tasks`) and the sums of their counts and
bytes, and the number of those whose site is known
(`transfer_site_tasks`) and the sums of their `local_input_bytes` and
`cross_site_input_bytes`, all 0 without estimates. In the anonymous totals
of admins, the sums are `null` if fewer than `min_aggregate_tasks` tasks
have an estimate; the site sums also if fewer have a known site, or if
between 1 and `min_aggregate_tasks - 1` tasks with an estimate have no
known site (more rules: [Usage](api.md#usage)).
The owner of a task gets its estimate with the record of the task (see
[Usage of a task](api.md#usage-of-a-task)).

### Measured usage

TES says what a task requested, not what it used. Where a task reports what
it used, its record holds that too (`measured`), **next to** the
allocation-based estimate, which it never changes or relabels. The values
follow the contract `usage.v1` (the fields of [Usage of a
task](api.md#usage-of-a-task); the marker format is in the [README of the
plugin](https://github.com/elixir-cloud-aai/foca-plugins/tree/dev/plugins/tes/metrics/usage)),
from one of two carriers, per executor:

- **Keys of the TES instance** (`via: metadata`, preferred): keys
  `usage.v1.*` in the task log's `metadata`, for TES instances that measure
  executors themselves. No TES instance writes them yet. The rules:
    - `usage.v1.source` is `backend` (the TES instance measured) or `task`;
      without it, the keys are ignored;
    - per executor, `usage.v1.executor.<i>.<field>`, with `<i>` the
      position of the executor's log in the task log (from 0) and
      `<field>` one of the measured fields of `executors[]` in [Usage of a
      task](api.md#usage-of-a-task), not `executor`, `log_index` or
      `checked` (for example,
      `usage.v1.executor.1.cpu_seconds: "10.12"`); `method` and
      `exit_code` are required, keys of executors without a log are
      ignored, and so are keys of the whole task;
    - values are strings: `method` is `cgroup2` or `rusage`; integers
      (bytes, counts, `exit_code` up to 255) are written in base 10,
      without sign, exponent or leading zeros; seconds and cores in the
      same form with at most 6 fractional digits; all at most 2^53-1;
      invalid values are left out.
- **Marker lines** (`via: marker`, `source: task`): the gateway plugin
  `tes.metrics.usage` of foca-plugins wraps each executor's command with a
  collector that measures CPU time, peak memory and block I/O from inside
  the container and writes a line `TES-USAGE/1 {...}` at the end of the
  executor's output. The plugin rewrites the user's task (it adds a volume,
  a first and a last executor, and a wrapper around each command), so offer
  it in an opt-in [preset](plugins.md#presets-for-roles) only, never in the
  default pipeline, last among the preset's `request` plugins. The image
  contains the plugin, not enabled: see [Measured
  usage](plugins.md#measured-usage-opt-in) for how to offer it.

proTES reads markers only for tasks that opted in: the stored task matches
the plugin's wrapped-task predicate (the setup executor with the plugin's
`image` first, the reserved `volume` listed once, every executor between
setup and summary wrapped with its own index), its provenance has a
successful call of the plugin whose annotations, where present, agree,
and the task finished in its first stage. proTES takes `image` and
`volume` from the plugin's entry in `plugins.available` and needs nothing
else of the plugin (not its package); which plugins' markers are read is
set by `custom.accounting.measured.marker_plugins` (default
`[tes.metrics.usage]`; `[]` reads no markers, keys of TES instances still
count):

```yaml
plugins:
  available:
    tes.metrics.usage:
      distribution: foca-plugin-tes-metrics-usage
      config:
        image: docker.io/elixircloud/foca-plugin-tes-metrics-usage-collector@sha256:ad70c5811f5fef5c563ece5243fafaa92fabbceaecde0c28d5e55c6b24aa8abc
        volume: /vol/usage
  presets:
    measured:
      - id: route
        alternatives:
          - plugin: generic.routing.random
      - id: usage
        alternatives:
          - plugin: tes.metrics.usage
  client_pipelines:
    enabled: true
    allowed: [presets]
custom:
  accounting:
    enabled: true
    measured:
      marker_plugins: [tes.metrics.usage]
```

Listing the plugin in `plugins.available` gives every task
[stages](plugins.md#finished-stages), as it defines the hook
`on_stage_finished`: it hides the logs of the executors it added from the
owner (best effort). proTES reads the values from the logs as the TES
instance served them, before that, and records with each executor where
its log is in the stored task (`log_index`). The stored task's `executors`
still list the added executors, so `executors[i]` and `logs[t].logs[i]` no
longer pair by position: tell your clients (`executor` in `measured` is
the position in `executors`).

Per executor, proTES reads the marker that is the last line of its
`stderr`, or else of its `stdout` (TESK and Poiesis return the mixed
container log as `stdout`); for executors without one (for example, with
`stderr` set to a file, or whose output the TES instance cut), the marker
of the summary executor's last block. For executors that the plugin wraps
with `--no-marker`, and for all executors with `stderr` set, only the
summary's marker counts: a marker in their own output was written by the
user and is ignored, so without a summary executor they report nothing. Only the last task log (the final
attempt) and the last 64 KiB of each output are read; markers are parsed
strictly (at most 4096 bytes, no duplicate members, no `NaN`), and
values that are not plausible against the logs of the TES instance are
left out: wall time above the executor's span (from its start, or else the
attempt's, to its end, or else the attempt's, or else the time of
recording) plus 5 s, and CPU time above that span times the requested CPU
cores times 1.1. Without requested cores or a known start, the values are
kept unchecked (`checked: false`). Errors are logged without content of the
logs. Nothing is measured (`measured: null`) for tasks that didn't opt in,
tasks whose logs came without the view `FULL` (a record without them
keeps the values of an earlier one), tasks with a further stage, and tasks
without any values (see [Usage of a task](api.md#usage-of-a-task) for the
fields).

The values come from inside a container that the user controls: they are
**reported, not verified**, and user code can forge them within the
plausibility checks or suppress them. Use them as advice for the owner
(for example, to right-size requests), never for billing, quotas,
scheduling that affects other users, or comparisons between users. They
are task detail, for the owner only (`GET /tasks/{id}/usage`). Totals hold
the number of tasks with measured usage (`measured_tasks`), of those with
checked CPU time (`measured_cpu_tasks`), and the sum of that time
(`measured_cpu_seconds`); in the anonymous totals of admins, the sum is
`null` if fewer than `min_aggregate_tasks` tasks have checked CPU time, or
if between 1 and `min_aggregate_tasks - 1` of them have any (more than 0
seconds).
proTES makes no usage-based estimate of energy or emissions.

### Execution reports

Admins get the records as execution reports of the Tool Execution Report
format of ELIXIR Compute, version 0.0.2 (`GET /usage/reports`, see
[Execution reports](api.md#execution-reports)). Each report names the
infrastructure providers that ran the task (`infra`) and where (`location`),
which proTES can't learn from TES: configure them in
`custom.accounting.reports`, with the keys of the report format:

```yaml
custom:
  accounting:
    enabled: true
    reports:
      # providers named in every report, before the TES instance and proTES
      # (e.g., the operator, by its ROR identifier)
      infra:
        - infra_name: Example Organization
          infra_identifier:
            - https://ror.org/000000000
      # location of the computations, unless set for their TES instance
      location:
        name: Example data centre
        address:
          addressCountry: FI
          addressLocality: Espoo
      # TES instances, by URL (as in `custom.tes.backends`; normalized)
      backends:
        https://tes.example.org:
          infra_name: Example TES
          infra_identifier:
            - https://tes.example.org
          infra_version: "1.1"
          location:
            address:
              addressCountry: SE
      # trusted namespaces of images, whose tasks are reported (default:
      # Docker Hub's official images and BioContainers), here also those
      # of the operator's registry
      images:
        - library
        - biocontainers
        - quay.io/biocontainers
        - registry.example.org/tools
      # tags of tasks whose values are reported as identifiers of the tool
      # (default: both known ones), here bio.tools identifiers only
      tags:
        - biotools_id
      # most tasks that one request may cover (1 to 1000000)
      max_records: 10000
```

`images` and `tags` also decide which tasks get [energy
labels](plugins.md#energy-labels-opt-in), if you enable that plugin, and which
tools they are compared by.

- `infra`: providers (`infra_name`, at least one `infra_identifier`, an IRI
  such as a ROR identifier or an RRID, and `infra_version` for software),
  named in every report; none by default.
- `location`: the physical location (`name`, and `address` with
  `addressCountry` as ISO 3166-1 alpha-2 code, `postalCode`,
  `addressRegion`, `addressLocality`), for the TES instances without one of
  their own; none by default, then reports have no `location`.
- `backends`: TES instances by URL, each a provider with an optional
  `location`; URLs are compared normalized, as in `custom.tes.backends`
  (without query and fragment). TES instances that are not listed (e.g.,
  discovered ones) are named by the host of their URL, with the URL as
  identifier, without query, fragment and user info (which may hold
  credentials).
- `images`: the namespaces of images whose tasks are reported: image
  repositories or their prefixes (whole path components, e.g.,
  `quay.io/biocontainers` for `quay.io/biocontainers/bwa`), with their
  registry, or with or without `docker.io/` for Docker Hub, whose official
  images (e.g., `ubuntu`) are `library`; a registry alone (e.g., `ghcr.io`)
  is invalid, as it would trust all of its users' namespaces. Image names
  and tags are reported as they are,
  and in namespaces that anyone can push to under their own name (e.g.,
  `ghcr.io/<user>`, `docker.io/<user>`), they may name users: list only
  namespaces whose images are published tools (by default `library`,
  `biocontainers` and `quay.io/biocontainers`). Tasks of other images are
  not reported (their records are kept, and reported once their namespace
  is listed). Only tasks that completed are reported, as their images
  exist; a TES instance that runs images built locally under names of a
  trusted namespace (e.g., a one-component name, which counts as `library`)
  would still report those names, so don't trust such namespaces there.
- `tags`: the tags of tasks whose values are reported as identifiers of the
  tool (`tool_identifier`): `biotools_id` (a bio.tools identifier, reported
  as `https://bio.tools/<id>`) and `rrid` (an RRID of software,
  `SCR_<digits>`), both by default; other tag names are invalid. The user
  who creates a task chooses its tags, and their values are only checked
  against the patterns of such identifiers, not looked up: a value that
  fits (e.g., a name in the form of a bio.tools identifier) is reported as
  it is. Leave out a tag (or set `[]`) to report only the image repository
  (`docker://<repository>`), which is always reported.
- `max_records`: the most tasks that one request may cover (completed
  tasks with a recorded tool, also those of untrusted images, whatever their
  number of attempts); requests for more get `400 Bad Request`.

Settings apply to all reports when they are requested, also to those of
tasks recorded before. Unknown keys and invalid values (e.g., an identifier
without scheme, or a country that is no two-letter code) stop proTES on
startup.

## Security

The TES API requires access tokens of the trusted issuers
(`security.auth`), and roles from groups (`security.access_control`); the
issuers, the audience and the groups are deployment settings without
defaults. Service clients, which create and own tasks with their own tokens,
are off by default (`security.auth.service_clients` and
`security.access_control.client_mapping`, see [Service
clients](access-control.md#service-clients)). FOCA's permissions API is
off (`security.access_control.api_enabled`, see [Permissions
API](access-control.md#permissions-api)). See [Access
control](access-control.md).

## Request size limit

Request bodies are limited to `server.max_content_length` bytes (default:
1048576, i.e., 1 MiB), by FOCA: larger requests, also chunked ones, are
rejected with `413 Content Too Large` before they are parsed; on
endpoints that require a token, the token is checked first, so requests
without a valid one get `401 Unauthorized` instead. The inline content
of each input (`inputs[].content`) has a lower limit of its own (`custom.controllers.post_task.max_inline_content`, see
[Tasks](#tasks)), as contents are stored with each task: raise both if
tasks with large inline contents must be accepted. Prefer inputs with URLs.

## Rate limits

proTES has no rate limits of its own. In production, limit the rate of
requests per client at the reverse proxy or ingress controller in front of
it, so that single clients can't overload the app, its database or the TES
instances (see the Helm chart's [README](deployment.md)).

## Server

The image serves the app with [Gunicorn](https://gunicorn.org/), with FOCA's
settings for containers (`foca.gunicorn_config`, see [Running in
production](https://foca.readthedocs.io/en/latest/deployment/#running-in-production)
in FOCA's docs): it listens on port 8080, with one worker process with four
threads. Override settings with the environment variable
`GUNICORN_CMD_ARGS` (e.g., `--workers 2 --threads 8`), but not `--bind`: the
image's health check and the Helm chart expect port 8080. Behind a reverse
proxy, set its addresses in `FORWARDED_ALLOW_IPS`, so that Gunicorn trusts
its `X-Forwarded-*` headers. `server.host` and `server.port` of the config
only apply to Flask's development server (`python -m pro_tes.app`).
`server.debug` must stay off outside local development: Flask's debugger
allows executing arbitrary code.

The Celery worker runs from the same image, with the command `celery --app
pro_tes.celery_worker worker`; it connects to the broker at
`CELERY_BROKER_URL` (with the RabbitMQ credentials; see
[`docker-compose.yaml`](https://github.com/elixir-cloud-aai/protes/blob/dev/docker-compose.yaml)).
Polls are sent to the queue `protes`, a quorum queue, and RabbitMQ delays
scheduled polls until they are due (native delayed delivery; RabbitMQ 3.10
or later, see [Task tracking](operations.md#task-tracking)); workers also
consume the queue `celery` of earlier versions (see
[Upgrading](upgrading.md#to-version-080)). Each worker process reserves up
to `--prefetch-multiplier` messages (default 32); where RabbitMQ doesn't
delay polls, the worker holds them in this window until they are due: then
size it to the number of tasks each worker process tracks at once, within
the limits in [Task tracking](operations.md#task-tracking).

## Service info

`GET /service-info` is served by FOCA from section `service_info` of the
config, according to the GA4GH service info schema (validated on startup).
Its `version` is the version of the installed package (`service_info.package`).
The base config describes the app, not a deployment: its `id`
(`org.example.protes`) and `organization` are placeholders with reserved
example domains, which the app warns of on startup. Deployments set their
own `id`, `name`, `description`, `organization`, `contactUrl` and
`environment`, and `storage` (the storage locations their TES instances can
access), in `service_info.service`. The service info also lists the URLs
of the TES instances that tasks may be forwarded to, configured and
discovered (`backends`, from `service_info.runtime_fields`), and what
clients may choose per task (`gateway`: `plugins_url`, the path of
`GET /plugins`, whether clients may choose pipelines and TES instances,
and the capabilities of the plugins, without their identifiers or
versions; see [Choices of clients](plugins.md#choices-of-clients)).

!!! warning "By default, the service info lists the TES instances publicly"

    `GET /service-info` needs no token, so anyone can read the identifier,
    URL, source, group and labels of each TES instance, also of those at
    internal URLs and of those discovered in registries.

To leave out `backends` and keep `gateway`, set this in an overlay (or under
`config` in the values of the Helm chart):

```yaml
custom:
  service_info:
    list_backends: false
```

This hides the TES instances from anonymous callers only:

- Any user who can create tasks still gets the identifiers of all TES
  instances (by default, their URLs) from the provenance of one task
  (`route.candidates_in` and `route.candidates_out`, see
  [Provenance](api.md#provenance)), and the URLs of those tried from its tags
  (`gateway.backend` and `gateway.route`, see [Gateway
  tags](api.md#gateway-tags)). Setting `plugins.client_backends.enabled` to
  `false` doesn't change this. For configured TES instances, setting `id`
  keeps the URL out of the candidates, not out of the tags.
- Clients that choose TES instances with the tag `gateway.backends` (see
  [Choices of clients](plugins.md#choices-of-clients)) no longer find their
  identifiers in the service info.
- Registries that proTES discovers TES instances in may publish them anyway.

To hide `backends` and `gateway` together, set `service_info.runtime_fields`
to `null` in an overlay.
