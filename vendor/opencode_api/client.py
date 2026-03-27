from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any

import httpx


class OpenCodeAPIError(RuntimeError):
    pass


def _parse_json_prefix(raw_text: str) -> Any:
    text = str(raw_text or "").lstrip()
    if not text:
        raise ValueError("empty response")
    decoder = json.JSONDecoder()
    body, _end = decoder.raw_decode(text)
    return body


class AsyncOpenCodeClient:
    def __init__(
        self,
        *,
        base_url: str,
        username: str = "",
        password: str = "",
        timeout: float = 120.0,
    ):
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.username = str(username or "").strip()
        self.password = str(password or "").strip()
        self.timeout = float(timeout)
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self):
        self._client = httpx.AsyncClient(timeout=self.timeout)
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.username and self.password:
            token = base64.b64encode(
                f"{self.username}:{self.password}".encode("utf-8")
            ).decode("ascii")
            headers["Authorization"] = f"Basic {token}"
        return headers

    async def post_message(self, *, session_id: str, prompt: str) -> dict[str, Any]:
        if self._client is None:
            raise OpenCodeAPIError("Client is not open")
        session = str(session_id or "").strip()
        if not self.base_url or not session:
            raise OpenCodeAPIError("OpenCode base URL and session ID are required.")
        payload = {
            "parts": [
                {
                    "type": "text",
                    "text": str(prompt or ""),
                }
            ]
        }
        response = None
        last_exc: Exception | None = None
        retry_delays = (0.35, 0.8, 1.5, 2.5, 4.0)
        for attempt, delay in enumerate(retry_delays, start=1):
            try:
                response = await self._client.post(
                    f"{self.base_url}/session/{session}/message",
                    json=payload,
                    headers=self._headers(),
                )
                response.raise_for_status()
                break
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in {429, 502, 503, 504} and attempt < len(
                    retry_delays
                ):
                    last_exc = exc
                    await asyncio.sleep(delay)
                    continue
                raise OpenCodeAPIError(
                    f"OpenCode returned HTTP {exc.response.status_code}."
                ) from exc
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt == len(retry_delays):
                    break
                await asyncio.sleep(delay)
        if response is None:
            raise OpenCodeAPIError(f"OpenCode request failed: {last_exc}")

        try:
            body = _parse_json_prefix(response.text)
        except ValueError as exc:
            raise OpenCodeAPIError("OpenCode returned invalid JSON.") from exc
        if not isinstance(body, dict):
            raise OpenCodeAPIError("OpenCode returned an unexpected response shape.")
        return body

    async def create_session(self, *, directory: str = "/code") -> dict[str, Any]:
        if self._client is None:
            raise OpenCodeAPIError("Client is not open")
        payload = {"directory": str(directory or "/code")}
        try:
            response = await self._client.post(
                f"{self.base_url}/session",
                json=payload,
                headers=self._headers(),
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise OpenCodeAPIError(
                f"OpenCode returned HTTP {exc.response.status_code}."
            ) from exc
        except httpx.HTTPError as exc:
            raise OpenCodeAPIError(f"OpenCode request failed: {exc}") from exc
        try:
            body = _parse_json_prefix(response.text)
        except ValueError as exc:
            raise OpenCodeAPIError("OpenCode returned invalid JSON.") from exc
        if not isinstance(body, dict):
            raise OpenCodeAPIError("OpenCode returned an unexpected response shape.")
        return body

    async def stream_message(self, *, session_id: str, prompt: str):
        session = str(session_id or "").strip()
        if not self.base_url or not session:
            raise OpenCodeAPIError("OpenCode base URL and session ID are required.")

        started_ms = int(time.time() * 1000)
        queue: asyncio.Queue = asyncio.Queue()
        stop_event = asyncio.Event()
        active_message_id = {"value": ""}

        async def _reader():
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as stream_client:
                    async with stream_client.stream(
                        "GET",
                        f"{self.base_url}/event",
                        headers={**self._headers(), "Accept": "text/event-stream"},
                    ) as response:
                        response.raise_for_status()
                        await queue.put({"type": "stream.connected"})
                        async for line in response.aiter_lines():
                            if stop_event.is_set():
                                break
                            line = str(line or "").strip()
                            if not line.startswith("data:"):
                                continue
                            raw = line[5:].strip()
                            if not raw:
                                continue
                            try:
                                payload = json.loads(raw)
                            except Exception:
                                continue
                            event_type = str(payload.get("type") or "")
                            props = dict(payload.get("properties") or {})
                            info = dict(props.get("info") or {})
                            part = dict(props.get("part") or {})
                            payload_session = (
                                str(info.get("sessionID") or "")
                                or str(props.get("sessionID") or "")
                                or str(part.get("sessionID") or "")
                            )
                            if payload_session != session:
                                continue
                            if event_type == "message.updated":
                                created = int(
                                    dict(info.get("time") or {}).get("created") or 0
                                )
                                if (
                                    str(info.get("role") or "") == "assistant"
                                    and created >= started_ms
                                ):
                                    if not active_message_id["value"]:
                                        active_message_id["value"] = str(
                                            info.get("id") or ""
                                        )
                                    if (
                                        str(info.get("id") or "")
                                        == active_message_id["value"]
                                    ):
                                        await queue.put(payload)
                                continue
                            message_id = str(
                                part.get("messageID") or props.get("messageID") or ""
                            )
                            if (
                                active_message_id["value"]
                                and message_id == active_message_id["value"]
                            ):
                                await queue.put(payload)
            except Exception as exc:
                if not stop_event.is_set():
                    await queue.put({"type": "stream.warning", "error": str(exc)})

        async def _poster():
            try:
                async with AsyncOpenCodeClient(
                    base_url=self.base_url,
                    username=self.username,
                    password=self.password,
                    timeout=self.timeout,
                ) as post_client:
                    body = await post_client.post_message(
                        session_id=session, prompt=prompt
                    )
                await queue.put({"type": "stream.final", "body": body})
            except Exception as exc:
                await queue.put({"type": "stream.error", "error": str(exc)})
            finally:
                stop_event.set()

        reader_task = asyncio.create_task(_reader())
        poster_task = asyncio.create_task(_poster())
        try:
            while True:
                item = await queue.get()
                yield item
                if item.get("type") == "stream.final":
                    break
        finally:
            stop_event.set()
            for task in (reader_task, poster_task):
                task.cancel()
            for task in (reader_task, poster_task):
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
