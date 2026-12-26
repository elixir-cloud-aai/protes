"""One TES instance per request, for listed service clients.

Off by default. proTES relays a new task to the candidates of the `route`
phase in turn until one accepts it, so every TES instance that refuses the
task gets it too, with every URL in it. Some clients put bearer URLs into
tasks, e.g., capability URLs of a storage gateway that are valid for the
client's current attempt only, and retry a refused task themselves, with new
URLs. For them, each attempt at a TES instance has to be an attempt of the
client: operators list such service clients, by issuer and client ID, in
`custom.controllers.post_task.single_attempt.clients`. The task of a listed
client is relayed to the first candidate only; if that one refuses it, the
request fails with `503`, as when no TES instance accepted a task, and no
other TES instance sees the task. Tasks of other callers, and tasks of the
client with a user token, keep the failover.

So that a deterministic order (e.g., by distance) doesn't send every retry to
the same refusing TES instance, proTES skips, on a retry, the TES instances
that already refused the task: per issuer and client ID of the client and the
value of the task's tag `single_attempt.task_tag` (e.g., the client's own task
identifier), it records the TES instances that refused the task, and leaves
them out of the candidates of the next request with the same client and tag
value. A TES instance that accepts the task clears the record; if the record
would leave no candidate, it is cleared, and the request starts from the top
again, so that a TES instance that recovers, or the only candidate of a task
pinned to it, is tried again. Records are stored in MongoDB, so that all
workers and replicas share them, and expire an hour after the last refusal
(TTL index of :py:data:`SKIP_COLLECTION`, `db` in `config.yaml`). Their key is
a hash of issuer, client ID, tag name and value, and of the user that the
client names for the task, if any: a client can't reach the records of
another, nor tasks of one user those of another, and the records hold no
values of the task.

The records are an aid to routing, not a security control: if they can't be
read or written, the request is still relayed to one TES instance only, with
an error in the logs.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import logging
from typing import Any

from foca import get_collection, get_config, get_custom_config
from foca.plugins import Backend, Principal
from foca.plugins.engine import PipelineRun
from pymongo.collection import Collection
from pymongo.errors import PyMongoError

from pro_tes.config_models import CustomConfig, SingleAttempt
from pro_tes.utils.db import TASK_DB

logger = logging.getLogger(__name__)

# Collection of the TES instances that refused tasks of listed clients, in the
# database of the tasks (`db.dbs` of `config.yaml`)
SKIP_COLLECTION = "refused_backends"
# Seconds after the last refusal at which records expire (its TTL index)
SKIP_TTL = 3600


def check_single_attempt() -> None:
    """Check the listed clients on startup, and log them.

    Must be called in an app context. A listed client
    (`custom.controllers.post_task.single_attempt.clients`) that is no
    service client of `security.auth.service_clients`, or with another
    issuer, would never match: its tasks would fail over without anyone
    noticing.

    Raises:
        RuntimeError: A listed client is no service client of that issuer.
    """
    config = get_custom_config(CustomConfig).controllers.post_task.single_attempt
    if not config.clients:
        return
    # with explicit issuers, which `check_service_clients` requires
    service = {
        (client.client_id, client.issuer)
        for client in get_config().security.auth.service_clients
    }
    for client in config.clients:
        if (client.client_id, client.issuer) not in service:
            raise RuntimeError(
                f"Client {client.client_id} of"
                " `custom.controllers.post_task.single_attempt.clients` is no"
                " service client of issuer"
                f" {client.issuer} (`security.auth.service_clients`)"
            )
    logger.info(
        "Service clients whose tasks go to one TES instance per request: %s;"
        " TES instances that refused a task are skipped on retries %s",
        ", ".join(
            f"{client.client_id} (issuer {client.issuer})" for client in config.clients
        ),
        (
            f"with the same tag '{config.task_tag}'"
            if config.task_tag is not None
            else "never (no `task_tag`)"
        ),
    )


def skip_key(
    issuer: str, client_id: str, tag: str, value: str, acting_for: str | None = None
) -> str:
    """Get the key of the record of the TES instances that refused a task.

    Args:
        issuer: Issuer of the client.
        client_id: Client ID.
        tag: Name of the tag that names the task.
        value: Value of the tag.
        acting_for: User that the client names for the task, if any, so
            that tasks of different users never share records.

    Returns:
        SHA-256 of the values, hex-encoded.
    """
    data = json.dumps([issuer, client_id, tag, value, acting_for], ensure_ascii=True)
    return hashlib.sha256(data.encode("ascii")).hexdigest()


@dataclass
class SingleAttemptRun:
    """Request of a listed client: one TES instance, skipping refusing ones.

    Attributes:
        collection: Collection of the records (:py:data:`SKIP_COLLECTION`).
        key: Key of the task's record; `None` if no TES instance is skipped
            (no `task_tag`, or the task doesn't have it).
    """

    collection: Collection[dict[str, Any]]
    key: str | None

    def choose(self, run: PipelineRun, candidates: Sequence[Backend]) -> list[Backend]:
        """Keep the first candidate that did not refuse the task before.

        Records the kept candidate as the run's route (`candidates_out` of
        its provenance).

        Args:
            run: Pipeline run of the request.
            candidates: Candidates of the `route` phase, in order; not empty.

        Returns:
            The candidate to relay the task to, alone.
        """
        refused = self._read_refused()
        left = [backend for backend in candidates if backend.id not in refused]
        if not left:
            # every candidate refused once (candidates aren't empty): start
            # from the top again
            logger.info(
                "All TES instances refused a task of a single-attempt client:"
                " its record is cleared, and routing starts from the top again"
            )
            self.clear()
            left = list(candidates)
        chosen = left[:1]
        run.candidates_out = [backend.id for backend in chosen]
        return chosen

    def record_refusals(self, run: PipelineRun) -> None:
        """Record the TES instances that did not accept the task.

        Also those that proTES could not send it to (e.g., as a plugin of
        the `forward` phase failed, or their credentials are missing): every
        attempt that FOCA records as `not_accepted`.

        Errors are logged, not raised: the request fails anyway.

        Args:
            run: Pipeline run of the request, after forwarding.
        """
        backends = [
            record.backend
            for record in run.attempt_records
            if record.outcome == "not_accepted"
        ]
        if self.key is None or not backends:
            return
        try:
            self.collection.update_one(
                {"_id": self.key},
                {
                    "$addToSet": {"refused": {"$each": backends}},
                    "$set": {"updated_at": datetime.now(UTC)},
                },
                upsert=True,
            )
        except PyMongoError as exc:
            logger.error(
                "TES instances that refused a task not recorded: %s",
                type(exc).__name__,
            )

    def clear(self) -> None:
        """Delete the task's record, e.g., once a TES instance accepted it.

        Errors are logged, not raised: the record expires anyway.
        """
        if self.key is None:
            return
        try:
            self.collection.delete_one({"_id": self.key})
        except PyMongoError as exc:
            logger.error(
                "Record of the TES instances that refused a task not deleted: %s",
                type(exc).__name__,
            )

    def _read_refused(self) -> set[str]:
        """Get the TES instances that refused the task within the last hour.

        Returns:
            Their identifiers; none if there is no record, or it can't be read
            (logged).
        """
        if self.key is None:
            return set()
        try:
            document = self.collection.find_one({"_id": self.key})
        except PyMongoError as exc:
            logger.error(
                "TES instances that refused a task not read: %s",
                type(exc).__name__,
            )
            return set()
        refused = (document or {}).get("refused")
        if not isinstance(refused, list):
            return set()
        return {item for item in refused if isinstance(item, str)}


def single_attempt_run(
    config: SingleAttempt,
    principal: Principal,
    tags: Mapping[str, str] | None,
) -> SingleAttemptRun | None:
    """Get the single-attempt handling of a request, if its caller is listed.

    Args:
        config: The setting (`custom.controllers.post_task.single_attempt`).
        principal: Caller of the request, with the user that a service
            client names (`acting_for`), if any.
        tags: Tags of the task, as the client sent it.

    Returns:
        The handling; `None` if the caller is no listed service client (with
        its service token).
    """
    if principal.subject_type != "client" or not config.listed(
        principal.issuer, principal.subject
    ):
        return None
    # both set, as the client is listed
    issuer, client_id = str(principal.issuer), str(principal.subject)
    value = (tags or {}).get(config.task_tag) if config.task_tag else None
    key = (
        skip_key(issuer, client_id, str(config.task_tag), value, principal.acting_for)
        if isinstance(value, str) and value
        else None
    )
    return SingleAttemptRun(
        collection=get_collection(TASK_DB, SKIP_COLLECTION), key=key
    )
