"""proTES exceptions.

Errors of the plugin engine of FOCA (cf. :py:mod:`foca.plugins.errors`) get
the problem details of the gateway error, with their problem type, from the
controller of `POST /tasks`; the mapping below is their fallback.
"""

from typing import Any

from connexion.exceptions import (
    BadRequestProblem,
    ExtraParameterProblem,
    Forbidden,
    OAuthProblem,
    Unauthorized,
)
from foca.plugins import (
    ForwardTimeout,
    GatewayError,
    InvalidSelection,
    InvalidVia,
    LoopDetected,
    NoBackendAvailable,
    PipelineFailed,
)
from pydantic import ValidationError
from pymongo.errors import PyMongoError
import requests
from werkzeug.exceptions import (
    BadRequest,
    Conflict,
    InternalServerError,
    NotFound,
    RequestEntityTooLarge,
)


class BackendAuthError(RuntimeError):
    """Raised when proTES has no credentials for a TES backend.

    E.g., because its identity provider issued no access token.
    """


class ApiKeyNotSet(BackendAuthError):
    """Raised when the API key of a TES backend is not set.

    Neither its environment variable nor the one with the name of its file
    (`<key_env>_FILE`) is set.
    """


class BackendRequestNotSent(requests.ConnectionError):
    """Raised when a request to a discovered TES backend was certainly not sent.

    E.g., because connecting failed or timed out (cf.
    :py:class:`foca.utils.http.RequestNotSent`), or because the API path of
    the backend is unknown, so that the request was not made (cf.
    :py:class:`pro_tes.ga4gh.tes.backends.ApiPaths`; reading the service
    info for it may have reached the backend). A connection error, so that
    proTES handles it as it handles unreachable backends.
    """


class BackendAddressNotAllowed(BackendRequestNotSent):
    """Raised when the host of a discovered TES backend is not public.

    Or can't be resolved: FOCA's guarded HTTP client checks the address of
    each connection (cf. :py:class:`foca.utils.http.GuardedClient`). No
    request is sent.
    """


class BackendResponseTooLarge(requests.RequestException):
    """Raised when a TES backend answers with more than proTES reads.

    That is, with more than `custom.tes.max_response_size` bytes; the rest of
    the response is not read. The request was sent, and may have been
    processed.
    """


class BackendOutcomeUnknown(RuntimeError):
    """Raised when a TES backend may have processed a request, or not.

    E.g., because the response timed out, the connection was lost after the
    request was sent, or the backend answered with a server error. Such
    requests (to create or cancel tasks) are not sent again, neither to the
    backend nor to other backends, so that tasks are never created twice.

    Attributes:
        reason: Reason code, e.g., `read_timeout`, `http_502` or
            `response_too_large` (cf.
            :py:class:`foca.plugins.OutcomeUnknown`).
    """

    def __init__(self, message: str, reason: str = "outcome_unknown") -> None:
        """Create the error.

        Args:
            message: Description of the error.
            reason: Reason code.
        """
        super().__init__(message)
        self.reason = reason


class BackendRefused(RuntimeError):
    """Raised when a TES backend refused a request, which it didn't process."""


class BackendNotConfigured(ValueError):
    """Raised when a TES backend is neither configured nor discovered."""


class TaskIncompatible(ValueError):
    """A task can't be expressed in the TES version of a backend."""


class NoEligibleBackend(GatewayError):
    """No backend can run the task unchanged (e.g., only TES 1.0 backends).

    The task is not stored: the client has to change it, or wait for a TES
    instance that supports it.
    """

    code = 400
    title = "Bad Request"
    slug = "no-eligible-backend"

    def __init__(self, detail: str, run: Any = None) -> None:
        """Create the error.

        Args:
            detail: Description of the problem, for the client.
            run: Run of the request.
        """
        super().__init__(detail, run=run)
        self.problem_type = (
            "https://protes.readthedocs.io/en/latest/tes-versions/#routing"
        )


class IdsUnavailableProblem(PyMongoError):
    """Raised when task identifier is unavailable."""


class InlineContentTooLarge(RequestEntityTooLarge):
    """Raised when the inline contents of the inputs of a task are too large.

    Cf. `custom.controllers.post_task.max_inline_content`.
    """


class TaskNotFound(NotFound):
    """Raised when task with given task identifier was not found."""


class ProvenanceNotFound(NotFound):
    """Raised when a task has no provenance.

    E.g., because it was created by an earlier version of proTES.
    """


class UsageNotFound(NotFound):
    """Raised when a task has no record of the resources that it used.

    E.g., because it hasn't finished, or finished while
    `custom.accounting.enabled` was off.
    """


class InvalidUsageTime(BadRequest):
    """Raised when a time of a request for the usage of tasks is invalid.

    Cf. the query parameters `since` and `until` of `GET /usage`.
    """


class UsageOfOthers(Forbidden):
    """Raised when a request for the usage of tasks names someone else.

    Cf. the query parameters `user_id` and `acting_for` of `GET /usage`:
    every caller gets only the totals of their own tasks, admins too.
    """


