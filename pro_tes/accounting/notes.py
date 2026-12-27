"""Notes of plugins in the usage records of tasks (`plugin_notes`).

Plugins may answer the event of a finished task (hook `on_task_finished`,
cf. :py:mod:`pro_tes.events`) with a small JSON object, a note for the
owner of the task (e.g., an energy label). With accounting on, the note is
kept in the task's usage record and served with it to the owner only
(`GET /tasks/{id}/usage`), never in totals, aggregates or execution
reports.

Each note is stored as an entry `{"plugin": <plugin id>, "note": <compact
JSON>}` of the object `plugin_notes`, under the hexadecimal UTF-8 of the
plugin identifier (:py:func:`note_key`), so that neither the identifiers
of plugins (e.g., `generic.metrics.energy-label`) nor the keys of notes
are taken as paths of fields by MongoDB, and a plugin's note is replaced
in one atomic update; it is served as an object of the notes by plugin
identifier.
"""

from collections.abc import Mapping
import json
import logging
from typing import Any

from pymongo.collection import Collection

logger = logging.getLogger(__name__)

NOTES_FIELD = "plugin_notes"
"""Field of usage records with the notes of plugins."""


def note_key(plugin_id: str) -> str:
    """Get the key of a plugin's note in the field of the notes.

    Args:
        plugin_id: Identifier of the plugin.

    Returns:
        The hexadecimal UTF-8 of the identifier: without dots or `$`, and
        one per identifier.
    """
    return plugin_id.encode().hex()


def store_notes(
    usage: Collection[dict[str, Any]],
    task_id: str,
    notes: Mapping[str, str | None],
) -> None:
    """Keep the notes of plugins in the usage record of a task.

    The note of each plugin replaces its earlier one (e.g., of an event
    delivered again); `None` removes it. Notes of other plugins are kept.
    One update, so that each note is replaced atomically. Nothing is stored
    if the task has no record.

    Args:
        usage: Database collection of the records.
        task_id: Identifier of the task.
        notes: Notes as compact JSON, or `None`, by plugin identifier.

    Raises:
        pymongo.errors.PyMongoError: The record can't be updated.
    """
    kept = {
        f"{NOTES_FIELD}.{note_key(plugin_id)}": {"plugin": plugin_id, "note": note}
        for plugin_id, note in notes.items()
        if note is not None
    }
    removed = {
        f"{NOTES_FIELD}.{note_key(plugin_id)}": ""
        for plugin_id, note in notes.items()
        if note is None
    }
    update: dict[str, Any] = {}
    if kept:
        update["$set"] = kept
    if removed:
        update["$unset"] = removed
    if update:
        usage.update_one({"_id": task_id}, update)


def served_notes(record: Mapping[str, Any]) -> dict[str, Any]:
    """Get the notes of plugins of a usage record, as served to its owner.

    Args:
        record: Usage record.

    Returns:
        The notes, by plugin identifier; none for records without notes
        (e.g., of earlier versions). Invalid entries are left out.
    """
    entries = record.get(NOTES_FIELD)
    served: dict[str, Any] = {}
    if not isinstance(entries, Mapping):
        return served
    for key, entry in entries.items():
        if not isinstance(entry, Mapping):
            continue
        plugin_id, note = entry.get("plugin"), entry.get("note")
        if (
            not isinstance(plugin_id, str)
            or not isinstance(note, str)
            or key != note_key(plugin_id)
        ):
            continue
        try:
            value = json.loads(note)
        except ValueError:
            logger.warning(
                "Invalid note of plugin %r in the usage record of task %r",
                plugin_id,
                record.get("_id"),
            )
            continue
        if isinstance(value, dict):
            served[plugin_id] = value
    return served
