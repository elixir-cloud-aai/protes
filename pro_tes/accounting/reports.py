"""Execution reports of the usage records (Tool Execution Report format).

The usage records (cf. :py:mod:`pro_tes.accounting.record`) are exported as
reports of the Tool Execution Report format of ELIXIR Compute, version
0.0.2 (https://github.com/elixir-europe/compute_wp5): one report per
attempt of a task at its TES instance (task log), with the tool (the image
of the first executor of the task, cf. :py:mod:`pro_tes.accounting.tool`),
the providers (`infra`: those configured, the TES instance and proTES), the
location (if configured), the CPU cores that the task requested, the start
and end of the attempt, if known, and the total size of its outputs,
rounded.

Reports hold no personal data and no details of tasks: no user identifiers,
task identifiers, commands, arguments, environment variables, URLs or paths
of inputs and outputs, or other tags; the records hold none of these but the
owner and the task identifier, which are not read. The tags `biotools_id`
and `rrid`, which the user who creates a task chooses, give identifiers of
the tool if they match the patterns of such identifiers (they are not looked
up), and only if they are listed in `custom.accounting.reports.tags`. Only
tasks that completed, of images in trusted namespaces
(`custom.accounting.reports.images`, e.g., BioContainers), are reported, as
image names and tags in other namespaces (e.g., personal ones), or of images
that don't exist, may name users.
"""

from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from foca.utils.urls import InvalidURL, normalize_url
from pymongo.collection import Collection

from pro_tes.accounting.config import ExecutionReports, canonical_image
from pro_tes.accounting.report import finished_range
from pro_tes.accounting.tool import IMAGE_IRI, identifier_tag

# Version of the report format (`report_format_version`); the schema in
# `tests/accounting/data` must be of the same version (cf. its `.license`
# file for its source)
REPORT_FORMAT_VERSION = "0.0.2"
# proTES, as infrastructure provider (with the version that recorded the task)
PROTES = {
    "infra_name": "proTES",
    "infra_identifier": ["https://github.com/elixir-cloud-aai/protes"],
}
# Fields of the records that reports are made of; not the owner (`user_id`)
# or the task identifier
FIELDS = ("backend", "cpu_cores", "tool", "attempts", "protes_version")
# Final state of the tasks that are reported
COMPLETE = "COMPLETE"
# Significant digits of sizes
SIZE_DIGITS = 2


class TooManyRecords(Exception):
    """Raised when a request for reports covers more records than allowed.

    Cf. `max_records` of :py:class:`pro_tes.accounting.ExecutionReports`.
    """


def rounded_size(size: int) -> int:
    """Round a size, so that reports don't give exact sizes.

    Args:
        size: Size, in bytes.

    Returns:
        The size, rounded to two significant digits (half up).
    """
    factor = 10 ** max(len(str(size)) - SIZE_DIGITS, 0)
    quotient, remainder = divmod(size, factor)
    # half up (`round()` rounds half to even)
    if 2 * remainder >= factor:
        quotient += 1
    return quotient * factor


def report_time(value: Any) -> str | None:
    """Get a time of a record as date-time of RFC 3339, in UTC.

    Args:
        value: The time, as stored (in UTC, without time zone as PyMongo
            reads it by default).

    Returns:
        The date-time, to the second (e.g., `2026-11-01T10:00:00Z`); `None`
        if it is no time.
    """
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is not None:
        value = value.astimezone(UTC)
    return value.replace(tzinfo=None).isoformat(timespec="seconds") + "Z"


