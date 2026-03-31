import time
import asyncio
from urllib.parse import urlparse

from asgiref.sync import sync_to_async
from django.utils import timezone
import httpx
from openai import AsyncOpenAI

from core.models import AI, AIRunLog

# Module-level pool of persistent httpx clients, keyed by (base_url, api_key).
# Created lazily on first use; reused across calls to avoid per-call TCP/TLS
# overhead.  Each client uses httpx's default connection pool (10 keep-alive
# connections per host).
_http_clients: dict[tuple[str, str], httpx.AsyncClient] = {}


def _get_http_client(base_url: str, api_key: str) -> httpx.AsyncClient:
    """Return a cached AsyncClient for *base_url*/*api_key*, creating if needed."""
    key = (base_url, api_key)
    if key not in _http_clients:
        _http_clients[key] = httpx.AsyncClient(timeout=60)
    return _http_clients[key]


def _prompt_metrics(prompt: list[dict]) -> tuple[int, int]:
    rows = list(prompt or [])
    message_count = len(rows)
    prompt_chars = 0
    for row in rows:
        content = ""
        if isinstance(row, dict):
            content = str(row.get("content") or "")
        else:
            content = str(row or "")
        prompt_chars += len(content)
    return message_count, prompt_chars


def _completion_endpoint_candidates(base_url: str) -> list[str]:
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return []
    parsed = urlparse(base)
    path = str(parsed.path or "").rstrip("/")
    if path.endswith("/chat/completions"):
        return [base]

    roots = [base]
    if path.endswith("/v1"):
        parent = base[: -len("/v1")]
        if parent:
            roots.append(parent)
    if path.endswith("/api/v1"):
        parent = base[: -len("/v1")]
        if parent:
            roots.append(parent)
        parent2 = base[: -len("/api/v1")]
        if parent2:
            roots.append(parent2)

    candidates = []
    for root in roots:
        root = str(root or "").rstrip("/")
        if not root:
            continue
        candidates.append(f"{root}/chat/completions")
        candidates.append(f"{root}/v1/chat/completions")
        candidates.append(f"{root}/completions")
        candidates.append(f"{root}/v1/completions")

    ordered = []
    for candidate in candidates:
        if candidate not in ordered:
            ordered.append(candidate)
    return ordered


def _models_endpoint_candidates(base_url: str) -> list[str]:
    return [
        candidate.replace("/chat/completions", "/models")
        for candidate in _completion_endpoint_candidates(base_url)
        if "/chat/completions" in candidate
    ]


def _normalize_model_token(value: str) -> str:
    text = str(value or "").strip().lower()
    return "".join(ch for ch in text if ch.isalnum() or ch == "/")


def _extract_provider_model_ids(payload) -> list[str]:
    rows = []
    if isinstance(payload, dict):
        rows = list(payload.get("data") or payload.get("models") or [])
    elif isinstance(payload, list):
        rows = list(payload)
    values = []
    seen = set()
    for row in rows:
        if isinstance(row, str):
            candidate = str(row or "").strip()
        elif isinstance(row, dict):
            candidate = str(row.get("id") or row.get("model") or "").strip()
        else:
            candidate = ""
        if not candidate:
            continue
        lowered = candidate.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        values.append(candidate)
    return values


async def fetch_provider_models(base_url: str, api_key: str) -> list[str]:
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return []
    http_client = _get_http_client(base, str(api_key or ""))
    headers = {"User-Agent": "Mozilla/5.0"}
    if str(api_key or "").strip():
        headers["Authorization"] = f"Bearer {str(api_key or '').strip()}"
    last_error = None
    for endpoint in _models_endpoint_candidates(base):
        try:
            resp = await http_client.get(endpoint, headers=headers)
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            models = _extract_provider_model_ids(resp.json())
            if models:
                return models
        except Exception as exc:
            last_error = exc
            continue
    if last_error is not None:
        raise last_error
    return []


