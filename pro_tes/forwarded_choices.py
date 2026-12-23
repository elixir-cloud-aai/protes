"""Routing choices that service clients forward for the users they act for.

Clients choose the pipeline (tag `gateway.pipeline`, a preset or a pipeline
as JSON) and the backends (tag `gateway.backends`) of a task; FOCA's plugin
engine checks the choices against the roles of the caller (cf.
:py:meth:`foca.plugins.engine.PluginHost.start`). A service client allowed
to act for users (`on_behalf_of`) that names a user (cf.
:py:func:`pro_tes.identity.get_acting_for`) forwards the user's choices,
e.g., a workflow engine the tags of a user's run. Such choices are allowed
only if both the client and the named user may make them (cf.
:py:func:`check_acting_for_choices`): the user gets no choice through a
service client that the user isn't granted, and the client none that it
isn't granted itself.

The named user's roles (cf. :py:func:`acting_for_roles`) are those that
global role rules (`g` rules, e.g., of `security.access_control.policies`)
grant to the user, as for direct requests of the user. Roles from group
claims (`security.access_control.group_mapping`) need the user's token,
which proTES doesn't get from service clients: choices restricted to such
roles are refused for named users, unless rules grant the roles to them.
"""

from foca import get_config
from foca.plugins import Principal
from foca.plugins.engine import PipelineRun
from foca.security.access_control.enforcement import locked_enforcer


def acting_for_roles(user: str) -> tuple[str, ...]:
    """Get the roles of a user that a service client acts for.

    As FOCA resolves the roles that rules grant to the identity of direct
    requests (cf. :py:func:`foca.security.access_control.get_current_roles`,
    which works on the current request only; keep both in sync): the roles
    that global role rules (`g`) grant to the user, prefixed with
    `security.access_control.subject_prefix`, also transitively, within
    Casbin's maximum hierarchy level. Must be called in an app context.

    Args:
        user: Identifier of the user, as stored (namespaced by the issuer
            of the service client, cf.
            :py:func:`foca.security.access_control.get_on_behalf_of_user`).

    Returns:
        The roles, without duplicates; none if access control is disabled,
        or its model has no global roles.

    Raises:
        pymongo.errors.PyMongoError: The stored rules could not be read.
    """
    conf = get_config().security.access_control
    if not conf.enabled:
        return ()
    identity = f"{conf.subject_prefix}{user}"
    granted: list[str] = []
    with locked_enforcer() as enforcer:
        if "g" not in enforcer.get_model().model.get("g", {}):
            return ()
        manager = enforcer.get_role_manager()
        queue = [identity]
        while queue:
            for role in manager.get_roles(queue.pop(0)):
                if role not in granted:
                    granted.append(role)
                    queue.append(role)
        # beyond the maximum hierarchy level, roles don't apply
        granted = [role for role in granted if manager.has_link(identity, role)]
    # rules may lead back to the identity (e.g., `g, admin, user:alice`)
    return tuple(role for role in granted if role != identity)


def user_principal(principal: Principal) -> Principal | None:
    """Get the user that a service client acts for as a caller of its own.

    Args:
        principal: Caller of the request: a service client, with the user
            it names as `acting_for` (cf.
            :py:func:`pro_tes.identity.get_acting_for`).

    Returns:
        The named user, with the issuer of the client (that of the users it
        names) and the user's own roles (cf. :py:func:`acting_for_roles`),
        without claims or token; `None` if the caller names no user.
    """
    if principal.acting_for is None:
        return None
    return Principal(
        subject=principal.acting_for,
        subject_type="user",
        issuer=principal.issuer,
        groups=acting_for_roles(principal.acting_for),
    )


def check_acting_for_choices(run: PipelineRun) -> None:
    """Check the choices of a request also for the user a client acts for.

    The engine checks the choices of the pipeline and backends against the
    caller, here a service client, when the run starts; this function runs
    the same checks for the named user (cf. :py:func:`user_principal`), on a
    second run that is discarded (no plugin runs, nothing is stored), so
    that the choices are allowed only if both may make them. Requests
    without a named user, or without choices, pass (without resolving the
    user's roles).

    Args:
        run: Run of the request, just started with the caller (its
            `principal`, with the user that it acts for, if any, as
            `acting_for`); not changed.

    Raises:
        foca.plugins.selection.InvalidSelection: The named user may not make
            the choices (`400`), as for a direct request of the user.
    """
    if run.selection.pipeline is None and run.selection.backends is None:
        return
    user = user_principal(run.principal)
    if user is None:
        return
    run.host.start(run.inbound, user, request_id=run.request_id)
