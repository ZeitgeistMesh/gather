import asyncio
import json
import time
import uuid
from urllib.parse import parse_qs

from asgiref.sync import sync_to_async
from django.core import signing

from core.models import Person
from core.realtime.typing_state import get_all_typing_states

LIVE_STATE_WS_TOKEN_SALT = "live-state-ws-v1"


def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _load_states(user_id):
    states = get_all_typing_states(user_id)
    if not states:
        return []
    # display_name is stored directly in the typing state cache from set_person_typing_state.
    # For contacts whose display_name is blank, fall back to a DB query.
    unnamed = [s for s in states if not s.get("display_name")]
    db_names: dict = {}
    if unnamed:
        # person_id may be a UUID integer; convert for Django UUID field.
        uuid_objs = []
        pid_to_uuid: dict = {}
        for s in unnamed:
            pid = s["person_id"]
            try:
                u = uuid.UUID(int=pid) if isinstance(pid, int) else uuid.UUID(str(pid))
                uuid_objs.append(u)
                pid_to_uuid[pid] = u
            except (ValueError, AttributeError):
                pass
        for p in Person.objects.filter(user_id=user_id, id__in=uuid_objs):
            pid_int = int(p.id)
            db_names[pid_int] = p.name
    result = []
    for s in states:
        pid = s["person_id"]
        name = s.get("display_name") or db_names.get(pid if isinstance(pid, int) else int(uuid.UUID(str(pid))), "") or ""
        result.append(
            {
                "person_id": pid,
                "name": name,
                "typing": s["typing"],
                "service": s["source_service"],
                "updated_ts": s["updated_ts"],
                "started_ts": s.get("started_ts", 0),
                "online": s["online"],
                "online_ts": s["online_ts"],
                "last_message_ts": s["last_message_ts"],
            }
        )
    return result


async def live_state_ws_application(scope, receive, send):
    if scope.get("type") != "websocket":
        return

    query_string = (scope.get("query_string") or b"").decode("utf-8", errors="ignore")
    params = parse_qs(query_string)
    token = (params.get("token") or [""])[0]
    try:
        payload = signing.loads(token, salt=LIVE_STATE_WS_TOKEN_SALT)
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

    # Send initial snapshot of any contacts already in the registry.
    initial = await sync_to_async(_load_states)(user_id)
    if initial:
        await send(
            {
                "type": "websocket.send",
                "text": json.dumps({"snapshot": initial}),
            }
        )

    prev_states = {s["person_id"]: s for s in initial}
    # Track last_message_ts from snapshot so first poll doesn't re-fire them.
    for s in initial:
        prev_states[s["person_id"]].setdefault("last_message_ts", s.get("last_message_ts", 0))

    while True:
        event = None
        try:
            event = await asyncio.wait_for(receive(), timeout=5.0)
        except asyncio.TimeoutError:
            event = None

        if event and event.get("type") == "websocket.disconnect":
            break

        current = await sync_to_async(_load_states)(user_id)
        current_map = {s["person_id"]: s for s in current}

        events = []
        for pid, state in current_map.items():
            prev = prev_states.get(pid)
            if prev is None:
                # New contact appeared — send their current state as events.
                evt_type = "started" if state["typing"] else "stopped"
                events.append(
                    {
                        "type": evt_type,
                        "person_id": pid,
                        "name": state["name"],
                        "service": state["service"],
                        "ts": state["updated_ts"],
                    }
                )
                if state["online"]:
                    events.append(
                        {
                            "type": "online",
                            "person_id": pid,
                            "name": state["name"],
                            "service": state["service"],
                            "online": True,
                            "ts": state["online_ts"],
                        }
                    )
            else:
                if prev["typing"] != state["typing"]:
                    evt_type = "started" if state["typing"] else "stopped"
                    events.append(
                        {
                            "type": evt_type,
                            "person_id": pid,
                            "name": state["name"],
                            "service": state["service"],
                            "ts": state["updated_ts"],
                        }
                    )
                elif (
                    not state["typing"]
                    and state.get("started_ts")
                    and state["started_ts"] != prev.get("started_ts", 0)
                ):
                    # A complete start→stop cycle happened between polls.
                    # Emit both events so the frontend can render it
                    # (and classify short cycles as erasure).
                    events.append(
                        {
                            "type": "started",
                            "person_id": pid,
                            "name": state["name"],
                            "service": state["service"],
                            "ts": state["started_ts"],
                        }
                    )
                    events.append(
                        {
                            "type": "stopped",
                            "person_id": pid,
                            "name": state["name"],
                            "service": state["service"],
                            "ts": state["updated_ts"],
                        }
                    )
                if prev["online"] != state["online"]:
                    events.append(
                        {
                            "type": "online",
                            "person_id": pid,
                            "name": state["name"],
                            "service": state["service"],
                            "online": state["online"],
                            "ts": state["online_ts"],
                        }
                    )
                if state["last_message_ts"] and state["last_message_ts"] != prev.get("last_message_ts"):
                    events.append(
                        {
                            "type": "message",
                            "person_id": pid,
                            "name": state["name"],
                            "service": state["service"],
                            "ts": state["last_message_ts"],
                        }
                    )

        prev_states = current_map

        if events:
            await send(
                {
                    "type": "websocket.send",
                    "text": json.dumps({"events": events}),
                }
            )