def _cores(value: Any) -> int | None:
    """Get the CPU cores that a task requested, as whole number.

    Args:
        value: The CPU cores, as recorded.

    Returns:
        The CPU cores; `None` if they are no positive whole number.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if value <= 0 or not float(value).is_integer():
        return None
    return int(value)


def _url_provider(url: str) -> dict[str, Any] | None:
    """Get a TES instance that is named by its URL, as provider.

    proTES records the URLs of TES instances normalized (by FOCA), without
    query, fragment and user info. As a safeguard for records that hold them
    anyway (e.g., imported or edited by hand), as they may hold credentials
    (e.g., an API key or a token), reports leave them out. URLs with an `@`
    after their host (in path, query or fragment), whose host can't be told
    apart from user info (e.g., a password with an unencoded `/`, `?` or
    `#`), and malformed URLs name no TES instance.

    Args:
        url: URL of the TES instance, as recorded.

    Returns:
        The provider, named by the host of the URL, with the URL (scheme,
        host, port and path) as identifier; `None` if the URL is malformed,
        has no scheme or no host, or has an `@` after its host.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        # e.g., `http://[::1/x`; the message may quote the URL
        return None
    if (
        not parts.scheme
        or not parts.hostname
        or "@" in parts.path + parts.query + parts.fragment
    ):
        return None
    netloc = parts.netloc.rpartition("@")[2]
    return {
        "infra_name": parts.hostname,
        "infra_identifier": [urlunsplit((parts.scheme, netloc, parts.path, "", ""))],
    }


def _lookup_url(url: str) -> str:
    """Get the URL of a TES instance as the keys of `backends` are.

    Normalized (cf. :py:func:`foca.utils.urls.normalize_url`), without query
    and fragment; recorded URLs are, but records written otherwise (e.g.,
    edited by hand) may not be.

    Args:
        url: URL of the TES instance, as recorded.

    Returns:
        The normalized URL; the URL as recorded if it is invalid.
    """
    try:
        return normalize_url(url, name="URLs of records")
    except InvalidURL:
        return url


