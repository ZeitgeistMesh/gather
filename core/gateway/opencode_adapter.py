from __future__ import annotations

import json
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


async def submit_message_detail(
    *, config: dict[str, Any], prompt: str
) -> dict[str, Any]:
    base_url = str(config.get("base_url") or "").strip().rstrip("/")
    session_id = str(config.get("session_id") or "").strip()
    if not base_url or not session_id:
        raise OpenCodeAdapterError("OpenCode base URL and session ID are required.")

    payload = {
        "parts": [
            {
                "type": "text",
                "text": str(prompt or ""),
            }
        ]
    }
    auth = _auth_tuple(config)

    try:
        async with AsyncOpenCodeClient(
            base_url=base_url,
            username=(auth[0] if auth else ""),
            password=(auth[1] if auth else ""),
            timeout=120.0,
        ) as client:
            body = _validate_final_body(
                await client.post_message(session_id=session_id, prompt=prompt)
            )
    except OpenCodeAPIError as exc:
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
    auth = _auth_tuple(config)
    try:
        async with AsyncOpenCodeClient(
            base_url=base_url,
            username=(auth[0] if auth else ""),
            password=(auth[1] if auth else ""),
            timeout=120.0,
        ) as client:
            async for item in client.stream_message(
                session_id=session_id, prompt=prompt
            ):
                event_type = str(item.get("type") or "")
                if event_type == "stream.connected":
                    yield {"type": "status", "name": "connected"}
                    continue
                if event_type == "stream.final":
                    body = _validate_final_body(dict(item.get("body") or {}))
                    parts = list(body.get("parts") or [])
                    yield {
                        "type": "final",
                        "texts": _extract_text_parts(parts),
                        "body": body,
                    }
                    continue
                if event_type == "stream.error":
                    yield {
                        "type": "error",
                        "text": str(item.get("error") or "stream error"),
                    }
                    continue
                if event_type == "message.updated":
                    yield {"type": "status", "name": "message.updated"}
                    continue
                if event_type == "message.part.updated":
                    part = _validate_part(
                        dict((item.get("properties") or {}).get("part") or {})
                    )
                    raw_text = _part_to_raw_text(part)
                    if raw_text:
                        yield {
                            "type": "part",
                            "part_type": str(part.get("type") or ""),
                            "text": raw_text,
                            "part": part,
                        }
                    continue
                if event_type == "message.part.delta":
                    props = dict(item.get("properties") or {})
                    _assert_exact_keys(
                        props,
                        {"sessionID", "messageID", "partID", "field", "delta"},
                        context="event.message.part.delta.properties",
                    )
                    if str(props.get("field") or "") == "text":
                        yield {
                            "type": "delta",
                            "text": str(props.get("delta") or ""),
                        }
    except OpenCodeAPIError as exc:
        raise OpenCodeAdapterError(str(exc)) from exc
