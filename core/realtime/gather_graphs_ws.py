from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from urllib.parse import parse_qs

from asgiref.sync import sync_to_async
from django.core import signing
from django.utils import timezone

from core.models import DataEntryEntry, DataEntryDefinition


GATHER_GRAPH_WS_TOKEN_SALT = "gather-graphs-ws-v1"


def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _graph_fields_for_definition(definition) -> list[dict]:
    schema = dict((getattr(definition, "settings", {}) or {}).get("graph_schema") or {})
    output = []
    for row in schema.get("fields") or []:
        item = dict(row or {})
        if str(item.get("key") or "").strip() and str(item.get("path") or "").strip():
            output.append(item)
    return output


def _extract_path(payload: dict, dotted_path: str):
    current = payload
    for bit in str(dotted_path or "").split("."):
        key = str(bit or "").strip()
        if not key:
            continue
        if not isinstance(current, dict) or key not in current:
            return None
        current = current.get(key)
    return current


def _default_graph_value(entry):
    payload = dict(entry.structured_payload or {})
    if entry.definition.entry_type in {
        DataEntryDefinition.EntryType.INTEGER,
        DataEntryDefinition.EntryType.FLOAT,
    }:
        return payload.get("value")
    fields = _graph_fields_for_definition(entry.definition)
    if fields:
        return _extract_path(payload, str(fields[0].get("path") or ""))
    values = payload.get("values") or []
    if values:
        return values[-1].get("value")
    return None


def _serialize_entries(user_id: int, *, since=None):
    queryset = (
        DataEntryEntry.objects.filter(
            user_id=user_id,
        )
        .select_related("definition")
        .order_by("created_at", "id")
    )
    if since is not None:
        queryset = queryset.filter(created_at__gte=since["created_at"])
    rows = []
    last_seen = since
    seen_ids = set()
    if since is not None:
        seen_ids = {str(value) for value in since.get("seen_ids") or []}
    for entry in queryset[:100]:
        entry_id = str(entry.id)
        if (
            since is not None
            and entry.created_at == since["created_at"]
            and entry_id in seen_ids
        ):
            continue
        value = _default_graph_value(entry)
        if value is None:
            continue
        rows.append(
            {
                "id": str(entry.id),
                "definition_id": str(entry.definition_id),
                "definition_name": entry.definition.name,
                "value": value,
                "created_at": entry.created_at.isoformat(),
                "created_at_display": timezone.localtime(entry.created_at).strftime(
                    "%b %-d, %Y %H:%M:%S"
                )
                if hasattr(datetime.now(), "strftime")
                else entry.created_at.isoformat(),
            }
        )
        if last_seen is None or entry.created_at > last_seen["created_at"]:
            last_seen = {"created_at": entry.created_at, "seen_ids": [entry_id]}
        elif entry.created_at == last_seen["created_at"]:
            current_seen_ids = list(last_seen.get("seen_ids") or [])
            if entry_id not in current_seen_ids:
                current_seen_ids.append(entry_id)
            last_seen = {"created_at": entry.created_at, "seen_ids": current_seen_ids}
    return rows, last_seen


async def gather_graphs_ws_application(scope, receive, send):
    if scope.get("type") != "websocket":
        return

    query_string = (scope.get("query_string") or b"").decode("utf-8", errors="ignore")
    params = parse_qs(query_string)
    token = (params.get("token") or [""])[0]
    try:
        payload = signing.loads(token, salt=GATHER_GRAPH_WS_TOKEN_SALT)
    except Exception:
        await send({"type": "websocket.close", "code": 4401})
        return

    if _safe_int(payload.get("exp")) < int(time.time()):
        await send({"type": "websocket.close", "code": 4401})
        return

    user_id = _safe_int(payload.get("u"))
    if user_id <= 0:
        await send({"type": "websocket.close", "code": 4401})
        return

    await send({"type": "websocket.accept"})
    _, last_seen = await sync_to_async(_serialize_entries)(user_id)
    disconnect_task = asyncio.create_task(receive())

    poll_interval = 5.0

    while True:
        done, _ = await asyncio.wait({disconnect_task}, timeout=poll_interval)
        if disconnect_task in done:
            event = disconnect_task.result()
            if event and event.get("type") == "websocket.disconnect":
                break
            disconnect_task = asyncio.create_task(receive())

        entries, last_seen = await sync_to_async(_serialize_entries)(
            user_id, since=last_seen
        )
        if entries:
            await send(
                {
                    "type": "websocket.send",
                    "text": json.dumps({"entries": entries}),
                }
            )
    if not disconnect_task.done():
        disconnect_task.cancel()
