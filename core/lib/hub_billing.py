from __future__ import annotations

import json
import socket
import struct
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.conf import settings


@dataclass
class BillingFeatureGate:
    feature: str
    required_plan: str
    available: bool
    entitled: bool
    reason: str
    plan_code: str
    plan_name: str
    manage_url: str
    trial_active: bool
    trial_ends_at: str
    features: list[str]
    feature_source: dict[str, Any]
    available_addon: dict[str, Any]


def _billing_endpoint() -> str:
    return str(getattr(settings, "HUB_BILLING_INTERNAL_URL", "") or "").strip()


def _usage_endpoint() -> str:
    configured = str(
        getattr(settings, "HUB_BILLING_USAGE_INTERNAL_URL", "") or ""
    ).strip()
    if configured:
        return configured
    endpoint = _billing_endpoint()
    if endpoint.endswith("/internal/entitlements/lookup/"):
        return (
            endpoint[: -len("/internal/entitlements/lookup/")]
            + "/internal/usage/record/"
        )
    return endpoint


def _billing_token() -> str:
    return str(getattr(settings, "HUB_BILLING_INTERNAL_TOKEN", "") or "").strip()


def _socket_path() -> str:
    return str(
        getattr(
            settings,
            "HUB_BILLING_INTERNAL_UWSGI_SOCKET",
            "/run/uwsgi-hub.sock",
        )
        or ""
    ).strip()


def _request_payload(*, username: str = "", email: str = "") -> bytes:
    return json.dumps(
        {
            "username": str(username or "").strip(),
            "email": str(email or "").strip(),
            "app_key": str(
                getattr(
                    settings,
                    "HUB_BILLING_APP_KEY",
                    getattr(settings, "APP_SLUG", "gia"),
                )
                or "gia"
            ).strip(),
            "app_name": str(
                getattr(settings, "APP_NAME", "Gather") or "Gather"
            ).strip(),
            "app_url": str(getattr(settings, "URL", "") or "").strip(),
        }
    ).encode("utf-8")


def _usage_payload(
    *,
    username: str = "",
    email: str = "",
    meter_code: str,
    quantity,
    properties: dict[str, Any] | None = None,
) -> bytes:
    payload = json.loads(
        _request_payload(username=username, email=email).decode("utf-8")
    )
    payload.update(
        {
            "meter_code": str(meter_code or "").strip(),
            "quantity": str(quantity),
            "properties": dict(properties or {}),
        }
    )
    return json.dumps(payload, default=str).encode("utf-8")


