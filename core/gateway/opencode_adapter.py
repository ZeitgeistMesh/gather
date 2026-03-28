from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from vendor.opencode_api import AsyncOpenCodeClient, OpenCodeAPIError


class OpenCodeAdapterError(RuntimeError):
    pass


def _assert_exact_keys(value: dict[str, Any], allowed: set[str], *, context: str):
    actual = set(value.keys())
    extra = sorted(actual - allowed)
    if extra:
        raise OpenCodeAdapterError(f"Unexpected keys in {context}: {', '.join(extra)}")


def _validate_token_payload(payload: dict[str, Any], *, context: str):
    _assert_exact_keys(
        payload, {"total", "input", "output", "reasoning", "cache"}, context=context
    )
    cache = dict(payload.get("cache") or {})
    _assert_exact_keys(cache, {"read", "write"}, context=f"{context}.cache")


def _validate_part(part: dict[str, Any]) -> dict[str, Any]:
    part_type = str(part.get("type") or "").strip().lower()
    common = {"id", "sessionID", "messageID", "type"}
    if part_type == "step-start":
        _assert_exact_keys(part, common, context="part.step-start")
        return part
    if part_type == "step-finish":
        _assert_exact_keys(
            part, common | {"reason", "cost", "tokens"}, context="part.step-finish"
        )
        _validate_token_payload(
            dict(part.get("tokens") or {}), context="part.step-finish.tokens"
        )
        return part
    if part_type in {"text", "reasoning"}:
        _assert_exact_keys(
            part, common | {"text", "time", "metadata"}, context=f"part.{part_type}"
        )
        return part
    if part_type == "tool":
        _assert_exact_keys(
            part,
            common | {"callID", "tool", "state", "metadata"},
            context="part.tool",
        )
        return part
    raise OpenCodeAdapterError(
        f"Unsupported OpenCode part type: {part_type or 'unknown'}"
    )


def _validate_final_body(body: dict[str, Any]) -> dict[str, Any]:
    _assert_exact_keys(body, {"info", "parts"}, context="final.body")
    info = dict(body.get("info") or {})
    _assert_exact_keys(
        info,
        {
            "role",
            "time",
            "parentID",
            "modelID",
            "providerID",
            "mode",
            "agent",
            "path",
            "cost",
            "tokens",
            "finish",
            "id",
            "sessionID",
        },
        context="final.body.info",
    )
    _validate_token_payload(
        dict(info.get("tokens") or {}), context="final.body.info.tokens"
    )
    parts = [_validate_part(dict(part or {})) for part in list(body.get("parts") or [])]
    body["parts"] = parts
    return body


def normalize_message_body(message: dict[str, Any]) -> dict[str, Any]:
    body = dict(message or {})
    info = dict(body.get("info") or {})
    body["info"] = {
        "role": str(info.get("role") or "").strip(),
        "id": str(info.get("id") or "").strip(),
        "sessionID": str(info.get("sessionID") or "").strip(),
        "parentID": str(info.get("parentID") or "").strip(),
        "time": dict(info.get("time") or {}),
    }
    body["parts"] = [dict(part or {}) for part in list(body.get("parts") or [])]
    return body


def _part_key(part: dict[str, Any], index: int) -> str:
    return str(part.get("id") or "").strip() or f"idx:{index}"


