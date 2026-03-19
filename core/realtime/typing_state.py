import time

from django.core.cache import cache

TYPING_TTL_SECONDS = 12
REGISTRY_TTL_SECONDS = 300  # keep contacts in live-state registry for 5 min
PRESENCE_TTL_SECONDS = 300  # contact stays "online" for 5 min after last available signal


def _person_key(user_id, person_id):
    return f"compose:typing:user:{int(user_id)}:person:{int(person_id)}"


def _registry_key(user_id):
    return f"live_state:registry:{int(user_id)}"


def _presence_key(user_id, person_id):
    return f"live_state:presence:{int(user_id)}:{int(person_id)}"


def _message_key(user_id, person_id):
    return f"live_state:message:{int(user_id)}:{int(person_id)}"


def _update_registry(user_id, person_id):
    key = _registry_key(user_id)
    now_ms = int(time.time() * 1000)
    registry = dict(cache.get(key) or {})
    registry[str(int(person_id))] = now_ms
    cutoff = now_ms - REGISTRY_TTL_SECONDS * 1000
    registry = {k: v for k, v in registry.items() if v > cutoff}
    cache.set(key, registry, timeout=REGISTRY_TTL_SECONDS * 2)


def get_all_typing_states(user_id):
    key = _registry_key(user_id)
    registry = dict(cache.get(key) or {})
    now_ms = int(time.time() * 1000)
    cutoff = now_ms - REGISTRY_TTL_SECONDS * 1000
    result = []
    for person_id_str, last_ts in registry.items():
        if last_ts < cutoff:
            continue
        state = get_person_typing_state(user_id=user_id, person_id=int(person_id_str))
        result.append({"person_id": int(person_id_str), **state})
    return result


def set_person_typing_state(
    *,
    user_id,
    person_id,
    started,
    source_service="",
    display_name="",
):
    if not user_id or not person_id:
        return
    _update_registry(user_id, person_id)
    now_ms = int(time.time() * 1000)
    key = _person_key(user_id, person_id)
    prev = dict(cache.get(key) or {})
    state = {
        "typing": bool(started),
        "source_service": str(source_service or ""),
        "display_name": str(display_name or ""),
        "updated_ts": now_ms,
        "expires_ts": (now_ms + (TYPING_TTL_SECONDS * 1000) if started else now_ms),
        # Track the most recent started-ts so the WS poll can detect
        # start→stop cycles that complete between two polls (< 500ms).
        "started_ts": now_ms if started else int(prev.get("started_ts") or 0),
    }
    cache.set(
        key,
        state,
        timeout=max(TYPING_TTL_SECONDS * 2, 30),
    )


def get_person_typing_state(*, user_id, person_id):
    if not user_id or not person_id:
        return {
            "typing": False,
            "source_service": "",
            "display_name": "",
            "updated_ts": 0,
            "expires_ts": 0,
            "started_ts": 0,
            "online": False,
            "online_ts": 0,
            "last_message_ts": 0,
        }

    key = _person_key(user_id, person_id)
    state = dict(cache.get(key) or {})
    if not state:
        return {
            "typing": False,
            "source_service": "",
            "display_name": "",
            "updated_ts": 0,
            "expires_ts": 0,
            "started_ts": 0,
            "online": False,
            "online_ts": 0,
            "last_message_ts": 0,
        }

    now_ms = int(time.time() * 1000)
    is_typing = bool(state.get("typing"))
    expires_ts = int(state.get("expires_ts") or 0)
    if is_typing and expires_ts and now_ms > expires_ts:
        state["typing"] = False
        state["updated_ts"] = now_ms
        cache.set(key, state, timeout=max(TYPING_TTL_SECONDS * 2, 30))

    presence = dict(cache.get(_presence_key(user_id, person_id)) or {})
    message = dict(cache.get(_message_key(user_id, person_id)) or {})

    return {
        "typing": bool(state.get("typing")),
        "source_service": str(state.get("source_service") or ""),
        "display_name": str(state.get("display_name") or ""),
        "updated_ts": int(state.get("updated_ts") or 0),
        "expires_ts": int(state.get("expires_ts") or 0),
        "started_ts": int(state.get("started_ts") or 0),
        "online": bool(presence.get("online")),
        "online_ts": int(presence.get("updated_ts") or 0),
        "last_message_ts": int(message.get("last_message_ts") or 0),
    }


def set_person_online(*, user_id, person_id, online, source_service=""):
    """Record a contact's online/offline presence state."""
    if not user_id or not person_id:
        return
    _update_registry(user_id, person_id)
    now_ms = int(time.time() * 1000)
    ttl = PRESENCE_TTL_SECONDS if online else 30
    cache.set(
        _presence_key(user_id, person_id),
        {
            "online": bool(online),
            "updated_ts": now_ms,
            "source_service": str(source_service or ""),
        },
        timeout=ttl * 2,
    )


def record_person_message(*, user_id, person_id, source_service=""):
    """Record that an inbound message was received from a contact."""
    if not user_id or not person_id:
        return
    _update_registry(user_id, person_id)
    now_ms = int(time.time() * 1000)
    cache.set(
        _message_key(user_id, person_id),
        {
            "last_message_ts": now_ms,
            "source_service": str(source_service or ""),
        },
        timeout=REGISTRY_TTL_SECONDS * 2,
    )