def _uwsgi_response(payload: bytes) -> dict[str, Any]:
    if not payload:
        return {"ok": False, "error": "empty_billing_response"}
    header_blob, _, body_blob = payload.partition(b"\r\n\r\n")
    if not body_blob:
        return {"ok": False, "error": "invalid_billing_response"}
    try:
        decoded = json.loads(body_blob.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return {"ok": False, "error": "invalid_billing_response"}
    if not isinstance(decoded, dict):
        return {"ok": False, "error": "invalid_billing_response"}
    status_code = 200
    for line in header_blob.decode("utf-8", "ignore").split("\r\n"):
        if line.lower().startswith("status:"):
            status_text = line.split(":", 1)[1].strip().split(" ", 1)[0]
            try:
                status_code = int(status_text)
            except ValueError:
                status_code = 200
            break
    if status_code >= 400:
        decoded.setdefault("ok", False)
        decoded.setdefault("error", f"http_{status_code}")
    decoded.setdefault("ok", False)
    return decoded


def _fetch_via_uwsgi_socket(*, username: str = "", email: str = "") -> dict[str, Any]:
    token = _billing_token()
    socket_path = _socket_path()
    if not token or not socket_path:
        return {"ok": False, "error": "billing_bridge_unconfigured"}

    body = _request_payload(username=username, email=email)
    env = {
        "REQUEST_METHOD": "POST",
        "SCRIPT_NAME": "",
        "PATH_INFO": "/api/billing/internal/entitlements/lookup/",
        "REQUEST_URI": "/api/billing/internal/entitlements/lookup/",
        "DOCUMENT_URI": "/api/billing/internal/entitlements/lookup/",
        "QUERY_STRING": "",
        "SERVER_NAME": "hub.zm.is",
        "SERVER_PORT": "443",
        "SERVER_PROTOCOL": "HTTP/1.1",
        "REMOTE_ADDR": "127.0.0.1",
        "CONTENT_TYPE": "application/json",
        "CONTENT_LENGTH": str(len(body)),
        "HTTP_HOST": "hub.zm.is",
        "HTTP_CONNECTION": "close",
        "HTTP_X_HUB_BILLING_TOKEN": token,
        "HTTP_X_FORWARDED_PROTO": "https",
    }
    uwsgi_payload = bytearray()
    for key, value in env.items():
        key_bytes = key.encode("utf-8")
        value_bytes = str(value or "").encode("utf-8")
        uwsgi_payload += struct.pack("<H", len(key_bytes))
        uwsgi_payload += key_bytes
        uwsgi_payload += struct.pack("<H", len(value_bytes))
        uwsgi_payload += value_bytes

    client = None
    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(10)
        client.connect(socket_path)
        client.sendall(
            struct.pack("<BHB", 0, len(uwsgi_payload), 0) + uwsgi_payload + body
        )
        chunks: list[bytes] = []
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    except OSError as exc:
        return {"ok": False, "error": str(exc) or exc.__class__.__name__}
    finally:
        try:
            if client is not None:
                client.close()
        except Exception:
            pass

    return _uwsgi_response(b"".join(chunks))


def _record_via_uwsgi_socket(
    *,
    username: str = "",
    email: str = "",
    meter_code: str,
    quantity,
    properties: dict[str, Any] | None = None,
) -> dict[str, Any]:
    token = _billing_token()
    socket_path = _socket_path()
    if not token or not socket_path:
        return {"ok": False, "error": "billing_bridge_unconfigured"}

    body = _usage_payload(
        username=username,
        email=email,
        meter_code=meter_code,
        quantity=quantity,
        properties=properties,
    )
    env = {
        "REQUEST_METHOD": "POST",
        "SCRIPT_NAME": "",
        "PATH_INFO": "/api/billing/internal/usage/record/",
        "REQUEST_URI": "/api/billing/internal/usage/record/",
        "DOCUMENT_URI": "/api/billing/internal/usage/record/",
        "QUERY_STRING": "",
        "SERVER_NAME": "hub.zm.is",
        "SERVER_PORT": "443",
        "SERVER_PROTOCOL": "HTTP/1.1",
        "REMOTE_ADDR": "127.0.0.1",
        "CONTENT_TYPE": "application/json",
        "CONTENT_LENGTH": str(len(body)),
        "HTTP_HOST": "hub.zm.is",
        "HTTP_CONNECTION": "close",
        "HTTP_X_HUB_BILLING_TOKEN": token,
        "HTTP_X_FORWARDED_PROTO": "https",
    }
    uwsgi_payload = bytearray()
    for key, value in env.items():
        key_bytes = key.encode("utf-8")
        value_bytes = str(value or "").encode("utf-8")
        uwsgi_payload += struct.pack("<H", len(key_bytes))
        uwsgi_payload += key_bytes
        uwsgi_payload += struct.pack("<H", len(value_bytes))
        uwsgi_payload += value_bytes

    client = None
    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(10)
        client.connect(socket_path)
        client.sendall(
            struct.pack("<BHB", 0, len(uwsgi_payload), 0) + uwsgi_payload + body
        )
        chunks: list[bytes] = []
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    except OSError as exc:
        return {"ok": False, "error": str(exc) or exc.__class__.__name__}
    finally:
        try:
            if client is not None:
                client.close()
        except Exception:
            pass

    return _uwsgi_response(b"".join(chunks))


def fetch_entitlements_for_identity(
    *, username: str = "", email: str = ""
) -> dict[str, Any]:
    endpoint = _billing_endpoint()
    token = _billing_token()
    if not token:
        return {"ok": False, "error": "billing_bridge_unconfigured"}
    if not endpoint:
        return _fetch_via_uwsgi_socket(username=username, email=email)

    request = Request(
        endpoint,
        data=_request_payload(username=username, email=email),
        headers={
            "Content-Type": "application/json",
            "X-Hub-Billing-Token": token,
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8") or "{}")
    except HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore")
        try:
            payload = json.loads(body or "{}")
        except json.JSONDecodeError:
            payload = {"ok": False, "error": body or f"http_{exc.code}"}
        payload.setdefault("ok", False)
        payload.setdefault("error", f"http_{exc.code}")
        socket_payload = _fetch_via_uwsgi_socket(username=username, email=email)
        return socket_payload if socket_payload.get("ok") else payload
    except (URLError, OSError, TimeoutError) as exc:
        socket_payload = _fetch_via_uwsgi_socket(username=username, email=email)
        if socket_payload.get("ok"):
            return socket_payload
        return {"ok": False, "error": str(exc) or exc.__class__.__name__}
    except json.JSONDecodeError:
        socket_payload = _fetch_via_uwsgi_socket(username=username, email=email)
        return (
            socket_payload
            if socket_payload.get("ok")
            else {"ok": False, "error": "invalid_billing_response"}
        )

    if not isinstance(payload, dict):
        return _fetch_via_uwsgi_socket(username=username, email=email)
    payload.setdefault("ok", False)
    if not payload.get("ok"):
        socket_payload = _fetch_via_uwsgi_socket(username=username, email=email)
        if socket_payload.get("ok"):
            return socket_payload
    return payload


def fetch_entitlements_for_user(user) -> dict[str, Any]:
    return fetch_entitlements_for_identity(
        username=str(getattr(user, "username", "") or "").strip(),
        email=str(getattr(user, "email", "") or "").strip(),
    )


def record_usage_for_user(
    user,
    *,
    meter_code: str,
    quantity=1,
    properties: dict[str, Any] | None = None,
) -> dict[str, Any]:
    token = _billing_token()
    if not token:
        return {"ok": False, "error": "billing_bridge_unconfigured"}
    endpoint = _usage_endpoint()
    username = str(getattr(user, "username", "") or "").strip()
    email = str(getattr(user, "email", "") or "").strip()
    if endpoint:
        request = Request(
            endpoint,
            data=_usage_payload(
                username=username,
                email=email,
                meter_code=meter_code,
                quantity=quantity,
                properties=properties,
            ),
            headers={
                "Content-Type": "application/json",
                "X-Hub-Billing-Token": token,
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=10) as response:
                payload = json.loads(response.read().decode("utf-8") or "{}")
            if isinstance(payload, dict):
                return payload
        except (HTTPError, URLError, OSError, TimeoutError, json.JSONDecodeError):
            pass
    return _record_via_uwsgi_socket(
        username=username,
        email=email,
        meter_code=meter_code,
        quantity=quantity,
        properties=properties,
    )


def feature_gate_for_user(
    user, *, feature: str, required_plan: str
) -> BillingFeatureGate:
    payload = fetch_entitlements_for_user(user)
    entitlements = dict(payload.get("entitlements") or {})
    plan = dict(entitlements.get("plan") or {})
    features = [
        str(item or "").strip()
        for item in (entitlements.get("features") or [])
        if str(item or "").strip()
    ]
    plan_code = str(plan.get("code") or "").strip()
    plan_name = str(plan.get("name") or "").strip()
    manage_url = str(
        entitlements.get("manage_url")
        or "https://hub.zm.is/settings/billing/?workspace=gia"
    ).strip()
    trial_active = bool(entitlements.get("trial_active"))
    trial_ends_at = str(entitlements.get("trial_ends_at") or "").strip()
    feature_sources = dict(entitlements.get("feature_sources") or {})
    available_addons = [
        dict(item)
        for item in (entitlements.get("available_addons") or [])
        if isinstance(item, dict)
    ]
    available_addon = next(
        (
            item
            for item in available_addons
            if str(item.get("feature_code") or "").strip() == feature
        ),
        {},
    )
    if available_addon:
        available_addon = {
            **available_addon,
            "amount_dollars": f"{(int(available_addon.get('amount_cents') or 0) / 100):.2f}",
        }

    available = bool(payload.get("ok"))
    entitled = feature in features
    reason = str(payload.get("error") or "").strip()
    if available and not entitled:
        reason = "feature_not_in_plan"

    return BillingFeatureGate(
        feature=feature,
        required_plan=required_plan,
        available=available,
        entitled=entitled,
        reason=reason,
        plan_code=plan_code,
        plan_name=plan_name,
        manage_url=manage_url,
        trial_active=trial_active,
        trial_ends_at=trial_ends_at,
        features=features,
        feature_source=dict(feature_sources.get(feature) or {}),
        available_addon=available_addon,
    )