def iter_message_events(
    previous: dict[str, Any] | None, current: dict[str, Any]
) -> list[dict[str, Any]]:
    current_body = normalize_message_body(current)
    previous_body = normalize_message_body(previous or {}) if previous else None
    previous_parts = {
        _part_key(part, index): dict(part or {})
        for index, part in enumerate(list((previous_body or {}).get("parts") or []))
    }
    events: list[dict[str, Any]] = []
    for index, part in enumerate(list(current_body.get("parts") or [])):
        part_payload = dict(part or {})
        part_type = str(part_payload.get("type") or "").strip().lower()
        key = _part_key(part_payload, index)
        previous_part = previous_parts.get(key)
        if part_type == "text":
            previous_text = str(dict(previous_part or {}).get("text") or "")
            current_text = str(part_payload.get("text") or "")
            if current_text == previous_text:
                continue
            delta_text = current_text
            if previous_text and current_text.startswith(previous_text):
                delta_text = current_text[len(previous_text) :]
            if delta_text:
                events.append(
                    {
                        "type": "delta",
                        "text": delta_text,
                        "part_type": "text",
                        "part": part_payload,
                    }
                )
            continue
        current_signature = json.dumps(part_payload, sort_keys=True, ensure_ascii=True)
        previous_signature = ""
        if previous_part:
            previous_signature = json.dumps(
                dict(previous_part or {}), sort_keys=True, ensure_ascii=True
            )
        if current_signature == previous_signature:
            continue
        events.append(
            {
                "type": "part",
                "part_type": part_type,
                "text": _part_to_raw_text(part_payload),
                "part": part_payload,
            }
        )
    return events