def _backend(
    record: dict[str, Any], config: ExecutionReports
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Get the TES instance of a record, as provider, and its location.

    Args:
        record: The record.
        config: Settings of the reports.

    Returns:
        The provider (as configured in `backends`, or else named by the host
        of its URL, cf. :py:func:`_url_provider`) and the location (that of
        the TES instance, or else that of all reports), if any.
    """
    url = record.get("backend")
    reported = config.backends.get(_lookup_url(url)) if isinstance(url, str) else None
    location = reported.location if reported is not None else None
    location = location or config.location
    location_fields = (
        location.model_dump(by_alias=True, exclude_none=True) if location else None
    )
    provider: dict[str, Any] | None
    if reported is not None:
        provider = reported.model_dump(exclude_none=True, exclude={"location"})
    elif isinstance(url, str):
        provider = _url_provider(url)
    else:
        provider = None
    return provider, location_fields


def trusted_image(repository: Any, images: list[str]) -> bool:
    """Check whether an image is in a trusted namespace.

    Image names and tags are chosen by whoever pushed the image: in a
    personal namespace (e.g., `ghcr.io/<user>/<tool>`), they may name the
    user, so only images of trusted namespaces are reported.

    Args:
        repository: Image repository, without tag and digest.
        images: Trusted namespaces (cf. `custom.accounting.reports.images`),
            in canonical form (cf. :py:func:`canonical_image`): repositories
            or their prefixes (whole path components).

    Returns:
        Whether the repository is one of the namespaces, or in one.
    """
    if not isinstance(repository, str):
        return False
    repository = canonical_image(repository)
    return any(
        repository == image or repository.startswith(f"{image}/") for image in images
    )


def _reported_identifier(identifier: Any, config: ExecutionReports) -> bool:
    """Tell whether an identifier of a recorded tool is reported.

    Only the identifier of the image and those of the tags of tasks listed
    in `tags` are reported; anything else (e.g., of another tag, or no
    string) is not.

    Args:
        identifier: Identifier of the tool, as recorded.
        config: Settings of the reports.

    Returns:
        Whether the identifier is reported.
    """
    if not isinstance(identifier, str):
        return False
    if identifier.startswith(IMAGE_IRI.format("")):
        return True
    return identifier_tag(identifier) in config.tags


def shared_tool(tool: Any, config: ExecutionReports) -> dict[str, Any] | None:
    """Get the part of a recorded tool that may be shared beyond its owner.

    As in execution reports: only tools of images in trusted namespaces
    (`images`), with the identifier of the image and those of the tags
    listed in `tags` only. Callers share it only for completed tasks, as
    reports do: a task can name an image that doesn't exist in a trusted
    namespace, with any text in its name and tag, and then fails.

    Args:
        tool: The tool, as recorded (cf.
            :py:func:`pro_tes.accounting.tool.task_tool`).
        config: Settings of the reports.

    Returns:
        The tool (`name`, `repository`, `version`, `package_version`
        and the shared `identifiers`); `None` if it isn't a recorded tool
        (e.g., without name),
        its image isn't in a trusted namespace, or no identifier is shared
        (records of proTES always have that of the image).
    """
    if (
        not isinstance(tool, dict)
        or not isinstance(tool.get("name"), str)
        or not trusted_image(tool.get("repository"), config.images)
    ):
        return None
    identifiers = [
        identifier
        for identifier in tool.get("identifiers") or []
        if _reported_identifier(identifier, config)
    ]
    if not identifiers:
        return None
    return {
        "name": tool.get("name"),
        "repository": tool["repository"],
        "version": tool.get("version"),
        "package_version": tool.get("package_version"),
        "identifiers": identifiers,
    }


def _reports(record: dict[str, Any], config: ExecutionReports) -> list[dict[str, Any]]:
    """Get the reports of a record, one per attempt.

    Args:
        record: The record (cf. :py:data:`FIELDS`).
        config: Settings of the reports.

    Returns:
        The reports, in the order of the attempts.
    """
    tool = shared_tool(record["tool"], config)
    if tool is None:
        return []
    identifiers = tool["identifiers"]
    common: dict[str, Any] = {
        "report_format_version": REPORT_FORMAT_VERSION,
        "tool_identifier": identifiers,
        "tool_name": tool["name"],
    }
    for field in ("version", "package_version"):
        if tool.get(field):
            common[f"tool_{field}"] = tool[field]
    infra = [provider.model_dump(exclude_none=True) for provider in config.infra]
    provider, location = _backend(record, config)
    if provider is not None:
        infra.append(provider)
    protes = {**PROTES, "infra_identifier": list(PROTES["infra_identifier"])}
    if isinstance(record.get("protes_version"), str):
        protes["infra_version"] = record["protes_version"]
    common["infra"] = [*infra, protes]
    if location:
        common["location"] = location
    cores = _cores(record.get("cpu_cores"))
    if cores is not None:
        common["cpu_cores_assigned"] = cores
    reports = []
    for attempt in record["attempts"]:
        report = dict(common)
        for field in ("start_time", "end_time"):
            time = report_time(attempt.get(field))
            if time is not None:
                report[field] = time
        size = attempt.get("outputs_bytes")
        if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
            report["final_outputs_size"] = rounded_size(size)
        reports.append(report)
    return reports


def execution_reports(
    usage: Collection[dict[str, Any]],
    config: ExecutionReports,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[dict[str, Any]]:
    """Get the execution reports of the tasks that finished in a time range.

    Only tasks that completed (`COMPLETE`) are reported. Records without
    tool or attempts (e.g., of earlier versions of proTES, or of tasks whose
    first executor has no valid image), and records of images outside the
    trusted namespaces (`config.images`) give no reports.

    Args:
        usage: Database collection of the records (cf.
            :py:func:`pro_tes.accounting.record_usage`).
        config: Settings of the reports (`custom.accounting.reports`).
        since: Only tasks that finished at or after this time (cf.
            `finished_at` of the records).
        until: Only tasks that finished before this time.

    Returns:
        The reports, in the order in which the tasks finished, and of their
        attempts.

    Raises:
        TooManyRecords: More than `config.max_records` records of
            completed tasks with tool and attempts are in the time range,
            counted before the trusted namespaces are applied (whatever the
            number of their attempts).
    """
    match: dict[str, Any] = {
        "tool": {"$type": "object"},
        "attempts.0": {"$exists": True},
        # tasks that completed ran their image, which therefore exists (in
        # the trusted namespace): names and tags of images that don't exist
        # (e.g., `ubuntu:<name of a user>`) are not reported; tags of
        # references with a digest, which runtimes don't check, give no
        # version (see `tool.py`)
        "state": COMPLETE,
        **finished_range(since, until),
    }
    records = list(
        usage.find(
            match,
            projection={"_id": False, **dict.fromkeys(FIELDS, True)},
            # by the index on `finished_at`, without blocking sort
            sort=[("finished_at", 1)],
            limit=config.max_records + 1,
        )
    )
    if len(records) > config.max_records:
        raise TooManyRecords(
            f"More than {config.max_records} records (`max_records`) in the time range"
        )
    return [report for record in records for report in _reports(record, config)]
