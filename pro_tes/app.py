"""API server entry point."""

import logging
from pathlib import Path

from connexion import FlaskApp
from foca import Foca, get_collection, get_config

from pro_tes.events.source import check_task_event_stores
from pro_tes.ga4gh.tes.single_attempt import check_single_attempt
from pro_tes.gateway import GATEWAY, add_plugin_listing
from pro_tes.plugin_rules import check_plugin_rules
from pro_tes.security import (
    check_backends,
    check_permissions_api,
    check_provenance_rules,
    check_removed_rules,
    check_renamed_rules,
    check_task_ownership,
    check_user_groups,
)
from pro_tes.service_clients import check_service_audience, check_service_clients
from pro_tes.utils.db import (
    TASK_COLLECTION,
    TASK_DB,
    check_unique_task_ids,
    drop_legacy_task_index,
    remove_stored_credentials,
)
from pro_tes.utils.logs import redact_foca_logs

logger = logging.getLogger(__name__)


def init_app() -> FlaskApp:
    """Initialize FOCA application.

    Redacts signed URLs in the errors of plugins that FOCA logs (cf.
    :py:func:`pro_tes.utils.logs.redact_foca_logs`). Checks that only owners
    can access tasks, checks the service clients that may create and own tasks
    with their own tokens, if any, and the audiences of their tokens before
    each request (cf.
    :py:func:`pro_tes.service_clients.check_service_audience`), logs the groups
    of the role `user`, warns if the permissions API is on (cf.
    :py:func:`pro_tes.security.check_permissions_api`) and about rules that give
    others than owners the provenance of tasks (cf.
    :py:func:`pro_tes.security.check_provenance_rules`), checks the credentials
    of the TES backends and that plugins learning from the finished tasks (or
    stages) of all users have a keyed store (cf.
    :py:func:`pro_tes.events.source.check_task_event_stores`), checks the
    pipelines with plugins that add executors (cf.
    :py:func:`pro_tes.plugin_rules.check_plugin_rules`), removes
    credentials of callers from tasks stored by earlier versions, and drops the
    index of earlier versions on the tasks. FOCA validates the config, e.g.,
    that groups are only mapped with a group claim, refuses to start without
    admins (`security.access_control.require_admin`), and warns of placeholders
    in the service info. FOCA loads the plugins of the config (`plugins`) and
    checks the backend list once, so that problems stop the app on startup.
    FOCA's plugin listing is served with the TES API (cf.
    :py:func:`pro_tes.gateway.add_plugin_listing`).

    Returns:
        FOCA application.

    Raises:
        RuntimeError: Access control is not enabled and enforced, a rule
            has the name of a renamed or removed rule, service
            clients are configured that proTES doesn't support (e.g., acting
            for users), credentials of TES backends are missing, the
            plugin store has no key secret although a plugin that learns
            from finished tasks or stages keeps data in it, a pipeline breaks
            a rule for plugins that add executors, or stored tasks share
            identifiers (cf. :py:func:`pro_tes.utils.db.check_unique_task_ids`).
        pydantic.ValidationError: The config is invalid, e.g., access control
            is enabled without trusted token issuers, or issuers are trusted
            without audience.
        ValueError: The config is invalid (raised by FOCA), e.g., groups are
            mapped without a group claim, or there are no admins (unless
            admins are optional, `security.access_control.require_admin`),
            or a configured index conflicts with an existing index, or
            plugins can't be loaded, or the config has keys of earlier
            versions (e.g., `custom.middlewares`; with a hint).
    """
    redact_foca_logs()
    foca = Foca(
        config_file=Path(__file__).resolve().parent / "config.yaml",
        custom_config_model="pro_tes.config_models.CustomConfig",
        gateway=GATEWAY,
    )
    # Before the app is created, which stores the rules for all instances
    check_renamed_rules(foca.conf)
    check_removed_rules(foca.conf)
    check_provenance_rules(foca.conf)
    add_plugin_listing(foca.conf)
    try:
        app = foca.create_app()
    except ValueError as exc:
        check_unique_task_ids(foca=foca, exc=exc)
        raise
    with app.app.app_context():
        check_task_ownership()
        check_service_clients()
        check_single_attempt()
        if get_config().security.auth.service_clients:
            app.app.before_request(check_service_audience)
        check_user_groups()
        check_permissions_api()
        check_backends()
        check_task_event_stores()
        check_plugin_rules()
        collection = get_collection(TASK_DB, TASK_COLLECTION)
        remove_stored_credentials(collection=collection)
        drop_legacy_task_index(collection=collection)
    return app


def run_app(app: FlaskApp) -> None:
    """Run FOCA application."""
    app.run(port=app.port)


if __name__ == "__main__":
    my_app = init_app()
    run_app(my_app)