class TooManyUsageRecords(BadRequest):
    """Raised when a request for execution reports covers too many tasks.

    Cf. `custom.accounting.reports.max_records` and `GET /usage/reports`.
    """


class TaskNotCancelable(Conflict):
    """Raised when a task has not finished, but can't be canceled.

    E.g., because it was not forwarded yet, so that its identifier at its
    TES instance is unknown.
    """


# problem details of exceptions (cf. `exceptions.mapping` in `config.yaml`)
exceptions = {
    Exception: {
        "title": "Unknown error",
        "detail": "An unexpected error occurred.",
        "status": 500,
    },
    BadRequest: {
        "title": "Bad request",
        "detail": "The request is malformed.",
        "status": 400,
    },
    BadRequestProblem: {
        "title": "Bad request",
        "detail": "The request is malformed.",
        "status": 400,
    },
    ExtraParameterProblem: {
        "title": "Bad request",
        "detail": "The request is malformed.",
        "status": 400,
    },
    ValidationError: {
        "title": "Bad request",
        "detail": "The request is malformed.",
        "status": 400,
    },
    Unauthorized: {
        "title": "Unauthorized",
        "detail": "The request is unauthorized.",
        "status": 401,
    },
    OAuthProblem: {
        "title": "Unauthorized",
        "detail": "The request is unauthorized.",
        "status": 401,
    },
    Forbidden: {
        "title": "Forbidden",
        "detail": "The requester is not authorized to perform this action.",
        "status": 403,
    },
    NotFound: {
        "title": "Not found",
        "detail": "The requested resource wasn't found.",
        "status": 404,
    },
    TaskNotFound: {
        "title": "Not found",
        "detail": "The requested task wasn't found.",
        "status": 404,
    },
    ProvenanceNotFound: {
        "title": "Not found",
        "detail": "No provenance was recorded for the task.",
        "status": 404,
    },
    UsageNotFound: {
        "title": "Not found",
        "detail": "No usage was recorded for the task.",
        "status": 404,
    },
    InvalidUsageTime: {
        "title": "Bad request",
        "detail": "`since` or `until` is no valid time (RFC 3339).",
        "status": 400,
    },
    UsageOfOthers: {
        "title": "Forbidden",
        "detail": (
            "The usage of the tasks of others can't be requested; `user_id`"
            " and `acting_for` may only name the caller."
        ),
        "status": 403,
    },
    TooManyUsageRecords: {
        "title": "Bad request",
        "detail": (
            "More tasks finished in the time range than one request may cover"
            " (`max_records`); narrow it (`since`, `until`)."
        ),
        "status": 400,
    },
    TaskNotCancelable: {
        "title": "Conflict",
        "detail": (
            "The task can't be canceled: its identifier at its TES instance is unknown."
        ),
        "status": 409,
    },
    RequestEntityTooLarge: {
        "title": "Content Too Large",
        "detail": "The request body exceeds the size limit.",
        "status": 413,
    },
    InlineContentTooLarge: {
        "title": "Content Too Large",
        "detail": (
            "The inline content of an input of the task exceeds the size limit."
        ),
        "status": 413,
    },
    InternalServerError: {
        "title": "Internal server error",
        "detail": "An unexpected error occurred.",
        "status": 500,
    },
    IdsUnavailableProblem: {
        "title": "Internal server error",
        "detail": "No/few unique task identifiers available.",
        "status": 500,
    },
    BackendAuthError: {
        "title": "Internal server error",
        "detail": "No credentials for the TES instance of the task available.",
        "status": 500,
    },
    BackendNotConfigured: {
        "title": "Internal server error",
        "detail": "The TES instance of the task is not configured.",
        "status": 500,
    },
    BackendOutcomeUnknown: {
        "title": "Bad gateway",
        "detail": (
            "The TES instance did not confirm the request; it may have processed it."
        ),
        "status": 502,
    },
    BackendRefused: {
        "title": "Bad gateway",
        "detail": "The TES instance refused the request.",
        "status": 502,
    },
    # Errors of the plugin engine; `PipelineRejected` has the status of the
    # plugin's rejection, so it is not mapped
    InvalidSelection: {
        "title": "Bad request",
        "detail": "The pipeline or backends chosen in the tags are invalid.",
        "status": 400,
    },
    InvalidVia: {
        "title": "Bad request",
        "detail": "The Via header is too long.",
        "status": 400,
    },
    PipelineFailed: {
        "title": "Internal server error",
        "detail": "A step of the plugin pipeline failed.",
        "status": 500,
    },
    NoBackendAvailable: {
        "title": "Service unavailable",
        "detail": "No TES instance accepted the task.",
        "status": 503,
    },
    ForwardTimeout: {
        "title": "Service unavailable",
        "detail": "No TES instance accepted the task in time.",
        "status": 503,
    },
    LoopDetected: {
        "title": "Loop detected",
        "detail": "The request passed proTES before.",
        "status": 508,
    },
}