async def create_session(*, config: dict[str, Any]) -> dict[str, Any]:
    base_url = str(config.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        raise OpenCodeAdapterError("OpenCode base URL is required.")
    auth = _auth_tuple(config)
    try:
        async with AsyncOpenCodeClient(
            base_url=base_url,
            username=(auth[0] if auth else ""),
            password=(auth[1] if auth else ""),
            timeout=120.0,
        ) as client:
            return await client.create_session(directory="/code/xf")
    except OpenCodeAPIError as exc:
        raise OpenCodeAdapterError(str(exc)) from exc


async def list_permissions(*, config: dict[str, Any]) -> list[dict[str, Any]]:
    base_url = str(config.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        raise OpenCodeAdapterError("OpenCode base URL is required.")
    auth = _auth_tuple(config)
    try:
        async with AsyncOpenCodeClient(
            base_url=base_url,
            username=(auth[0] if auth else ""),
            password=(auth[1] if auth else ""),
            timeout=120.0,
        ) as client:
            response = await client._client.get(
                f"{base_url}/permission",
                headers=client._headers(),
            )
            response.raise_for_status()
            body = json.loads(response.text)
            if not isinstance(body, list):
                raise OpenCodeAdapterError(
                    "OpenCode permissions response was not a list."
                )
            return [dict(item or {}) for item in body]
    except Exception as exc:
        raise OpenCodeAdapterError(
            f"OpenCode permissions request failed: {exc}"
        ) from exc


async def list_session_messages(*, config: dict[str, Any]) -> list[dict[str, Any]]:
    base_url = str(config.get("base_url") or "").strip().rstrip("/")
    session_id = str(config.get("session_id") or "").strip()
    if not base_url or not session_id:
        raise OpenCodeAdapterError("OpenCode base URL and session ID are required.")
    auth = _auth_tuple(config)
    try:
        async with AsyncOpenCodeClient(
            base_url=base_url,
            username=(auth[0] if auth else ""),
            password=(auth[1] if auth else ""),
            timeout=120.0,
        ) as client:
            response = await client._client.get(
                f"{base_url}/session/{session_id}/message",
                headers=client._headers(),
            )
            response.raise_for_status()
            body = json.loads(response.text)
            if not isinstance(body, list):
                raise OpenCodeAdapterError(
                    "OpenCode session messages response was not a list."
                )
            return [dict(item or {}) for item in body]
    except Exception as exc:
        raise OpenCodeAdapterError(
            f"OpenCode session messages request failed: {exc}"
        ) from exc


async def list_sessions(*, config: dict[str, Any]) -> list[dict[str, Any]]:
    base_url = str(config.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        raise OpenCodeAdapterError("OpenCode base URL is required.")
    auth = _auth_tuple(config)
    try:
        async with AsyncOpenCodeClient(
            base_url=base_url,
            username=(auth[0] if auth else ""),
            password=(auth[1] if auth else ""),
            timeout=120.0,
        ) as client:
            response = await client._client.get(
                f"{base_url}/session",
                headers=client._headers(),
            )
            response.raise_for_status()
            body = json.loads(response.text)
            if not isinstance(body, list):
                raise OpenCodeAdapterError("OpenCode sessions response was not a list.")
            return [dict(item or {}) for item in body]
    except Exception as exc:
        raise OpenCodeAdapterError(f"OpenCode sessions request failed: {exc}") from exc


async def list_sessions_deep(*, config: dict[str, Any]) -> list[dict[str, Any]]:
    base_url = str(config.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        raise OpenCodeAdapterError("OpenCode base URL is required.")
    auth = _auth_tuple(config)
    try:
        async with AsyncOpenCodeClient(
            base_url=base_url,
            username=(auth[0] if auth else ""),
            password=(auth[1] if auth else ""),
            timeout=120.0,
        ) as client:
            roots = await list_sessions(config=config)
            ordered: list[dict[str, Any]] = []
            seen_ids: set[str] = set()

            def _remember(row: dict[str, Any]):
                current = dict(row or {})
                session_id = str(
                    current.get("id") or current.get("sessionID") or ""
                ).strip()
                if not session_id or session_id in seen_ids:
                    return False
                seen_ids.add(session_id)
                ordered.append(current)
                return True

            async def _walk_children(session_id: str):
                response = await client._client.get(
                    f"{base_url}/session/{session_id}/children",
                    headers=client._headers(),
                )
                response.raise_for_status()
                body = json.loads(response.text)
                if not isinstance(body, list):
                    raise OpenCodeAdapterError(
                        "OpenCode session children response was not a list."
                    )
                for item in body:
                    child = dict(item or {})
                    child_id = str(
                        child.get("id") or child.get("sessionID") or ""
                    ).strip()
                    inserted = _remember(child)
                    if inserted and child_id:
                        await _walk_children(child_id)

            for row in roots:
                current = dict(row or {})
                session_id = str(
                    current.get("id") or current.get("sessionID") or ""
                ).strip()
                inserted = _remember(current)
                if inserted and session_id:
                    await _walk_children(session_id)
            return ordered
    except OpenCodeAdapterError:
        raise
    except Exception as exc:
        raise OpenCodeAdapterError(
            f"OpenCode deep session request failed: {exc}"
        ) from exc


async def fetch_session_detail(
    *, config: dict[str, Any], session_id: str
) -> dict[str, Any]:
    base_url = str(config.get("base_url") or "").strip().rstrip("/")
    session = str(session_id or config.get("session_id") or "").strip()
    if not base_url or not session:
        raise OpenCodeAdapterError("OpenCode base URL and session ID are required.")
    auth = _auth_tuple(config)
    try:
        async with AsyncOpenCodeClient(
            base_url=base_url,
            username=(auth[0] if auth else ""),
            password=(auth[1] if auth else ""),
            timeout=120.0,
        ) as client:
            response = await client._client.get(
                f"{base_url}/session/{session}",
                headers=client._headers(),
            )
            response.raise_for_status()
            body = json.loads(response.text)
            if not isinstance(body, dict):
                raise OpenCodeAdapterError(
                    "OpenCode session detail response was not an object."
                )
            return body
    except Exception:
        messages = await list_session_messages(config={**config, "session_id": session})
        preview = ""
        for row in messages:
            info = dict((row or {}).get("info") or {})
            if str(info.get("role") or "").strip() != "user":
                continue
            parts = list((row or {}).get("parts") or [])
            texts = _extract_text_parts(parts)
            if texts:
                preview = str(texts[0] or "").strip()
                break
        return {
            "id": session,
            "name": preview[:120] or session,
            "source": "messages_fallback",
        }


async def list_available_models(*, config: dict[str, Any]) -> list[dict[str, Any]]:
    base_url = str(config.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        raise OpenCodeAdapterError("OpenCode base URL is required.")
    auth = _auth_tuple(config)
    try:
        async with AsyncOpenCodeClient(
            base_url=base_url,
            username=(auth[0] if auth else ""),
            password=(auth[1] if auth else ""),
            timeout=120.0,
        ) as client:
            response = await client._client.get(
                f"{base_url}/config",
                headers=client._headers(),
            )
            response.raise_for_status()
            body = json.loads(response.text)
    except Exception as exc:
        raise OpenCodeAdapterError(
            f"OpenCode available models request failed: {exc}"
        ) from exc
    if not isinstance(body, dict):
        raise OpenCodeAdapterError("OpenCode config response was not an object.")
    providers = dict(body.get("provider") or {})
    rows: list[dict[str, Any]] = []
    for provider_id, provider in providers.items():
        provider_payload = dict(provider or {})
        provider_name = str(provider_payload.get("name") or provider_id or "").strip()
        models = dict(provider_payload.get("models") or {})
        for model_id, model in models.items():
            model_payload = dict(model or {})
            model_name = str(model_payload.get("name") or model_id or "").strip()
            rows.append(
                {
                    "provider_id": str(provider_id or "").strip(),
                    "provider_name": provider_name,
                    "model_id": str(model_id or "").strip(),
                    "model_name": model_name,
                    "display_name": model_name or str(model_id or "").strip(),
                }
            )
    rows.sort(
        key=lambda item: (
            str(item.get("provider_name") or "").lower(),
            str(item.get("display_name") or "").lower(),
            str(item.get("model_id") or "").lower(),
        )
    )
    return rows


async def reply_permission(
    *,
    config: dict[str, Any],
    session_id: str,
    permission_id: str,
    response_value: str,
) -> dict[str, Any]:
    base_url = str(config.get("base_url") or "").strip().rstrip("/")
    auth = _auth_tuple(config)
    try:
        async with AsyncOpenCodeClient(
            base_url=base_url,
            username=(auth[0] if auth else ""),
            password=(auth[1] if auth else ""),
            timeout=120.0,
        ) as client:
            response = await client._client.post(
                f"{base_url}/session/{session_id}/permissions/{permission_id}",
                json={"response": str(response_value)},
                headers=client._headers(),
            )
            response.raise_for_status()
            body = json.loads(response.text)
            if not isinstance(body, (dict, bool)):
                raise OpenCodeAdapterError(
                    "OpenCode permission reply response had an unexpected shape."
                )
            return body
    except Exception as exc:
        raise OpenCodeAdapterError(f"OpenCode permission reply failed: {exc}") from exc


def _auth_tuple(config: dict[str, Any]) -> tuple[str, str] | None:
    username = str(config.get("username") or "").strip()
    password = str(config.get("password") or "").strip()
    if username and password:
        return username, password
    return None


def _extract_text_parts(parts: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for part in parts or []:
        if not isinstance(part, dict):
            continue
        for key in ("text", "content", "message"):
            value = str(part.get(key) or "").strip()
            if value:
                out.append(value)
                break
    return out


def _message_payload(*, prompt: str, config: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "parts": [
            {
                "type": "text",
                "text": str(prompt or ""),
            }
        ]
    }
    model_id = str(config.get("model_id") or "").strip()
    provider_id = str(config.get("provider_id") or "").strip()
    if model_id:
        payload["modelID"] = model_id
    if provider_id:
        payload["providerID"] = provider_id
    return payload


async def submit_message_detail(
    *, config: dict[str, Any], prompt: str
) -> dict[str, Any]:
    base_url = str(config.get("base_url") or "").strip().rstrip("/")
    session_id = str(config.get("session_id") or "").strip()
    if not base_url or not session_id:
        raise OpenCodeAdapterError("OpenCode base URL and session ID are required.")

    payload = _message_payload(prompt=prompt, config=config)
    auth = _auth_tuple(config)

    try:
        async with AsyncOpenCodeClient(
            base_url=base_url,
            username=(auth[0] if auth else ""),
            password=(auth[1] if auth else ""),
            timeout=120.0,
        ) as client:
            response = await client._client.post(
                f"{base_url}/session/{session_id}/message",
                json=payload,
                headers=client._headers(),
            )
            response.raise_for_status()
            body = _validate_final_body(json.loads(response.text))
    except Exception as exc:
        raise OpenCodeAdapterError(str(exc)) from exc

    parts = list(body.get("parts") or []) if isinstance(body, dict) else []
    text_parts = _extract_text_parts(parts)
    return {"body": body, "parts": parts, "texts": text_parts}


async def submit_message(*, config: dict[str, Any], prompt: str) -> list[str]:
    detail = await submit_message_detail(config=config, prompt=prompt)
    body = detail.get("body")
    text_parts = list(detail.get("texts") or [])
    if text_parts:
        return text_parts
    if isinstance(body, dict):
        return [json.dumps(body, ensure_ascii=True)[:4000]]
    return [str(body)[:4000]]


def _part_to_raw_text(part: dict[str, Any]) -> str:
    part_type = str(part.get("type") or "").strip().lower()
    if part_type == "text":
        return str(part.get("text") or "").strip()
    if part_type == "reasoning":
        return str(part.get("text") or "").strip()
    trimmed = {
        key: value
        for key, value in dict(part or {}).items()
        if key not in {"id", "sessionID", "messageID", "metadata", "time"}
    }
    if not trimmed:
        return ""
    return json.dumps(trimmed, ensure_ascii=True)


async def stream_message(*, config: dict[str, Any], prompt: str):
    base_url = str(config.get("base_url") or "").strip().rstrip("/")
    session_id = str(config.get("session_id") or "").strip()
    if not base_url or not session_id:
        raise OpenCodeAdapterError("OpenCode base URL and session ID are required.")
    if (
        str(config.get("model_id") or "").strip()
        or str(config.get("provider_id") or "").strip()
    ):
        detail = await submit_message_detail(config=config, prompt=prompt)
        yield {
            "type": "final",
            "texts": list(detail.get("texts") or []),
            "body": detail.get("body") or {},
        }
        return
    started_ms = int(time.time() * 1000)
    baseline_assistant_messages: dict[str, dict[str, Any]] = {}
    try:
        for message in await list_session_messages(config=config):
            body = normalize_message_body(dict(message or {}))
            info = dict(body.get("info") or {})
            if str(info.get("role") or "").strip().lower() != "assistant":
                continue
            message_id = str(info.get("id") or "").strip()
            if message_id:
                baseline_assistant_messages[message_id] = body
    except OpenCodeAPIError as exc:
        raise OpenCodeAdapterError(str(exc)) from exc
    except OpenCodeAdapterError:
        pass

    yield {"type": "status", "name": "connected"}
    poster_task = asyncio.create_task(submit_message_detail(config=config, prompt=prompt))
    tracked_messages: dict[str, dict[str, Any]] = {}
    final_detail: dict[str, Any] | None = None
    try:
        while True:
            try:
                messages = await list_session_messages(config=config)
            except OpenCodeAdapterError:
                messages = []
            for message in messages:
                body = normalize_message_body(dict(message or {}))
                info = dict(body.get("info") or {})
                if str(info.get("role") or "").strip().lower() != "assistant":
                    continue
                message_id = str(info.get("id") or "").strip()
                created_ms = int(dict(info.get("time") or {}).get("created") or 0)
                if not message_id:
                    continue
                if message_id in baseline_assistant_messages and created_ms < started_ms:
                    continue
                previous = tracked_messages.get(message_id)
                if previous is None:
                    previous = baseline_assistant_messages.get(message_id)
                for event in iter_message_events(previous, body):
                    yield event
                tracked_messages[message_id] = body
            if poster_task.done():
                final_detail = await poster_task
                break
            await asyncio.sleep(0.5)
    except Exception:
        if not poster_task.done():
            poster_task.cancel()
            try:
                await poster_task
            except asyncio.CancelledError:
                pass
        raise

    body = normalize_message_body(dict((final_detail or {}).get("body") or {}))
    final_message_id = str(dict(body.get("info") or {}).get("id") or "").strip()
    previous = tracked_messages.get(final_message_id)
    if previous is None:
        previous = baseline_assistant_messages.get(final_message_id)
    for event in iter_message_events(previous, body):
        yield event
    parts = list(body.get("parts") or [])
    yield {
        "type": "final",
        "texts": _extract_text_parts(parts),
        "body": body,
    }