async def _resolve_provider_model_alias(
    http_client: httpx.AsyncClient,
    base_url: str,
    model_name: str,
    api_key: str = "",
) -> str:
    wanted = _normalize_model_token(model_name)
    if not wanted:
        return ""
    headers = {"User-Agent": "Mozilla/5.0"}
    if str(api_key or "").strip():
        headers["Authorization"] = f"Bearer {str(api_key or '').strip()}"
    for endpoint in _models_endpoint_candidates(base_url):
        try:
            resp = await http_client.get(endpoint, headers=headers)
            if resp.status_code != 200:
                continue
            for candidate in _extract_provider_model_ids(resp.json()):
                if _normalize_model_token(candidate) == wanted:
                    return candidate
        except Exception:
            continue
    return ""


async def run_prompt(
    prompt: list[dict],
    ai: AI,
    operation: str = "",
):
    started_monotonic = time.perf_counter()
    message_count, prompt_chars = _prompt_metrics(prompt)
    run_log = await sync_to_async(AIRunLog.objects.create)(
        user=ai.user,
        ai=ai,
        operation=str(operation or "").strip(),
        model=str(ai.model or ""),
        base_url=str(ai.base_url or ""),
        status="running",
        message_count=message_count,
        prompt_chars=prompt_chars,
    )
    base_url = str(ai.base_url or "").strip().rstrip("/")
    use_direct_http = bool(base_url)
    client = None
    if not use_direct_http:
        client = AsyncOpenAI(api_key=ai.api_key)

    async def _run_via_direct_http() -> str:
        selected_model = str(ai.model or "").strip()
        payload = {
            "model": selected_model,
            "messages": prompt,
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {ai.api_key}",
        }
        retry_statuses = {429, 502, 503, 504}
        max_attempts = 3
        backoff_seconds = [0.8, 1.6, 3.2]
        last_exc = None
        http_client = _get_http_client(base_url, str(ai.api_key or ""))
        resp = None
        endpoint_candidates = _completion_endpoint_candidates(base_url)
        for endpoint in endpoint_candidates:
            resp = None
            last_exc = None
            for attempt in range(max_attempts):
                try:
                    resp = await http_client.post(
                        endpoint,
                        json=payload,
                        headers=headers,
                    )
                    if resp.status_code == 404 and payload.get("model"):
                        alias = await _resolve_provider_model_alias(
                            http_client,
                            base_url,
                            str(payload.get("model") or ""),
                            str(ai.api_key or ""),
                        )
                        if alias and alias != str(payload.get("model") or ""):
                            payload["model"] = alias
                            resp = await http_client.post(
                                endpoint,
                                json=payload,
                                headers=headers,
                            )
                    if resp.status_code == 404:
                        break
                    if resp.status_code in retry_statuses and attempt < (
                        max_attempts - 1
                    ):
                        await asyncio.sleep(backoff_seconds[attempt])
                        continue
                    resp.raise_for_status()
                    break
                except (
                    httpx.ReadTimeout,
                    httpx.ConnectTimeout,
                    httpx.NetworkError,
                ) as exc:
                    last_exc = exc
                    if attempt < (max_attempts - 1):
                        await asyncio.sleep(backoff_seconds[attempt])
                        continue
                    raise
            if resp is not None and resp.status_code != 404:
                break
        if last_exc is not None and resp is None:
            raise last_exc
        if resp is None and endpoint_candidates:
            raise httpx.HTTPStatusError(
                f"No OpenAI-compatible endpoint found under {base_url}.",
                request=httpx.Request("POST", endpoint_candidates[0]),
                response=httpx.Response(
                    404, request=httpx.Request("POST", endpoint_candidates[0])
                ),
            )
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise ValueError("Provider returned no choices")
        message = choices[0].get("message") or {}
        return str(message.get("content") or "")

    try:
        if use_direct_http:
            content = await _run_via_direct_http()
        else:
            response = await client.chat.completions.create(
                model=ai.model,
                messages=prompt,
            )
            content = response.choices[0].message.content
        duration_ms = int((time.perf_counter() - started_monotonic) * 1000)
        await sync_to_async(AIRunLog.objects.filter(id=run_log.id).update)(
            status="ok",
            response_chars=len(str(content or "")),
            finished_at=timezone.now(),
            duration_ms=duration_ms,
            error="",
        )
        return content
    except Exception as exc:
        duration_ms = int((time.perf_counter() - started_monotonic) * 1000)
        await sync_to_async(AIRunLog.objects.filter(id=run_log.id).update)(
            status="failed",
            finished_at=timezone.now(),
            duration_ms=duration_ms,
            error=str(exc),
        )
        raise
