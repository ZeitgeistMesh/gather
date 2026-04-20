from __future__ import annotations

import asyncio
import calendar
import difflib
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from asgiref.sync import sync_to_async
from django.conf import settings
from django.utils import timezone

from core.clients import transport
from core.gateway import opencode_adapter
from core.lib import hub_billing
from core.messaging import ai as ai_runner
from core.models import (
    AI,
    DataEntryDefinition,
    DataEntryEntry,
    DataEntryEntryTag,
    DataEntryFragment,
    GatewayFeedback,
    DataEntryRun,
    Message,
    OpenCodeSessionLink,
    UserGatewayProfile,
    User,
)

logger = logging.getLogger(__name__)


def _timezone_for_user(user):
    timezone_name = str(getattr(user, "timezone", "") or "").strip()
    if timezone_name:
        try:
            return ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            logger.warning(
                "Invalid user timezone %r for user_id=%s",
                timezone_name,
                getattr(user, "id", None),
            )
    return timezone.get_current_timezone()


_OPENCODE_RELAY_TASK = None
_OPENCODE_RELAY_STATE: dict[str, dict] = {}

ACTIVE_RUN_STATUSES = {
    DataEntryRun.Status.COLLECTING,
    DataEntryRun.Status.AI_PREVIEWED,
    DataEntryRun.Status.READY_TO_SUBMIT,
}
INTERACTIVE_RUN_STATUSES = {
    DataEntryRun.Status.COLLECTING,
    DataEntryRun.Status.AI_PREVIEWED,
    DataEntryRun.Status.READY_TO_SUBMIT,
}
SCHEDULED_RUN_STATUSES = {
    DataEntryRun.Status.SCHEDULED,
}

RUN_TIMEOUT = timedelta(hours=12)

ENTRY_TYPE_ALIASES = {
    "text": DataEntryDefinition.EntryType.MANUAL_TEXT,
    "manual_text": DataEntryDefinition.EntryType.MANUAL_TEXT,
    "text_ai": DataEntryDefinition.EntryType.MANUAL_TEXT_AI,
    "manual_text_ai": DataEntryDefinition.EntryType.MANUAL_TEXT_AI,
    "string": DataEntryDefinition.EntryType.STRING,
    "bullet": DataEntryDefinition.EntryType.BULLET_POINTS,
    "bullets": DataEntryDefinition.EntryType.BULLET_POINTS,
    "bullet_points": DataEntryDefinition.EntryType.BULLET_POINTS,
    "bullet_ai": DataEntryDefinition.EntryType.BULLET_POINTS_AI,
    "bullets_ai": DataEntryDefinition.EntryType.BULLET_POINTS_AI,
    "bullet_points_ai": DataEntryDefinition.EntryType.BULLET_POINTS_AI,
    "int": DataEntryDefinition.EntryType.INTEGER,
    "integer": DataEntryDefinition.EntryType.INTEGER,
    "float": DataEntryDefinition.EntryType.FLOAT,
    "bool": DataEntryDefinition.EntryType.BOOLEAN,
    "boolean": DataEntryDefinition.EntryType.BOOLEAN,
    "image": DataEntryDefinition.EntryType.IMAGE,
    "video": DataEntryDefinition.EntryType.VIDEO,
    "audio": DataEntryDefinition.EntryType.AUDIO,
    "session": DataEntryDefinition.EntryType.SESSION_LOG,
    "session_log": DataEntryDefinition.EntryType.SESSION_LOG,
}


NON_AI_ENTRY_TYPES = {
    DataEntryDefinition.EntryType.STRING,
    DataEntryDefinition.EntryType.INTEGER,
    DataEntryDefinition.EntryType.FLOAT,
    DataEntryDefinition.EntryType.BOOLEAN,
    DataEntryDefinition.EntryType.SESSION_LOG,
}

AUTO_SUBMIT_ENTRY_TYPES = {
    DataEntryDefinition.EntryType.STRING,
    DataEntryDefinition.EntryType.INTEGER,
    DataEntryDefinition.EntryType.FLOAT,
    DataEntryDefinition.EntryType.BOOLEAN,
}

PERSISTENT_DONE_ENTRY_TYPES = {
    DataEntryDefinition.EntryType.MANUAL_TEXT,
    DataEntryDefinition.EntryType.MANUAL_TEXT_AI,
}

PROMPT_HELP_TEXT = (
    "Leave this blank unless you want to gently steer AI. You can always use .ai when you want a hand, "
    "and adding a prompt here still helps on the days you use it, even if Finish with AI stays off."
)

NO_ACTIVE_GATHER_COMMAND_FEEDBACK = (
    "No active gather. Use .create <name> <type> [schedule] or .start <name>."
)
NO_ACTIVE_GATHER_CAPTURE_FEEDBACK = (
    "Nothing was captured. Start a gatherer with .start <name> or use .help."
)
NO_EFFECT_COMMAND_FEEDBACK = "Nothing changed. Use .help to see what you can do here."

OPENCODE_ATTACHMENT_LINE_PREFIX = "Attached image file:"
OPENCODE_IMAGE_SUFFIXES = {
    ".apng",
    ".avif",
    ".bmp",
    ".gif",
    ".heic",
    ".heif",
    ".jpeg",
    ".jpg",
    ".png",
    ".svg",
    ".tif",
    ".tiff",
    ".webp",
}

DEFINITION_PERSIST_ENABLED_KEY = "persist_enabled"
DEFINITION_PERSIST_AMOUNT_KEY = "persist_amount"
DEFINITION_OCR_ENABLED_KEY = "ocr_enabled"
DEFINITION_SESSION_LOG_SINGLE_KEY = "session_log_single"
DEFINITION_SESSION_LOG_DEFAULT_LEVEL_KEY = "session_log_default_level"
RUN_PERSIST_ENABLED_KEY = "persist_enabled"
RUN_PERSIST_REMAINING_KEY = "persist_remaining"
RUN_PERSIST_UNLIMITED_KEY = "persist_unlimited"
RUN_SESSION_LOG_KEY = "session_log"
RUN_SESSION_LOG_SINGLE_KEY = "session_log_single"
RUN_APPROVAL_MESSAGE_ID_KEY = "approval_message_id"
RUN_APPROVAL_APPROVED_AT_KEY = "approval_approved_at"
RUN_EXPANDABLE_MESSAGES_KEY = "expandable_messages"
RUN_PENDING_OUTPUTS_KEY = "pending_outputs"
RUN_PENDING_PERMISSIONS_KEY = "pending_permissions"
RUN_OPENCODE_BUSY_KEY = "opencode_busy"
RUN_OPENCODE_RECENT_PROMPTS_KEY = "opencode_recent_prompts"
RUN_OPENCODE_OUTPUT_SETTINGS_KEY = "opencode_output_settings"
DEFINITION_ADAPTER_KIND_KEY = "adapter_kind"
DEFINITION_ADAPTER_BASE_URL_KEY = "adapter_opencode_base_url"
DEFINITION_ADAPTER_SESSION_ID_KEY = "adapter_opencode_session_id"
DEFINITION_ADAPTER_USERNAME_KEY = "adapter_opencode_username"
DEFINITION_ADAPTER_PASSWORD_KEY = "adapter_opencode_password"
DEFINITION_ADAPTER_MODE_KEY = "adapter_opencode_mode"
DEFINITION_AI_MODEL_ID_KEY = "ai_model_id"
RUN_AI_MODEL_ID_KEY = "ai_model_id"
DEFINITION_OPENCODE_MODEL_ID_KEY = "adapter_opencode_model_id"
DEFINITION_OPENCODE_PROVIDER_ID_KEY = "adapter_opencode_provider_id"
RUN_OPENCODE_MODEL_ID_KEY = "adapter_opencode_model_id"
RUN_OPENCODE_PROVIDER_ID_KEY = "adapter_opencode_provider_id"
RUN_LAST_TAG_NAME_KEY = "last_tag_name"
DEFINITION_ADAPTER_ACCOUNTING_KEY = "adapter_opencode_accounting"
PROFILE_DEFAULT_AI_MODEL_ID_KEY = "default_ai_model_id"

ADAPTER_KIND_NONE = ""
ADAPTER_KIND_OPENCODE = "opencode"
ADAPTER_MODE_LIVE = "live"
ADAPTER_MODE_QUEUE = "queue"
ADAPTER_MODE_APPROVAL = "approval"

ADAPTER_MODE_CHOICES = (
    (ADAPTER_MODE_LIVE, "Live"),
    (ADAPTER_MODE_QUEUE, "Queue"),
    (ADAPTER_MODE_APPROVAL, "Approval"),
)

OPENCODE_OUTPUT_FLAG_ALIASES = {
    "output": ("output",),
    "text": ("output",),
    "thinking": ("thinking",),
    "thoughts": ("thinking",),
    "reasoning": ("thinking",),
    "tools": ("tools",),
    "tool": ("tools",),
    "toolcall": ("tools",),
    "toolcalls": ("tools",),
    "toolchain": ("tools", "accounting", "permissions", "progress"),
    "accounting": ("accounting",),
    "stats": ("accounting",),
    "cost": ("accounting",),
    "permissions": ("permissions",),
    "permission": ("permissions",),
    "approval": ("permissions",),
    "progress": ("progress",),
    "status": ("progress",),
    "stream": ("stream",),
    "delta": ("stream",),
    "live": ("stream",),
}

OPENCODE_OUTPUT_PRESETS = {
    "all": {
        "output": True,
        "thinking": True,
        "tools": True,
        "accounting": True,
        "permissions": True,
        "progress": True,
        "stream": True,
        "output_max_lines": 0,
        "tool_output_max_lines": 3,
    },
    "normal": {
        "output": True,
        "thinking": True,
        "tools": True,
        "accounting": True,
        "permissions": True,
        "progress": True,
        "stream": False,
        "output_max_lines": 0,
        "tool_output_max_lines": 3,
    },
    "short": {
        "output": True,
        "thinking": False,
        "tools": False,
        "accounting": False,
        "permissions": False,
        "progress": False,
        "stream": False,
        "output_max_lines": 0,
        "tool_output_max_lines": 3,
    },
    "xshort": {
        "output": True,
        "thinking": False,
        "tools": False,
        "accounting": False,
        "permissions": False,
        "progress": False,
        "stream": False,
        "output_max_lines": 3,
        "tool_output_max_lines": 3,
    },
}


@dataclass(slots=True)
class DataEntryActionResult:
    handled: bool
    responses: list[str]
    # Optional per-response kind tags for elitism-tier filtering.
    # Each element is one of: "value", "error", "persist", "info".
    # If shorter than responses, remaining entries default to "info".
    response_kinds: list[str] | None = None

    def _kind(self, index: int) -> str:
        if self.response_kinds and index < len(self.response_kinds):
            return str(self.response_kinds[index] or "info")
        return "info"


@dataclass(frozen=True, slots=True)
class ScheduleInterval:
    amount: Decimal
    unit: str


SCHEDULE_KEYWORDS = {
    "hourly": ("1", "hours"),
    "daily": ("1", "days"),
    "weekly": ("1", "weeks"),
}

SCHEDULE_UNIT_ALIASES = {
    "s": "seconds",
    "sec": "seconds",
    "secs": "seconds",
    "second": "seconds",
    "seconds": "seconds",
    "m": "minutes",
    "min": "minutes",
    "mins": "minutes",
    "minute": "minutes",
    "minutes": "minutes",
    "h": "hours",
    "hr": "hours",
    "hrs": "hours",
    "hour": "hours",
    "hours": "hours",
    "d": "days",
    "day": "days",
    "days": "days",
    "w": "weeks",
    "wk": "weeks",
    "wks": "weeks",
    "week": "weeks",
    "weeks": "weeks",
    "mo": "months",
    "mos": "months",
    "month": "months",
    "months": "months",
    "y": "years",
    "yr": "years",
    "yrs": "years",
    "year": "years",
    "years": "years",
}

SECONDS_PER_UNIT = {
    "seconds": Decimal("1"),
    "minutes": Decimal("60"),
    "hours": Decimal("3600"),
    "days": Decimal("86400"),
    "weeks": Decimal("604800"),
}


def _normalize_name(value: str) -> str:
    return " ".join(str(value or "").strip().split()).lower()


def _resolve_entry_type(value: str) -> str:
    key = _normalize_name(value).replace(" ", "_")
    return ENTRY_TYPE_ALIASES.get(key, "")


def _format_type_label(entry_type: str) -> str:
    try:
        return DataEntryDefinition.EntryType(entry_type).label
    except Exception:
        return str(entry_type or "")


def entry_type_supports_ai(entry_type: str) -> bool:
    return entry_type not in NON_AI_ENTRY_TYPES


def inactive_feedback(*, attempted_command: bool) -> str:
    if attempted_command:
        return NO_ACTIVE_GATHER_COMMAND_FEEDBACK
    return NO_ACTIVE_GATHER_CAPTURE_FEEDBACK


def normalize_persist_amount(value, *, default: int | None = 1) -> int | None:
    if value is None:
        text = ""
    else:
        text = str(value).strip()
    if not text:
        return default
    if not re.fullmatch(r"-?\d+", text):
        return None
    amount = int(text)
    if amount < 0:
        return None
    return amount


def definition_persist_enabled(definition: DataEntryDefinition) -> bool:
    settings = dict(getattr(definition, "settings", {}) or {})
    return bool(settings.get(DEFINITION_PERSIST_ENABLED_KEY))


def definition_persist_amount(definition: DataEntryDefinition) -> int:
    settings = dict(getattr(definition, "settings", {}) or {})
    amount = normalize_persist_amount(
        settings.get(DEFINITION_PERSIST_AMOUNT_KEY), default=1
    )
    return int(amount if amount is not None else 1)


def definition_settings_with_persist(
    base_settings,
    *,
    persist_enabled: bool,
    persist_amount: int,
):
    settings = dict(base_settings or {})
    settings[DEFINITION_PERSIST_ENABLED_KEY] = bool(persist_enabled)
    settings[DEFINITION_PERSIST_AMOUNT_KEY] = max(0, int(persist_amount or 0))
    return settings


def entry_type_supports_ocr(entry_type: str) -> bool:
    return str(entry_type or "") != DataEntryDefinition.EntryType.IMAGE


def definition_ocr_enabled(definition: DataEntryDefinition) -> bool:
    settings = dict(getattr(definition, "settings", {}) or {})
    return bool(settings.get(DEFINITION_OCR_ENABLED_KEY)) and entry_type_supports_ocr(
        getattr(definition, "entry_type", "")
    )


def definition_settings_with_ocr(base_settings, *, enabled: bool):
    settings = dict(base_settings or {})
    settings[DEFINITION_OCR_ENABLED_KEY] = bool(enabled)
    return settings


def definition_opencode_config(definition: DataEntryDefinition) -> dict:
    linked_session = getattr(definition, "opencode_session", None)
    group_session = getattr(
        getattr(definition, "group", None), "opencode_session", None
    )
    resolved_session = None
    if getattr(linked_session, "active", False):
        resolved_session = linked_session
    elif getattr(group_session, "active", False):
        resolved_session = group_session
    if resolved_session is not None:
        server = getattr(resolved_session, "server", None)
        if server is None or not getattr(server, "active", False):
            return {}
        return {
            "kind": ADAPTER_KIND_OPENCODE,
            "base_url": str(getattr(server, "base_url", "") or "").strip(),
            "session_id": str(
                getattr(resolved_session, "remote_session_id", "") or ""
            ).strip(),
            "username": str(getattr(server, "username", "") or "").strip(),
            "password": str(getattr(server, "password", "") or "").strip(),
            "mode": str(
                settings_value(
                    getattr(definition, "settings", {}), DEFINITION_ADAPTER_MODE_KEY
                )
                or ADAPTER_MODE_LIVE
            ).strip()
            or ADAPTER_MODE_LIVE,
            "session_link_id": int(resolved_session.id),
            "session_link_name": str(
                getattr(resolved_session, "name", "") or ""
            ).strip(),
            "server_name": str(getattr(server, "name", "") or "").strip(),
            "model_id": str(
                settings_value(
                    getattr(definition, "settings", {}),
                    DEFINITION_OPENCODE_MODEL_ID_KEY,
                )
                or ""
            ).strip(),
            "provider_id": str(
                settings_value(
                    getattr(definition, "settings", {}),
                    DEFINITION_OPENCODE_PROVIDER_ID_KEY,
                )
                or ""
            ).strip(),
            "source": "definition"
            if getattr(definition, "opencode_session_id", None) == resolved_session.id
            else "group",
        }
    settings = dict(getattr(definition, "settings", {}) or {})
    if (
        str(settings.get(DEFINITION_ADAPTER_KIND_KEY) or "").strip()
        != ADAPTER_KIND_OPENCODE
    ):
        return {}
    return {
        "kind": ADAPTER_KIND_OPENCODE,
        "base_url": str(settings.get(DEFINITION_ADAPTER_BASE_URL_KEY) or "").strip(),
        "session_id": str(
            settings.get(DEFINITION_ADAPTER_SESSION_ID_KEY) or ""
        ).strip(),
        "username": str(settings.get(DEFINITION_ADAPTER_USERNAME_KEY) or "").strip(),
        "password": str(settings.get(DEFINITION_ADAPTER_PASSWORD_KEY) or "").strip(),
        "mode": str(
            settings.get(DEFINITION_ADAPTER_MODE_KEY) or ADAPTER_MODE_LIVE
        ).strip()
        or ADAPTER_MODE_LIVE,
        "model_id": str(settings.get(DEFINITION_OPENCODE_MODEL_ID_KEY) or "").strip(),
        "provider_id": str(
            settings.get(DEFINITION_OPENCODE_PROVIDER_ID_KEY) or ""
        ).strip(),
        "source": "legacy",
    }


def run_opencode_config(run: DataEntryRun | None) -> dict:
    if run is None:
        return {}
    config = dict(definition_opencode_config(run.definition) or {})
    run_settings = dict(getattr(run, "settings", {}) or {})
    model_id = str(run_settings.get(RUN_OPENCODE_MODEL_ID_KEY) or "").strip()
    provider_id = str(run_settings.get(RUN_OPENCODE_PROVIDER_ID_KEY) or "").strip()
    if model_id:
        config["model_id"] = model_id
    if provider_id:
        config["provider_id"] = provider_id
    return config


def settings_value(payload, key: str):
    return dict(payload or {}).get(key)


def _default_opencode_output_settings() -> dict[str, object]:
    return dict(OPENCODE_OUTPUT_PRESETS["all"])


def _normalize_opencode_output_settings(payload) -> dict[str, object]:
    normalized = _default_opencode_output_settings()
    data = dict(payload or {})
    for key in (
        "output",
        "thinking",
        "tools",
        "accounting",
        "permissions",
        "progress",
        "stream",
    ):
        if key in data:
            normalized[key] = bool(data.get(key))
    for key in ("output_max_lines", "tool_output_max_lines"):
        try:
            value = int(data.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        normalized[key] = max(0, value)
    return normalized


def opencode_output_settings_for_run(run: DataEntryRun | None) -> dict[str, object]:
    if run is None:
        return _default_opencode_output_settings()
    settings_payload = dict(getattr(run, "settings", {}) or {})
    return _normalize_opencode_output_settings(
        settings_payload.get(RUN_OPENCODE_OUTPUT_SETTINGS_KEY) or {}
    )


def _opencode_output_enabled(run: DataEntryRun | None, key: str) -> bool:
    return bool(opencode_output_settings_for_run(run).get(key))


def _collapse_lines_for_mode(text: str, *, max_lines: int) -> str:
    if int(max_lines or 0) <= 0:
        return str(text or "")
    collapsed, _collapsed = _collapse_output_text(text, max_lines=max_lines)
    return collapsed


def _format_run_output_text(run: DataEntryRun | None, text: str) -> str:
    settings_payload = opencode_output_settings_for_run(run)
    return _collapse_lines_for_mode(
        str(text or ""),
        max_lines=int(settings_payload.get("output_max_lines") or 0),
    )


def _tool_output_max_lines_for_run(run: DataEntryRun | None) -> int:
    settings_payload = opencode_output_settings_for_run(run)
    try:
        return max(0, int(settings_payload.get("tool_output_max_lines") or 0))
    except (TypeError, ValueError):
        return 0


def _set_run_opencode_output_settings(
    run: DataEntryRun, *, settings_payload: dict[str, object]
) -> None:
    payload = dict(getattr(run, "settings", {}) or {})
    payload[RUN_OPENCODE_OUTPUT_SETTINGS_KEY] = _normalize_opencode_output_settings(
        settings_payload
    )
    run.settings = payload
    run.save(update_fields=["settings", "updated_at"])


def _parse_bool_token(value: str) -> bool | None:
    normalized = str(value or "").strip().lower()
    if normalized in {"1", "true", "on", "yes", "y"}:
        return True
    if normalized in {"0", "false", "off", "no", "n"}:
        return False
    return None


def _apply_output_flag_token(settings_payload: dict[str, object], token: str) -> bool:
    value = str(token or "").strip().lower()
    if not value:
        return False
    if "=" in value:
        left, right = value.split("=", 1)
        if left == "truncate":
            if right in {"full", "0", "off", "none"}:
                settings_payload["output_max_lines"] = 0
                return True
            try:
                settings_payload["output_max_lines"] = max(0, int(right))
                return True
            except ValueError:
                return False
        bool_value = _parse_bool_token(right)
        if bool_value is None:
            return False
        keys = OPENCODE_OUTPUT_FLAG_ALIASES.get(left)
        if not keys:
            return False
        for key in keys:
            settings_payload[key] = bool_value
        return True
    if value.startswith("no-"):
        keys = OPENCODE_OUTPUT_FLAG_ALIASES.get(value[3:])
        if not keys:
            return False
        for key in keys:
            settings_payload[key] = False
        return True
    if value == "full":
        settings_payload["output_max_lines"] = 0
        return True
    keys = OPENCODE_OUTPUT_FLAG_ALIASES.get(value)
    if not keys:
        return False
    for key in keys:
        settings_payload[key] = True
    return True


def _format_opencode_output_settings_summary(
    settings_payload: dict[str, object],
) -> str:
    normalized = _normalize_opencode_output_settings(settings_payload)
    ordered = (
        "output",
        "thinking",
        "tools",
        "accounting",
        "permissions",
        "progress",
        "stream",
    )
    bits = [f"{key}={'on' if normalized[key] else 'off'}" for key in ordered]
    max_lines = int(normalized.get("output_max_lines") or 0)
    bits.append(f"truncate={'full' if max_lines <= 0 else max_lines}")
    return " ".join(bits)


async def _rotate_opencode_session(run: DataEntryRun) -> dict:
    config = run_opencode_config(run)
    created = await opencode_adapter.create_session(config=config)
    new_session_id = str(created.get("id") or "").strip()
    if not new_session_id:
        raise opencode_adapter.OpenCodeAdapterError(
            "OpenCode did not return a new session id."
        )

    def _apply():
        definition = DataEntryDefinition.objects.get(id=run.definition_id)
        settings_payload = dict(getattr(definition, "settings", {}) or {})
        settings_payload[DEFINITION_ADAPTER_SESSION_ID_KEY] = new_session_id
        definition.settings = settings_payload
        definition.save(update_fields=["settings", "updated_at"])
        return settings_payload

    updated_settings = await sync_to_async(_apply)()
    logger.warning(
        "opencode session rotated run=%s old=%s new=%s",
        getattr(run, "id", "?"),
        str(config.get("session_id") or "") or "-",
        new_session_id,
    )
    return dict(updated_settings)


def definition_settings_with_opencode(
    base_settings,
    *,
    enabled: bool,
    base_url: str,
    session_id: str,
    username: str,
    password: str,
    mode: str,
):
    settings = dict(base_settings or {})
    if not enabled:
        settings[DEFINITION_ADAPTER_KIND_KEY] = ADAPTER_KIND_NONE
        for key in (
            DEFINITION_ADAPTER_BASE_URL_KEY,
            DEFINITION_ADAPTER_SESSION_ID_KEY,
            DEFINITION_ADAPTER_USERNAME_KEY,
            DEFINITION_ADAPTER_PASSWORD_KEY,
            DEFINITION_ADAPTER_MODE_KEY,
        ):
            settings.pop(key, None)
        return settings
    normalized_mode = str(mode or ADAPTER_MODE_LIVE).strip().lower()
    if normalized_mode not in {
        ADAPTER_MODE_LIVE,
        ADAPTER_MODE_QUEUE,
        ADAPTER_MODE_APPROVAL,
    }:
        normalized_mode = ADAPTER_MODE_LIVE
    settings[DEFINITION_ADAPTER_KIND_KEY] = ADAPTER_KIND_OPENCODE
    settings[DEFINITION_ADAPTER_BASE_URL_KEY] = str(base_url or "").strip()
    settings[DEFINITION_ADAPTER_SESSION_ID_KEY] = str(session_id or "").strip()
    settings[DEFINITION_ADAPTER_USERNAME_KEY] = str(username or "").strip()
    settings[DEFINITION_ADAPTER_PASSWORD_KEY] = str(password or "").strip()
    settings[DEFINITION_ADAPTER_MODE_KEY] = normalized_mode
    return settings


def _normalize_token_stats(payload) -> dict[str, int]:
    data = dict(payload or {})
    cache = dict(data.get("cache") or {})
    return {
        "total": int(data.get("total") or 0),
        "input": int(data.get("input") or 0),
        "output": int(data.get("output") or 0),
        "reasoning": int(data.get("reasoning") or 0),
        "cache_read": int(cache.get("read") or 0),
        "cache_write": int(cache.get("write") or 0),
    }


async def _accumulate_opencode_accounting(
    run: DataEntryRun, part: dict
) -> dict[str, int]:
    session_id = str(run_opencode_config(run).get("session_id") or "").strip()
    if not session_id:
        return {"runs": 0, "cost": 0, **_normalize_token_stats({})}

    token_stats = _normalize_token_stats(part.get("tokens") or {})
    cost_value = int(part.get("cost") or 0)

    def _apply():
        definition = DataEntryDefinition.objects.get(id=run.definition_id)
        settings_payload = dict(getattr(definition, "settings", {}) or {})
        accounting = dict(settings_payload.get(DEFINITION_ADAPTER_ACCOUNTING_KEY) or {})
        session_row = dict(accounting.get(session_id) or {})
        session_row["runs"] = int(session_row.get("runs") or 0) + 1
        session_row["cost"] = int(session_row.get("cost") or 0) + cost_value
        for key, value in token_stats.items():
            session_row[key] = int(session_row.get(key) or 0) + int(value or 0)
        accounting[session_id] = session_row
        settings_payload[DEFINITION_ADAPTER_ACCOUNTING_KEY] = accounting
        definition.settings = settings_payload
        definition.save(update_fields=["settings", "updated_at"])
        return session_row

    return await sync_to_async(_apply)()


def _format_opencode_accounting(
    part: dict, session_totals: dict[str, int], *, elapsed_ms: int
) -> str:
    run_stats = _normalize_token_stats(part.get("tokens") or {})
    reason = str(part.get("reason") or "complete").strip() or "complete"
    cost_value = int(part.get("cost") or 0)
    lines = [
        f"step-complete | reason={reason} | cost={cost_value}",
    ]
    if int(elapsed_ms) >= 0:
        lines.append(f"time: {max(0, int(elapsed_ms or 0))}ms")
    lines.extend(
        [
            (
                "run: total={total} input={input} output={output} reasoning={reasoning} "
                "cache.read={cache_read} cache.write={cache_write} cost={cost}"
            ).format(cost=cost_value, **run_stats),
            (
                "session: runs={runs} total={total} input={input} output={output} reasoning={reasoning} "
                "cache.read={cache_read} cache.write={cache_write} cost={cost}"
            ).format(
                runs=int(session_totals.get("runs") or 0),
                total=int(session_totals.get("total") or 0),
                input=int(session_totals.get("input") or 0),
                output=int(session_totals.get("output") or 0),
                reasoning=int(session_totals.get("reasoning") or 0),
                cache_read=int(session_totals.get("cache_read") or 0),
                cache_write=int(session_totals.get("cache_write") or 0),
                cost=int(session_totals.get("cost") or 0),
            ),
        ]
    )
    return "\n".join(lines)


async def _notify_run_xmpp(run: DataEntryRun, lines: list[str]) -> bool:
    message_id = await _send_run_xmpp_message(run, "\n".join(lines))
    return bool(message_id)


async def _send_run_xmpp_message(
    run: DataEntryRun, text: str, *, quoted: bool = False, replace_id: str = ""
) -> str:
    user_id = getattr(run, "user_id", None)
    active = await sync_to_async(
        lambda: (
            DataEntryRun.objects.filter(
                user_id=user_id,
                status__in=ACTIVE_RUN_STATUSES,
            )
            .order_by("-updated_at", "-created_at")
            .first()
        )
    )()
    if active is None or str(active.id) != str(run.id):
        await _queue_run_output(run, text=text, quoted=quoted)
        return ""
    active_feedback = await sync_to_async(
        lambda: (
            GatewayFeedback.objects.filter(
                user_id=user_id,
                status=GatewayFeedback.Status.DRAFT,
            )
            .order_by("-updated_at", "-created_at")
            .first()
        )
    )()
    if active_feedback is not None:
        await _queue_run_output(run, text=text, quoted=quoted)
        return ""
    fallback_recipient = ""
    if not str(getattr(run, "channel_identifier", "") or "").strip() and user_id:
        fallback_recipient = await sync_to_async(
            lambda: xmpp_jid_for_user(User.objects.get(id=user_id))
        )()
    recipient = (
        str(getattr(run, "channel_identifier", "") or "").strip() or fallback_recipient
    )
    if not recipient:
        return ""
    normalized = str(text or "").strip()
    if not normalized:
        return ""
    if quoted:
        normalized = "\n".join(f"> {line}" for line in normalized.splitlines())
    payload = (
        normalized
        if quoted
        else (normalized if normalized.startswith("[>]") else f"[>] {normalized}")
    )
    logger.info(
        "gateway xmpp send run=%s recipient=%s quoted=%s replace=%s body=%r",
        getattr(run, "id", "?"),
        recipient,
        bool(quoted),
        str(replace_id or "") or "-",
        payload[:240],
    )
    return await transport.send_message_raw(
        "xmpp",
        recipient,
        payload,
        metadata={"replace_xmpp_id": str(replace_id or "") or None},
    )


async def _queue_run_output(run: DataEntryRun, *, text: str, quoted: bool) -> None:
    normalized = str(text or "").strip()
    if not normalized:
        return

    def _apply():
        row = DataEntryRun.objects.get(id=run.id)
        payload = dict(getattr(row, "settings", {}) or {})
        queued = list(payload.get(RUN_PENDING_OUTPUTS_KEY) or [])
        queued.append({"text": normalized, "quoted": bool(quoted)})
        payload[RUN_PENDING_OUTPUTS_KEY] = queued[-100:]
        row.settings = payload
        row.save(update_fields=["settings", "updated_at"])

    await sync_to_async(_apply)()


async def has_foreign_pending_outputs(
    user, *, current_run: DataEntryRun | None = None, include_current: bool = False
) -> bool:
    current_id = str(getattr(current_run, "id", "") or "")

    def _check():
        for run in DataEntryRun.objects.filter(user=user).exclude(
            status=DataEntryRun.Status.CANCELLED
        ):
            if current_id and not include_current and str(run.id) == current_id:
                continue
            payload = dict(getattr(run, "settings", {}) or {})
            if list(payload.get(RUN_PENDING_OUTPUTS_KEY) or []):
                return True
        return False

    return await sync_to_async(_check)()


async def drain_pending_output_items(
    user, *, current_run: DataEntryRun | None = None, include_current: bool = False
) -> list[dict[str, object]]:
    current_id = str(getattr(current_run, "id", "") or "")

    def _drain():
        items: list[dict[str, object]] = []
        runs = list(
            DataEntryRun.objects.filter(user=user).exclude(
                status=DataEntryRun.Status.CANCELLED
            )
        )
        for run in runs:
            if current_id and not include_current and str(run.id) == current_id:
                continue
            payload = dict(getattr(run, "settings", {}) or {})
            queued = list(payload.get(RUN_PENDING_OUTPUTS_KEY) or [])
            if not queued:
                continue
            run_name = str(getattr(run.definition, "name", "") or "").strip() or "run"
            for item in queued:
                text = str(dict(item or {}).get("text") or "").strip()
                quoted = bool(dict(item or {}).get("quoted"))
                if not text:
                    continue
                items.append(
                    {
                        "run_name": run_name,
                        "text": text,
                        "quoted": quoted,
                    }
                )
            payload[RUN_PENDING_OUTPUTS_KEY] = []
            run.settings = payload
            run.save(update_fields=["settings", "updated_at"])
        return items

    return await sync_to_async(_drain)()


async def drain_foreign_pending_outputs(
    user, *, current_run: DataEntryRun | None = None, include_current: bool = False
) -> list[str]:
    lines: list[str] = []
    current_header = ""
    items = await drain_pending_output_items(
        user,
        current_run=current_run,
        include_current=include_current,
    )
    for item in items:
        run_name = str(dict(item or {}).get("run_name") or "").strip() or "run"
        if run_name != current_header:
            lines.append(f"Queued from '{run_name}':")
            current_header = run_name
        text = str(dict(item or {}).get("text") or "").strip()
        quoted = bool(dict(item or {}).get("quoted"))
        if not text:
            continue
        lines.append(text if quoted else f"[>] {text}")
    return lines


def apply_pending_prefix(text: str, *, has_pending: bool) -> str:
    value = str(text or "")
    if not has_pending:
        return value
    if value.startswith("[>]"):
        return "[+>]" + value[3:]
    if value.startswith("[+>]"):
        return value
    return f"[+>] {value}"


async def _set_run_opencode_busy(
    run: DataEntryRun, busy: bool, prompt_lines: list[str] | None = None
):
    prompts = [
        str(row or "").strip() for row in (prompt_lines or []) if str(row or "").strip()
    ]
    now_ms = int(time.time() * 1000)

    def _apply():
        row = DataEntryRun.objects.get(id=run.id)
        payload = dict(getattr(row, "settings", {}) or {})
        payload[RUN_OPENCODE_BUSY_KEY] = bool(busy)
        if busy and prompts:
            recent = list(payload.get(RUN_OPENCODE_RECENT_PROMPTS_KEY) or [])
            for text in prompts:
                recent.append({"text": text, "ts": now_ms})
            payload[RUN_OPENCODE_RECENT_PROMPTS_KEY] = recent[-20:]
        row.settings = payload
        row.save(update_fields=["settings", "updated_at"])

    await sync_to_async(_apply)()


def _format_external_prompt(prompt: str) -> str:
    return f"external prompt: {str(prompt or '').strip()}"


async def _relay_external_user_prompt(run: DataEntryRun, text: str):
    runtime = transport.get_runtime_client("xmpp")
    client = getattr(runtime, "client", None)
    recipient = str(
        getattr(run, "channel_identifier", "") or ""
    ).strip() or xmpp_jid_for_user(run.user)
    contact_jid = str(getattr(settings, "XMPP_JID", "") or "").strip()
    if (
        client is None
        or not recipient
        or not contact_jid
        or not str(text or "").strip()
    ):
        return
    await client.send_sent_carbon_copy(
        user_jid=recipient,
        contact_jid=contact_jid,
        body_text=str(text or "").strip(),
    )


def _run_matches_live_opencode(run: DataEntryRun) -> bool:
    config = run_opencode_config(run)
    return bool(
        config
        and str(config.get("mode") or "") == ADAPTER_MODE_LIVE
        and str(getattr(run, "status", "") or "") == DataEntryRun.Status.COLLECTING
        and _run_uses_xmpp_gateway_channel(run)
    )


def _next_text_chunk(buffer: str) -> tuple[str, str]:
    text = str(buffer or "")
    if not text:
        return "", ""
    if len(text) < 12 and "\n" not in text and not re.search(r"[.!?]\s*$", text):
        return "", text
    split_at = -1
    for needle in ["\n\n", "\n"]:
        idx = text.rfind(needle)
        if idx >= 0:
            split_at = max(split_at, idx + len(needle))
    if split_at <= 0:
        matches = list(re.finditer(r"[.!?](?:\s|$)", text))
        if matches:
            split_at = matches[-1].end()
    if split_at <= 0 and len(text) >= 24:
        split_at = text.rfind(" ", 0, 24)
        if split_at > 0:
            return text[:split_at].strip(), text[split_at:].lstrip()
    if split_at <= 0 and len(text) >= 48:
        split_at = text.rfind(" ", 0, 48)
        if split_at <= 0:
            split_at = 48
    if split_at <= 0:
        return "", text
    return text[:split_at].strip(), text[split_at:].lstrip()


def _recent_prompt_matches(run: DataEntryRun, text: str) -> bool:
    payload = dict(getattr(run, "settings", {}) or {})
    recent = list(payload.get(RUN_OPENCODE_RECENT_PROMPTS_KEY) or [])
    candidate = str(text or "").strip()
    now_ms = int(time.time() * 1000)
    for item in recent:
        row = dict(item or {})
        if (
            candidate
            and candidate == str(row.get("text") or "").strip()
            and now_ms - int(row.get("ts") or 0) < 120000
        ):
            return True
    return False


async def _relay_opencode_session_messages_once():
    runs = await sync_to_async(list)(
        DataEntryRun.objects.select_related("definition", "user").filter(
            status=DataEntryRun.Status.COLLECTING
        )
    )
    for run in runs:
        if not _run_matches_live_opencode(run):
            continue
        config = run_opencode_config(run)
        session_id = str(config.get("session_id") or "").strip()
        if not session_id:
            continue
        state = _OPENCODE_RELAY_STATE.setdefault(str(run.id), {"messages": {}})
        message_state = state.setdefault("messages", {})
        try:
            messages = await opencode_adapter.list_session_messages(config=config)
        except Exception:
            continue
        if not state.get("initialized"):
            run_started_ms = 0
            try:
                anchor_dt = getattr(run, "started_at", None) or getattr(
                    run, "created_at", None
                )
                if anchor_dt is not None:
                    run_started_ms = int(anchor_dt.timestamp() * 1000)
            except Exception:
                run_started_ms = 0
            for message in messages:
                try:
                    body = opencode_adapter.normalize_message_body(dict(message or {}))
                except Exception:
                    continue
                info = dict(body.get("info") or {})
                message_id = str(info.get("id") or "").strip()
                created_ms = int(dict(info.get("time") or {}).get("created") or 0)
                if message_id and created_ms and created_ms <= run_started_ms:
                    message_state[message_id] = body
            state["initialized"] = True
            continue
        for message in messages:
            try:
                body = opencode_adapter.normalize_message_body(dict(message or {}))
            except Exception:
                continue
            info = dict(body.get("info") or {})
            message_id = str(info.get("id") or "").strip()
            if not message_id:
                continue
            role = str(info.get("role") or "").strip().lower()
            previous = message_state.get(message_id)
            parts = list(body.get("parts") or [])
            if role == "user":
                if previous is not None:
                    message_state[message_id] = body
                    continue
                texts = [
                    str(part.get("text") or "").strip()
                    for part in parts
                    if str(part.get("type") or "") == "text"
                    and str(part.get("text") or "").strip()
                ]
                text = "\n".join(texts)
                if text and not _recent_prompt_matches(run, text):
                    await _relay_external_user_prompt(run, text)
            elif role == "assistant":
                for event in opencode_adapter.iter_message_events(previous, body):
                    event_type = str(event.get("type") or "")
                    if event_type == "delta":
                        delta_text = str(event.get("text") or "")
                        if not delta_text:
                            continue
                        if not _opencode_output_enabled(run, "stream"):
                            continue
                        active = await get_active_run(run.user)
                        if active is not None and str(active.id) == str(run.id):
                            await _send_run_output_if_enabled(run, delta_text)
                        else:
                            await _queue_run_output_if_enabled(
                                run, text=delta_text, quoted=False
                            )
                        continue
                    if event_type == "part":
                        texts = await _relay_assistant_parts(
                            run, [dict(event.get("part") or {})], elapsed_ms=-1
                        )
                        if texts:
                            joined = "\n".join(texts)
                            active = await get_active_run(run.user)
                            if active is not None and str(active.id) == str(run.id):
                                await _send_run_output_if_enabled(run, joined)
                            else:
                                await _queue_run_output_if_enabled(
                                    run, text=joined, quoted=False
                                )
            message_state[message_id] = body


async def run_opencode_relay_forever():
    while True:
        try:
            await _relay_opencode_session_messages_once()
        except Exception:
            logger.exception("opencode relay loop failed")
        await asyncio.sleep(2.0)


def ensure_opencode_relay(loop):
    global _OPENCODE_RELAY_TASK
    if _OPENCODE_RELAY_TASK is None or _OPENCODE_RELAY_TASK.done():
        _OPENCODE_RELAY_TASK = loop.create_task(run_opencode_relay_forever())
    return _OPENCODE_RELAY_TASK


async def _refresh_pending_permissions(run: DataEntryRun) -> list[dict]:
    config = run_opencode_config(run)
    session_id = str(config.get("session_id") or "").strip()
    if not session_id:
        return []
    rows = [
        row
        for row in await opencode_adapter.list_permissions(config=config)
        if str(dict(row).get("sessionID") or "").strip() == session_id
    ]

    def _apply():
        record = DataEntryRun.objects.get(id=run.id)
        payload = dict(getattr(record, "settings", {}) or {})
        payload[RUN_PENDING_PERMISSIONS_KEY] = rows
        record.settings = payload
        record.save(update_fields=["settings", "updated_at"])

    await sync_to_async(_apply)()
    return rows


async def _watch_pending_permissions(run: DataEntryRun, seen_ids: set[str]):
    while True:
        await asyncio.sleep(1.0)
        try:
            rows = await _refresh_pending_permissions(run)
        except Exception:
            continue
        for row in rows:
            permission_id = str(dict(row).get("id") or "").strip()
            if not permission_id or permission_id in seen_ids:
                continue
            seen_ids.add(permission_id)
            await _notify_run_xmpp_quote_if_enabled(
                run,
                _format_permission_request(dict(row or {})),
                setting_key="permissions",
            )


def _format_permission_request(row: dict) -> str:
    payload = dict(row or {})
    tool = dict(payload.get("tool") or {})
    patterns = ", ".join(str(item or "") for item in (payload.get("patterns") or []))
    return "\n".join(
        [
            f"permission request: {payload.get('permission') or 'unknown'}",
            f"request id: {payload.get('id') or ''}",
            f"tool call: {tool.get('callID') or ''}",
            f"paths: {patterns or '(none)'}",
            "reply with .approve once, .approve always, or .reject",
        ]
    )


async def reply_pending_permission(user, response_value: str) -> DataEntryActionResult:
    active = await get_active_run(user)
    if active is None:
        return DataEntryActionResult(
            handled=True, responses=[inactive_feedback(attempted_command=True)]
        )
    payload = dict(getattr(active, "settings", {}) or {})
    pending = list(payload.get(RUN_PENDING_PERMISSIONS_KEY) or [])
    if not pending:
        pending = await _refresh_pending_permissions(active)
    if not pending:
        return DataEntryActionResult(
            handled=True,
            responses=["No pending OpenCode permission request for this gather."],
        )
    row = dict(pending[0] or {})
    config = definition_opencode_config(active.definition)
    await opencode_adapter.reply_permission(
        config=config,
        session_id=str(row.get("sessionID") or ""),
        permission_id=str(row.get("id") or ""),
        response_value=str(response_value),
    )
    remaining = await _refresh_pending_permissions(active)
    label = {
        "once": "Approved once.",
        "always": "Approved always.",
        "reject": "Rejected.",
    }.get(str(response_value), "Updated permission.")
    if remaining:
        return DataEntryActionResult(
            handled=True,
            responses=[label, _format_permission_request(dict(remaining[0] or {}))],
        )
    return DataEntryActionResult(handled=True, responses=[label])


async def _notify_run_xmpp_quote(run: DataEntryRun, text: str) -> bool:
    return bool(await _send_run_xmpp_message(run, text, quoted=True))


async def _notify_run_xmpp_quote_if_enabled(
    run: DataEntryRun, text: str, *, setting_key: str
) -> bool:
    if not _opencode_output_enabled(run, setting_key):
        return False
    return await _notify_run_xmpp_quote(run, text)


async def _send_run_output_if_enabled(
    run: DataEntryRun, text: str, *, replace_id: str = ""
) -> str:
    if not _opencode_output_enabled(run, "output"):
        return ""
    formatted = _format_run_output_text(run, text)
    if not formatted:
        return ""
    return await _send_run_xmpp_message(run, formatted, replace_id=replace_id)


async def _queue_run_output_if_enabled(
    run: DataEntryRun, *, text: str, quoted: bool
) -> None:
    if not _opencode_output_enabled(run, "output"):
        return
    formatted = _format_run_output_text(run, text)
    if not formatted:
        return
    await _queue_run_output(run, text=formatted, quoted=quoted)


def _collapse_output_text(text: str, *, max_lines: int = 3) -> tuple[str, bool]:
    lines = [str(line or "") for line in str(text or "").splitlines()]
    if len(lines) <= max_lines:
        return "\n".join(lines).strip(), False
    shown = lines[:max_lines] + [
        f"... ({len(lines) - max_lines} more lines, react ➕ to expand)"
    ]
    return "\n".join(shown).strip(), True


async def _store_expandable_message(
    run: DataEntryRun, *, message_id: str, full_text: str
):
    if not message_id or not full_text:
        return

    def _apply():
        row = DataEntryRun.objects.get(id=run.id)
        payload = dict(getattr(row, "settings", {}) or {})
        expandable = dict(payload.get(RUN_EXPANDABLE_MESSAGES_KEY) or {})
        expandable[str(message_id)] = str(full_text)
        payload[RUN_EXPANDABLE_MESSAGES_KEY] = expandable
        row.settings = payload
        row.save(update_fields=["settings", "updated_at"])

    await sync_to_async(_apply)()
    logger.info(
        "opencode expandable stored run=%s message_id=%s lines=%s",
        getattr(run, "id", "?"),
        str(message_id or "") or "-",
        len(str(full_text or "").splitlines()),
    )


async def _react_to_run_message(
    run: DataEntryRun, *, target_message_id: str, emoji: str
):
    recipient = str(
        getattr(run, "channel_identifier", "") or ""
    ).strip() or xmpp_jid_for_user(run.user)
    runtime = transport.get_runtime_client("xmpp")
    client = getattr(runtime, "client", None)
    sender_jid = str(getattr(settings, "XMPP_JID", "") or "").strip()
    if not recipient or client is None or not sender_jid or not target_message_id:
        return
    logger.info(
        "opencode reaction emit run=%s target=%s emoji=%s",
        getattr(run, "id", "?"),
        str(target_message_id or "") or "-",
        str(emoji or "") or "-",
    )
    await client.send_xmpp_reaction(
        recipient,
        sender_jid,
        target_xmpp_id=str(target_message_id),
        emoji=str(emoji),
        remove=False,
    )


async def handle_expand_output_reaction(
    user, *, target_message_id: str, emoji: str, remove: bool
) -> bool:
    normalized_emoji = str(emoji or "").strip()
    if bool(remove) or normalized_emoji not in {"➕", "+", "➕️", "✚", "⊕"}:
        return False
    logger.info(
        "opencode expand reaction received user=%s target=%s emoji=%s",
        getattr(user, "username", "?"),
        str(target_message_id or "") or "-",
        normalized_emoji or "-",
    )

    def _find_run():
        for run in DataEntryRun.objects.filter(user=user).order_by(
            "-updated_at", "-created_at"
        ):
            payload = dict(getattr(run, "settings", {}) or {})
            expandable = dict(payload.get(RUN_EXPANDABLE_MESSAGES_KEY) or {})
            if str(target_message_id or "") in expandable:
                return run, str(expandable[str(target_message_id or "")])
        return None, ""

    run, full_text = await sync_to_async(_find_run)()
    if run is None or not full_text:
        logger.warning(
            "opencode expand reaction miss user=%s target=%s",
            getattr(user, "username", "?"),
            str(target_message_id or "") or "-",
        )
        return False
    logger.info(
        "opencode expand reaction match run=%s target=%s",
        getattr(run, "id", "?"),
        str(target_message_id or "") or "-",
    )
    await _send_run_xmpp_message(
        run, full_text, quoted=True, replace_id=str(target_message_id)
    )
    await _react_to_run_message(
        run, target_message_id=str(target_message_id), emoji="💻"
    )
    return True


def _json_or_empty(payload) -> str:
    data = dict(payload or {})
    if not data:
        return ""
    return json.dumps(data, ensure_ascii=True)


def _format_tool_part_message(part: dict, *, run: DataEntryRun | None = None) -> str:
    state = dict(part.get("state") or {})
    tool_name = str(part.get("tool") or "").strip() or "tool"
    status = str(state.get("status") or "").strip() or "unknown"
    input_payload = dict(state.get("input") or {})
    metadata = dict(state.get("metadata") or part.get("metadata") or {})
    if status == "pending":
        lines = [f"permission request: {tool_name} | status: {status}"]
    else:
        lines = [f"tool: {tool_name} | status: {status}"]
    if input_payload.get("command"):
        lines.append(f"command: {input_payload.get('command')}")
    execution_bits = []
    if input_payload.get("description"):
        execution_bits.append(f"description: {input_payload.get('description')}")
    if input_payload.get("workdir"):
        execution_bits.append(f"cwd: {input_payload.get('workdir')}")
    if input_payload.get("timeout"):
        execution_bits.append(f"timeout: {input_payload.get('timeout')}ms")
    if execution_bits:
        lines.append(" | ".join(execution_bits))
    title = str(state.get("title") or input_payload.get("title") or "").strip()
    if title:
        lines.append(f"title: {title}")
    if status == "pending":
        lines.append("awaiting approval from the remote agent/session")
    output_source = (
        str(state.get("output") or "").strip()
        or str(metadata.get("output") or "").strip()
    )
    if output_source:
        output_text, _collapsed = _collapse_output_text(
            output_source,
            max_lines=max(1, _tool_output_max_lines_for_run(run) or 3),
        )
        lines.append(f"output: {output_text}")
    meta_bits = []
    if metadata.get("exit") is not None:
        meta_bits.append(f"exit: {metadata.get('exit')}")
    if metadata.get("truncated") is not None:
        meta_bits.append(f"truncated: {metadata.get('truncated')}")
    time_payload = dict(state.get("time") or {})
    if time_payload.get("start") and time_payload.get("end"):
        try:
            meta_bits.append(
                f"time: {int(time_payload.get('end')) - int(time_payload.get('start'))}ms"
            )
        except Exception:
            pass
    elif time_payload.get("start"):
        meta_bits.append("time: running")
    if meta_bits:
        lines.append(" | ".join(meta_bits))

    extra_state = {
        key: value
        for key, value in state.items()
        if key not in {"status", "input", "metadata", "output", "title", "time"}
    }
    extra_input = {
        key: value
        for key, value in input_payload.items()
        if key not in {"command", "description", "workdir", "timeout"}
    }
    extra_metadata = {
        key: value
        for key, value in metadata.items()
        if key not in {"output", "description", "exit", "truncated"}
    }
    raw_payload = {}
    if extra_state:
        raw_payload["state"] = extra_state
    if extra_input:
        raw_payload["input"] = extra_input
    if extra_metadata:
        raw_payload["metadata"] = extra_metadata
    raw_text = _json_or_empty(raw_payload)
    if raw_text:
        lines.append("extra: " + raw_text)
    return "\n".join(lines)


def _full_tool_part_message(part: dict) -> str:
    state = dict(part.get("state") or {})
    tool_name = str(part.get("tool") or "").strip() or "tool"
    status = str(state.get("status") or "").strip() or "unknown"
    input_payload = dict(state.get("input") or {})
    metadata = dict(state.get("metadata") or part.get("metadata") or {})
    if status == "pending":
        lines = [f"permission request: {tool_name} | status: {status}"]
    else:
        lines = [f"tool: {tool_name} | status: {status}"]
    if input_payload.get("command"):
        lines.append(f"command: {input_payload.get('command')}")
    execution_bits = []
    if input_payload.get("description"):
        execution_bits.append(f"description: {input_payload.get('description')}")
    if input_payload.get("workdir"):
        execution_bits.append(f"cwd: {input_payload.get('workdir')}")
    if input_payload.get("timeout"):
        execution_bits.append(f"timeout: {input_payload.get('timeout')}ms")
    if execution_bits:
        lines.append(" | ".join(execution_bits))
    title = str(state.get("title") or input_payload.get("title") or "").strip()
    if title:
        lines.append(f"title: {title}")
    if status == "pending":
        lines.append("awaiting approval from the remote agent/session")
    output_source = (
        str(state.get("output") or "").strip()
        or str(metadata.get("output") or "").strip()
    )
    if output_source:
        lines.append(f"output: {output_source}")
    meta_bits = []
    if metadata.get("exit") is not None:
        meta_bits.append(f"exit: {metadata.get('exit')}")
    if metadata.get("truncated") is not None:
        meta_bits.append(f"truncated: {metadata.get('truncated')}")
    time_payload = dict(state.get("time") or {})
    if time_payload.get("start") and time_payload.get("end"):
        try:
            meta_bits.append(
                f"time: {int(time_payload.get('end')) - int(time_payload.get('start'))}ms"
            )
        except Exception:
            pass
    elif time_payload.get("start"):
        meta_bits.append("time: running")
    if meta_bits:
        lines.append(" | ".join(meta_bits))
    extra_state = {
        key: value
        for key, value in state.items()
        if key not in {"status", "input", "metadata", "output", "title", "time"}
    }
    extra_input = {
        key: value
        for key, value in input_payload.items()
        if key not in {"command", "description", "workdir", "timeout"}
    }
    extra_metadata = {
        key: value
        for key, value in metadata.items()
        if key not in {"output", "description", "exit", "truncated"}
    }
    raw_payload = {}
    if extra_state:
        raw_payload["state"] = extra_state
    if extra_input:
        raw_payload["input"] = extra_input
    if extra_metadata:
        raw_payload["metadata"] = extra_metadata
    raw_text = _json_or_empty(raw_payload)
    if raw_text:
        lines.append("extra: " + raw_text)
    return "\n".join(lines)


def _run_uses_xmpp_gateway_channel(run: DataEntryRun) -> bool:
    channel = str(getattr(run, "channel_identifier", "") or "").strip()
    return bool(channel and "@" in channel)


async def _relay_assistant_parts(
    run: DataEntryRun, parts: list[dict], *, elapsed_ms: int = -1
):
    text_parts: list[str] = []
    for part in list(parts or []):
        part_type = str(dict(part).get("type") or "").strip().lower()
        if part_type == "text":
            value = str(dict(part).get("text") or "").strip()
            if value:
                text_parts.append(value)
        elif part_type == "tool":
            part_payload = dict(part or {})
            if (
                str(dict(part_payload.get("state") or {}).get("status") or "")
                == "pending"
            ):
                pending_permissions = await _refresh_pending_permissions(run)
                if pending_permissions:
                    await _notify_run_xmpp_quote_if_enabled(
                        run,
                        _format_permission_request(dict(pending_permissions[0] or {})),
                        setting_key="permissions",
                    )
            if not _opencode_output_enabled(run, "tools"):
                continue
            preview_text = _format_tool_part_message(part_payload, run=run)
            full_text = _full_tool_part_message(part_payload)
            message_id = await _send_run_xmpp_message(run, preview_text, quoted=True)
            if message_id and preview_text.strip() != full_text.strip():
                await _store_expandable_message(
                    run,
                    message_id=message_id,
                    full_text=full_text,
                )
                await _react_to_run_message(
                    run,
                    target_message_id=message_id,
                    emoji="➕",
                )
        elif part_type == "step-start":
            await _notify_run_xmpp_quote_if_enabled(
                run, "step-start", setting_key="progress"
            )
        elif part_type == "step-finish":
            session_totals = await _accumulate_opencode_accounting(
                run, dict(part or {})
            )
            await _notify_run_xmpp_quote_if_enabled(
                run,
                _format_opencode_accounting(
                    dict(part or {}), session_totals, elapsed_ms=elapsed_ms
                ),
                setting_key="accounting",
            )
        elif part_type == "reasoning":
            reasoning_text = str(dict(part).get("text") or "").strip()
            if reasoning_text:
                await _notify_run_xmpp_quote_if_enabled(
                    run, reasoning_text, setting_key="thinking"
                )
        elif part_type:
            raw = str(
                opencode_adapter._part_to_raw_text(dict(part or {})) or ""
            ).strip()
            if raw:
                await _notify_run_xmpp_quote_if_enabled(
                    run, raw, setting_key="progress"
                )
    return text_parts


async def _send_xmpp_progress_message(
    run: DataEntryRun, body: str, *, replace_id: str = ""
) -> str:
    recipient = str(
        getattr(run, "channel_identifier", "") or ""
    ).strip() or xmpp_jid_for_user(run.user)
    if not recipient:
        return ""
    return await transport.send_message_raw(
        "xmpp",
        recipient,
        f"[>] {str(body or '').strip()}",
        metadata={
            "replace_xmpp_id": str(replace_id or "") or None,
        },
    )


async def _advance_xmpp_progress_message(
    run: DataEntryRun, current_id: str, body: str
) -> str:
    next_id = ""
    if current_id:
        next_id = await _send_xmpp_progress_message(run, body, replace_id=current_id)
    if next_id:
        return next_id
    return await _send_xmpp_progress_message(run, body)


async def _set_run_xmpp_typing(run: DataEntryRun, *, started: bool) -> bool:
    recipient = str(
        getattr(run, "channel_identifier", "") or ""
    ).strip() or xmpp_jid_for_user(run.user)
    if not recipient:
        return False
    runtime = transport.get_runtime_client("xmpp")
    client = getattr(runtime, "client", None)
    sender_jid = str(getattr(settings, "XMPP_JID", "") or "").strip()
    if client is None or not sender_jid:
        return False
    recipients = [recipient]
    if "/" in recipient:
        bare = recipient.split("/", 1)[0].strip()
        if bare and bare not in recipients:
            recipients.append(bare)
    try:
        for target in recipients:
            await client.send_chat_state(target, sender_jid, bool(started))
        client.log.info(
            "gateway opencode typing state=%s recipients=%s",
            "started" if started else "stopped",
            recipients,
        )
        return True
    except Exception as exc:
        client.log.warning(
            "gateway opencode typing failed recipients=%s: %s",
            recipients,
            exc,
        )
        return False


async def _submit_run_to_opencode(
    run: DataEntryRun, *, fragments: list[str] | None = None
) -> list[str] | None:
    config = run_opencode_config(run)
    if not config:
        return []
    prompt_lines = [
        str(item or "").strip() for item in (fragments or []) if str(item or "").strip()
    ]
    if not prompt_lines:
        prompt_lines = [
            str(row.text or "").strip()
            for row in _fragments_for_run(run)
            if str(row.text or "").strip()
        ]
    if not prompt_lines:
        return []
    responses: list[str] = []
    progress_message_id = ""
    second_dot_sent = False
    permission_task = None
    seen_permission_ids: set[str] = set()
    streamed_text = ""
    pending_text = ""

    if _run_uses_xmpp_gateway_channel(run) and _opencode_output_enabled(
        run, "progress"
    ):
        progress_message_id = await _send_xmpp_progress_message(run, ".")
    if _run_uses_xmpp_gateway_channel(run):
        permission_task = asyncio.create_task(
            _watch_pending_permissions(run, seen_permission_ids)
        )
    await _set_run_opencode_busy(run, True, prompt_lines=prompt_lines)
    try:
        for prompt in prompt_lines:
            attempted_rotation = False
            prompt_started_at = time.monotonic()
            if _run_uses_xmpp_gateway_channel(run):
                stream_error = ""
                while True:
                    async for item in opencode_adapter.stream_message(
                        config=config, prompt=prompt
                    ):
                        item_type = str(item.get("type") or "")
                        if (
                            progress_message_id
                            and not second_dot_sent
                            and item_type in {"status", "part", "final"}
                            and _opencode_output_enabled(run, "progress")
                        ):
                            progress_message_id = (
                                await _advance_xmpp_progress_message(
                                    run,
                                    progress_message_id,
                                    "..",
                                )
                            ) or progress_message_id
                            second_dot_sent = True
                        if item_type == "part":
                            part_type = str(item.get("part_type") or "").strip().lower()
                            if part_type == "step-finish":
                                session_totals = await _accumulate_opencode_accounting(
                                    run, dict(item.get("part") or {})
                                )
                                await _notify_run_xmpp_quote_if_enabled(
                                    run,
                                    _format_opencode_accounting(
                                        dict(item.get("part") or {}),
                                        session_totals,
                                        elapsed_ms=int(
                                            (time.monotonic() - prompt_started_at)
                                            * 1000
                                        ),
                                    ),
                                    setting_key="accounting",
                                )
                            elif part_type == "tool":
                                part_payload = dict(item.get("part") or {})
                                if (
                                    str(
                                        dict(part_payload.get("state") or {}).get(
                                            "status"
                                        )
                                        or ""
                                    )
                                    == "pending"
                                ):
                                    pending_permissions = (
                                        await _refresh_pending_permissions(run)
                                    )
                                    if pending_permissions:
                                        await _notify_run_xmpp_quote_if_enabled(
                                            run,
                                            _format_permission_request(
                                                dict(pending_permissions[0] or {})
                                            ),
                                            setting_key="permissions",
                                        )
                                if not _opencode_output_enabled(run, "tools"):
                                    continue
                                preview_text = _format_tool_part_message(
                                    part_payload,
                                    run=run,
                                )
                                full_text = _full_tool_part_message(part_payload)
                                message_id = await _send_run_xmpp_message(
                                    run, preview_text, quoted=True
                                )
                                if (
                                    message_id
                                    and preview_text.strip() != full_text.strip()
                                ):
                                    await _store_expandable_message(
                                        run,
                                        message_id=message_id,
                                        full_text=full_text,
                                    )
                                    await _react_to_run_message(
                                        run,
                                        target_message_id=message_id,
                                        emoji="➕",
                                    )
                            elif part_type == "step-start":
                                await _notify_run_xmpp_quote_if_enabled(
                                    run, "step-start", setting_key="progress"
                                )
                            elif part_type == "reasoning":
                                reasoning_text = str(item.get("text") or "").strip()
                                if reasoning_text:
                                    await _notify_run_xmpp_quote_if_enabled(
                                        run, reasoning_text, setting_key="thinking"
                                    )
                            elif part_type and part_type != "text":
                                await _notify_run_xmpp_quote_if_enabled(
                                    run,
                                    str(item.get("text") or ""),
                                    setting_key="progress",
                                )
                        elif item_type == "final":
                            final_texts = [
                                str(row or "")
                                for row in (item.get("texts") or [])
                                if str(row or "").strip()
                            ]
                            final_joined = "\n".join(final_texts).strip()
                            if pending_text.strip():
                                await _send_run_output_if_enabled(
                                    run, pending_text.strip()
                                )
                                streamed_text += pending_text.strip()
                                pending_text = ""
                            if final_joined:
                                remainder = final_joined
                                if streamed_text and final_joined.startswith(
                                    streamed_text
                                ):
                                    remainder = final_joined[
                                        len(streamed_text) :
                                    ].lstrip()
                                if remainder:
                                    responses.append(remainder)
                        elif item_type == "stream.warning":
                            continue
                        elif item_type == "delta":
                            delta_text = str(item.get("text") or "")
                            if delta_text and _opencode_output_enabled(run, "stream"):
                                pending_text += delta_text
                                while True:
                                    chunk, pending_text = _next_text_chunk(pending_text)
                                    if not chunk:
                                        break
                                    await _send_run_output_if_enabled(run, chunk)
                                    streamed_text += chunk
                        elif item_type == "error":
                            stream_error = str(
                                item.get("text") or "OpenCode stream failed."
                            )
                            break
                    if responses:
                        break
                    try:
                        detail = await opencode_adapter.submit_message_detail(
                            config=config, prompt=prompt
                        )
                        rows = list(detail.get("texts") or [])
                        responses.extend(rows)
                        for part in list(detail.get("parts") or []):
                            part_type = (
                                str(dict(part).get("type") or "").strip().lower()
                            )
                            if part_type == "step-finish":
                                session_totals = await _accumulate_opencode_accounting(
                                    run, dict(part or {})
                                )
                                await _notify_run_xmpp_quote_if_enabled(
                                    run,
                                    _format_opencode_accounting(
                                        dict(part or {}),
                                        session_totals,
                                        elapsed_ms=int(
                                            (time.monotonic() - prompt_started_at)
                                            * 1000
                                        ),
                                    ),
                                    setting_key="accounting",
                                )
                        break
                    except Exception as exc:
                        if not attempted_rotation and any(
                            token in str(exc)
                            for token in ["HTTP 502", "HTTP 503", "HTTP 504"]
                        ):
                            attempted_rotation = True
                            await _rotate_opencode_session(run)
                            config = run_opencode_config(run)
                            await _notify_run_xmpp_quote_if_enabled(
                                run,
                                "OpenCode session rotated after upstream failure; retrying on a fresh session.",
                                setting_key="progress",
                            )
                            continue
                        if stream_error:
                            raise opencode_adapter.OpenCodeAdapterError(stream_error)
                        raise
                    break
            else:
                rows = await opencode_adapter.submit_message(
                    config=config, prompt=prompt
                )
                responses.extend(rows)
    finally:
        await _set_run_opencode_busy(run, False)
        if permission_task is not None:
            permission_task.cancel()
            try:
                await permission_task
            except asyncio.CancelledError:
                pass
    if _run_uses_xmpp_gateway_channel(run) and pending_text.strip():
        await _send_run_output_if_enabled(run, pending_text.strip())
        streamed_text += pending_text.strip()
        pending_text = ""
    if _run_uses_xmpp_gateway_channel(run) and streamed_text and not responses:
        return None
    return responses


async def run_active_adapter(user) -> DataEntryActionResult:
    run = await get_active_run(user)
    if run is None:
        return DataEntryActionResult(
            handled=True, responses=[inactive_feedback(attempted_command=True)]
        )
    config = run_opencode_config(run)
    if not config:
        return DataEntryActionResult(
            handled=True,
            responses=["Active gather has no OpenCode adaptor configured."],
        )
    try:
        responses = await _submit_run_to_opencode(run)
    except Exception as exc:
        return DataEntryActionResult(
            handled=True,
            responses=[f"OpenCode live run failed: {exc}"],
            response_kinds=["error"],
        )
    return DataEntryActionResult(
        handled=True, responses=responses or ["OpenCode returned no text output."]
    )


async def set_opencode_output_mode(
    user, args: list[str] | tuple[str, ...]
) -> DataEntryActionResult:
    run = await get_active_run(user)
    if run is None:
        return DataEntryActionResult(
            handled=True, responses=[inactive_feedback(attempted_command=True)]
        )
    config = run_opencode_config(run)
    if not config:
        return DataEntryActionResult(
            handled=True,
            responses=[
                ".output is only available for an active OpenCode-linked gather."
            ],
            response_kinds=["error"],
        )
    normalized_args = [
        str(item or "").strip().lower()
        for item in (args or [])
        if str(item or "").strip()
    ]
    preset_name = "short"
    if normalized_args and normalized_args[0] in OPENCODE_OUTPUT_PRESETS:
        preset_name = normalized_args[0]
        normalized_args = normalized_args[1:]
    settings_payload = dict(OPENCODE_OUTPUT_PRESETS[preset_name])
    invalid_tokens: list[str] = []
    for token in normalized_args:
        if not _apply_output_flag_token(settings_payload, token):
            invalid_tokens.append(token)
    if invalid_tokens:
        return DataEntryActionResult(
            handled=True,
            responses=[
                "Unknown .output option: " + ", ".join(invalid_tokens),
                "Try .output, .output normal, .output xshort, .output all, or flags like thinking=off tools=off.",
            ],
            response_kinds=["error", "info"],
        )

    def _apply():
        row = DataEntryRun.objects.get(id=run.id)
        _set_run_opencode_output_settings(row, settings_payload=settings_payload)

    await sync_to_async(_apply)()
    return DataEntryActionResult(
        handled=True,
        responses=[
            f"OpenCode output mode set to {preset_name}.",
            _format_opencode_output_settings_summary(settings_payload),
        ],
        response_kinds=["info", "value"],
    )


async def clear_definition_opencode_context(
    definition: DataEntryDefinition,
) -> tuple[OpenCodeSessionLink | None, str]:
    config = definition_opencode_config(definition)
    if not config:
        raise opencode_adapter.OpenCodeAdapterError(
            "This gatherer is not linked to an OpenCode session."
        )
    created = await opencode_adapter.create_session(config=config)
    new_session_id = str(created.get("id") or "").strip()
    if not new_session_id:
        raise opencode_adapter.OpenCodeAdapterError(
            "OpenCode did not return a new session id."
        )
    try:
        detail = await opencode_adapter.fetch_session_detail(
            config=config,
            session_id=new_session_id,
        )
    except Exception:
        detail = dict(created or {})

    def _apply():
        row = DataEntryDefinition.objects.select_related(
            "opencode_session",
            "group",
            "group__opencode_session",
        ).get(id=definition.id)
        resolved = definition_opencode_config(row)
        session_link = None
        session_link_id = int(resolved.get("session_link_id") or 0)
        if session_link_id > 0:
            previous_link = OpenCodeSessionLink.objects.select_related("server").get(
                id=session_link_id,
                user=row.user,
            )
            resolved_name = (
                str(detail.get("name") or "").strip()
                or str(detail.get("title") or "").strip()
                or f"{row.name} context {new_session_id[-8:]}"
            )
            session_link, _ = OpenCodeSessionLink.objects.update_or_create(
                user=row.user,
                server=previous_link.server,
                remote_session_id=new_session_id,
                defaults={
                    "name": resolved_name,
                    "remote_name": (
                        str(detail.get("name") or "").strip()
                        or str(detail.get("title") or "").strip()
                    ),
                    "metadata": dict(detail or created or {}),
                    "active": True,
                },
            )
            row.opencode_session = session_link
            row.save(update_fields=["opencode_session", "updated_at"])
            return session_link, new_session_id

        settings_payload = dict(getattr(row, "settings", {}) or {})
        settings_payload[DEFINITION_ADAPTER_SESSION_ID_KEY] = new_session_id
        row.settings = settings_payload
        row.save(update_fields=["settings", "updated_at"])
        return None, new_session_id

    session_link, session_id = await sync_to_async(_apply)()
    return session_link, session_id


def _definition_session_log_single(definition: DataEntryDefinition) -> bool:
    return bool(
        (getattr(definition, "settings", {}) or {}).get(
            DEFINITION_SESSION_LOG_SINGLE_KEY
        )
    )


def _definition_session_log_default_level(definition: DataEntryDefinition) -> float:
    try:
        return float(
            (getattr(definition, "settings", {}) or {}).get(
                DEFINITION_SESSION_LOG_DEFAULT_LEVEL_KEY
            )
            or 0
        )
    except (TypeError, ValueError):
        return 0.0


def _is_session_log_single_mode(run: DataEntryRun) -> bool:
    return bool((getattr(run, "settings", {}) or {}).get(RUN_SESSION_LOG_SINGLE_KEY))


def _initial_run_settings_for_definition(definition: DataEntryDefinition):
    settings: dict = {}
    opencode_model_id = str(
        dict(getattr(definition, "settings", {}) or {}).get(
            DEFINITION_OPENCODE_MODEL_ID_KEY
        )
        or ""
    ).strip()
    opencode_provider_id = str(
        dict(getattr(definition, "settings", {}) or {}).get(
            DEFINITION_OPENCODE_PROVIDER_ID_KEY
        )
        or ""
    ).strip()
    if opencode_model_id:
        settings[RUN_OPENCODE_MODEL_ID_KEY] = opencode_model_id
    if opencode_provider_id:
        settings[RUN_OPENCODE_PROVIDER_ID_KEY] = opencode_provider_id
    selected_ai_id = int(
        dict(getattr(definition, "settings", {}) or {}).get(DEFINITION_AI_MODEL_ID_KEY)
        or 0
    )
    if selected_ai_id > 0:
        settings[RUN_AI_MODEL_ID_KEY] = selected_ai_id
    if definition_persist_enabled(definition):
        persist_amount = definition_persist_amount(definition)
        settings[RUN_PERSIST_ENABLED_KEY] = True
        settings[RUN_PERSIST_UNLIMITED_KEY] = persist_amount == 0
        if persist_amount > 0:
            settings[RUN_PERSIST_REMAINING_KEY] = persist_amount
    if (
        definition.entry_type == DataEntryDefinition.EntryType.SESSION_LOG
        and _definition_session_log_single(definition)
    ):
        settings[RUN_SESSION_LOG_SINGLE_KEY] = True
    return settings


def _persist_state_for_run(run: DataEntryRun) -> tuple[bool, bool, int]:
    settings = dict(getattr(run, "settings", {}) or {})
    enabled = bool(settings.get(RUN_PERSIST_ENABLED_KEY))
    unlimited = bool(settings.get(RUN_PERSIST_UNLIMITED_KEY))
    remaining = normalize_persist_amount(
        settings.get(RUN_PERSIST_REMAINING_KEY), default=0
    )
    if unlimited and enabled:
        return True, True, 0
    if enabled and remaining and remaining > 0:
        return True, False, int(remaining)
    return False, False, 0


def _persist_status_line(run: DataEntryRun) -> str:
    enabled, unlimited, remaining = _persist_state_for_run(run)
    if not enabled:
        return ""
    if unlimited:
        return "Persist entries left: unlimited."
    return f"Persist entries left including this one: {remaining}."


def _timezone_label_for_user(user) -> str:
    configured = str(getattr(user, "timezone", "") or "").strip()
    if configured:
        return configured
    resolved = _timezone_for_user(user)
    key = str(getattr(resolved, "key", "") or "").strip()
    if key:
        return key
    return str(timezone.get_current_timezone_name() or "UTC")


def _last_entry_status_line(run: DataEntryRun) -> str:
    timezone_label = _timezone_label_for_user(getattr(run, "user", None))
    latest_entry = (
        DataEntryEntry.objects.filter(user=run.user, definition=run.definition)
        .order_by("-created_at")
        .first()
    )
    if latest_entry is None:
        return f"Last entry: none yet (timezone: {timezone_label})."
    created_at = latest_entry.created_at
    if timezone.is_naive(created_at):
        created_at = timezone.make_aware(created_at, ZoneInfo("UTC"))
    local_created_at = timezone.localtime(created_at, _timezone_for_user(run.user))
    timestamp = local_created_at.strftime("%Y-%m-%d %H:%M %Z")
    return f"Last entry: {timestamp} (timezone: {timezone_label})."


def _candidate_ai_model_labels(ai_row: AI) -> list[str]:
    model = str(getattr(ai_row, "model", "") or "").strip()
    name = str(getattr(ai_row, "name", "") or "").strip()
    base_url = str(getattr(ai_row, "base_url", "") or "").strip()
    labels = [f"#{ai_row.id}"]
    if name:
        labels.append(name)
    if model:
        labels.append(model)
    if name and model:
        labels.append(f"{name}@{model}")
    if model and base_url:
        labels.append(f"{model}@{base_url}")
    elif base_url:
        labels.append(base_url)
    return labels


def _provider_display_name(ai_row: AI) -> str:
    name = str(getattr(ai_row, "name", "") or "").strip()
    if name:
        return name
    base_url = str(getattr(ai_row, "base_url", "") or "").strip()
    if base_url:
        return base_url
    model = str(getattr(ai_row, "model", "") or "").strip()
    if model:
        return model
    return f"Provider #{ai_row.id}"


def _normalize_available_ai_models(raw_rows, *, current_model: str = "") -> list[dict]:
    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in list(raw_rows or []):
        if isinstance(item, str):
            name = str(item or "").strip()
            provider_model = name
        elif isinstance(item, dict):
            name = str(item.get("name") or item.get("provider_model") or "").strip()
            provider_model = str(
                item.get("provider_model") or item.get("model") or name
            ).strip()
        else:
            continue
        if not provider_model:
            continue
        if not name:
            name = provider_model
        key = (name.lower(), provider_model.lower())
        if key in seen:
            continue
        seen.add(key)
        rows.append({"name": name, "provider_model": provider_model})
    current = str(current_model or "").strip()
    if current and current.lower() not in {
        str(row.get("provider_model") or "").strip().lower() for row in rows
    }:
        rows.insert(0, {"name": current, "provider_model": current})
    return rows


def _saved_provider_models(ai_row: AI) -> list[dict]:
    return _normalize_available_ai_models(
        getattr(ai_row, "available_models", []),
        current_model=str(getattr(ai_row, "model", "") or "").strip(),
    )


def _provider_model_labels(row: dict, *, index: int) -> list[str]:
    name = str(row.get("name") or "").strip()
    provider_model = str(row.get("provider_model") or "").strip()
    labels = [str(index), f"#{index}"]
    if name:
        labels.append(name)
    if provider_model:
        labels.append(provider_model)
    if name and provider_model:
        labels.append(f"{name}@{provider_model}")
    return [label for label in labels if label]


def _gateway_profile_settings(user) -> dict:
    profile, _ = UserGatewayProfile.objects.get_or_create(user=user)
    return dict(getattr(profile, "settings", {}) or {})


def _default_ai_for_user(user):
    settings = _gateway_profile_settings(user)
    selected_id = int(settings.get(PROFILE_DEFAULT_AI_MODEL_ID_KEY) or 0)
    if selected_id > 0:
        row = AI.objects.filter(user=user, id=selected_id).order_by("id").first()
        if row is not None:
            return row
    return None


def _save_default_ai_for_user(user, ai_row: AI):
    profile, _ = UserGatewayProfile.objects.get_or_create(user=user)
    settings = dict(getattr(profile, "settings", {}) or {})
    settings[PROFILE_DEFAULT_AI_MODEL_ID_KEY] = int(ai_row.id)
    profile.settings = settings
    profile.save(update_fields=["settings", "updated_at"])


def _opencode_model_labels(row: dict) -> list[str]:
    option_number = str(row.get("number") or "").strip()
    model_id = str(row.get("model_id") or "").strip()
    provider_id = str(row.get("provider_id") or "").strip()
    display_name = str(row.get("display_name") or "").strip()
    labels: list[str] = []
    if option_number:
        labels.append(option_number)
        labels.append(f"#{option_number}")
    if model_id:
        labels.append(model_id)
    if provider_id and model_id:
        labels.append(f"{provider_id}/{model_id}")
    if display_name:
        labels.append(display_name)
    return [label for label in labels if label]


def _normalize_data_tag_name(value: str) -> str:
    return " ".join(str(value or "").strip().split()).lower()


def _tag_content_sync(tag: DataEntryEntryTag) -> str:
    entry = tag.entry
    if str(tag.content_variant or "") == DataEntryEntryTag.ContentVariant.TRANSFORMED:
        return str(getattr(entry, "transformed_text", "") or "").strip()
    return str(getattr(entry, "original_text", "") or "").strip()


def _resolve_ai_sync(user, *, run=None, definition=None):
    selected_ids = []
    if run is not None:
        selected_ids.append(
            int(dict(getattr(run, "settings", {}) or {}).get(RUN_AI_MODEL_ID_KEY) or 0)
        )
    if definition is not None:
        selected_ids.append(
            int(
                dict(getattr(definition, "settings", {}) or {}).get(
                    DEFINITION_AI_MODEL_ID_KEY
                )
                or 0
            )
        )
    for candidate_id in selected_ids:
        if candidate_id > 0:
            row = AI.objects.filter(user=user, id=candidate_id).order_by("id").first()
            if row is not None:
                return row
    row = _default_ai_for_user(user)
    if row is not None:
        return row
    return AI.objects.filter(user=user).order_by("id").first()


def _active_opencode_model_selection(run: DataEntryRun) -> tuple[str, str]:
    settings = dict(getattr(run, "settings", {}) or {})
    definition_settings = dict(getattr(run.definition, "settings", {}) or {})
    model_id = (
        str(settings.get(RUN_OPENCODE_MODEL_ID_KEY) or "").strip()
        or str(definition_settings.get(DEFINITION_OPENCODE_MODEL_ID_KEY) or "").strip()
    )
    provider_id = (
        str(settings.get(RUN_OPENCODE_PROVIDER_ID_KEY) or "").strip()
        or str(
            definition_settings.get(DEFINITION_OPENCODE_PROVIDER_ID_KEY) or ""
        ).strip()
    )
    return model_id, provider_id


async def _numbered_opencode_models(
    run: DataEntryRun,
) -> tuple[list[dict], tuple[str, str]]:
    config = run_opencode_config(run)
    rows = await opencode_adapter.list_available_models(config=config)
    active_model_id, active_provider_id = _active_opencode_model_selection(run)
    numbered: list[dict] = []
    for index, row in enumerate(rows, start=1):
        current = dict(row or {})
        current["number"] = index
        model_id = str(current.get("model_id") or "").strip()
        provider_id = str(current.get("provider_id") or "").strip()
        current["is_current"] = bool(
            model_id
            and model_id == active_model_id
            and (not active_provider_id or provider_id == active_provider_id)
        )
        numbered.append(current)
    return numbered, (active_model_id, active_provider_id)


async def _active_ai_for_user(user, *, run=None):
    resolved_run = run or await get_active_run(user)
    definition = getattr(resolved_run, "definition", None)
    return await sync_to_async(_resolve_ai_sync)(
        user,
        run=resolved_run,
        definition=definition,
    )


async def _run_prompt_with_retries(
    prompt: list[dict],
    ai_row: AI,
    *,
    operation: str,
    max_attempts: int = 3,
):
    last_exc = None
    for attempt in range(max_attempts):
        try:
            return await ai_runner.run_prompt(prompt, ai_row, operation=operation)
        except Exception as exc:
            last_exc = exc
            if attempt >= max_attempts - 1:
                raise
            await asyncio.sleep(0.8 * (attempt + 1))
    if last_exc is not None:
        raise last_exc
    return ""


def _run_supports_persistent_done(run: DataEntryRun | None) -> bool:
    if run is None:
        return False
    return run.definition.entry_type in PERSISTENT_DONE_ENTRY_TYPES


def _next_persist_run_settings(run: DataEntryRun):
    enabled, unlimited, remaining = _persist_state_for_run(run)
    if not enabled:
        return None
    if unlimited:
        return {
            RUN_PERSIST_ENABLED_KEY: True,
            RUN_PERSIST_UNLIMITED_KEY: True,
        }
    if remaining <= 1:
        return None
    return {
        RUN_PERSIST_ENABLED_KEY: True,
        RUN_PERSIST_UNLIMITED_KEY: False,
        RUN_PERSIST_REMAINING_KEY: remaining - 1,
    }


def _continuation_response_line(saved_run: DataEntryRun, next_run: DataEntryRun) -> str:
    parts = [
        f"Saved '{saved_run.definition.name}'.",
        f"Continued '{next_run.definition.name}' ({_format_type_label(next_run.definition.entry_type)}).",
    ]
    persist_line = _persist_status_line(next_run)
    if persist_line:
        parts.append(persist_line)
    return " ".join(parts)


def _xmpp_user_domain() -> str:
    configured = str(getattr(settings, "XMPP_USER_DOMAIN", "") or "").strip()
    if configured:
        return configured
    component_jid = str(getattr(settings, "XMPP_JID", "") or "").strip()
    if "." in component_jid:
        return component_jid.split(".", 1)[1]
    fallback = str(getattr(settings, "DOMAIN", "") or "").strip()
    if fallback:
        return fallback
    return str(getattr(settings, "XMPP_ADDRESS", "") or "").strip()


def xmpp_jid_for_user(user) -> str:
    username = str(getattr(user, "username", "") or "").strip()
    domain = _xmpp_user_domain()
    if not username or not domain:
        return ""
    return f"{username}@{domain}"


def approval_xmpp_jid() -> str:
    domain = _xmpp_user_domain()
    if not domain:
        return ""
    return f"approval@{domain}"


def gateway_xmpp_jid() -> str:
    domain = _xmpp_user_domain()
    if not domain:
        return ""
    return f"gateway@{domain}"


async def notify_xmpp_user(user, lines: list[str] | tuple[str, ...]):
    recipient = xmpp_jid_for_user(user)
    if not recipient:
        return False
    normalized = [
        str(row or "").strip() for row in (lines or []) if str(row or "").strip()
    ]
    if not normalized:
        return False
    body = "\n".join(f"[>] {line}" for line in normalized)
    result = await transport.send_message_raw(
        "xmpp",
        recipient,
        body,
    )
    return bool(result)


async def _send_approval_message(run: DataEntryRun, fragments: list[str]) -> str:
    recipient = str(
        getattr(run, "channel_identifier", "") or ""
    ).strip() or xmpp_jid_for_user(run.user)
    runtime = transport.get_runtime_client("xmpp")
    client = getattr(runtime, "client", None)
    sender_jid = approval_xmpp_jid()
    if not recipient or client is None or not sender_jid:
        return ""
    body = "\n".join(
        [
            "Approval queue ready:",
            *[f"🔵 {row}" for row in fragments if str(row or "").strip()],
        ]
    )
    if not body.strip():
        return ""
    return await client.send_xmpp_message(
        recipient,
        sender_jid,
        body,
        use_omemo_encryption=False,
    )


async def handle_approval_reaction(
    user, *, target_message_id: str, emoji: str, remove: bool
) -> bool:
    if bool(remove) or str(emoji or "").strip() != "🔵":
        return False

    def _match_run():
        for run in (
            DataEntryRun.objects.select_related("definition", "user")
            .filter(user=user)
            .order_by("-updated_at", "-created_at")
        ):
            settings_payload = dict(getattr(run, "settings", {}) or {})
            if (
                str(settings_payload.get(RUN_APPROVAL_MESSAGE_ID_KEY) or "").strip()
                == str(target_message_id or "").strip()
            ):
                return run
        return None

    run = await sync_to_async(_match_run)()
    if run is None:
        return False
    settings_payload = dict(getattr(run, "settings", {}) or {})
    if settings_payload.get(RUN_APPROVAL_APPROVED_AT_KEY):
        return True
    settings_payload[RUN_APPROVAL_APPROVED_AT_KEY] = int(time.time() * 1000)
    run.settings = settings_payload
    await sync_to_async(run.save)(update_fields=["settings", "updated_at"])

    runtime = transport.get_runtime_client("xmpp")
    client = getattr(runtime, "client", None)
    recipient = str(
        getattr(run, "channel_identifier", "") or ""
    ).strip() or xmpp_jid_for_user(run.user)
    sender_jid = approval_xmpp_jid()
    if client is not None and recipient and sender_jid:
        await client.send_xmpp_reaction(
            recipient,
            sender_jid,
            target_xmpp_id=str(target_message_id or ""),
            emoji="✅",
            remove=False,
        )
    try:
        await _submit_run_to_opencode(run)
    except Exception:
        return True
    return True


def parse_daily_time_expression(value: str):
    text = str(value or "").strip().lower()
    if not text.startswith("daily@"):
        return None
    clock = text.split("@", 1)[1].strip()
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(clock, fmt).time()
        except ValueError:
            continue
    return None


def format_daily_time_expression(hour: str, minute: str) -> str:
    hour_text = str(hour or "").strip()
    minute_text = str(minute or "").strip()
    if not hour_text and not minute_text:
        return ""
    if not (hour_text.isdigit() and minute_text.isdigit()):
        return ""
    hour_value = int(hour_text)
    minute_value = int(minute_text)
    if hour_value < 0 or hour_value > 23 or minute_value < 0 or minute_value > 59:
        return ""
    return f"daily@{hour_value:02d}:{minute_value:02d}:00"


def _clean_decimal_text(value) -> str:
    text = format(Decimal(str(value)), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _normalize_schedule_unit(value: str) -> str:
    return SCHEDULE_UNIT_ALIASES.get(str(value or "").strip().lower(), "")


def _parse_schedule_amount(value: str) -> Decimal | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        amount = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if amount <= 0:
        return None
    return amount


def _format_every_phrase(amount: Decimal, unit: str) -> str:
    normalized_unit = _normalize_schedule_unit(unit)
    if not normalized_unit:
        return ""
    quantity = _clean_decimal_text(amount)
    if amount == Decimal("1"):
        return f"every 1 {normalized_unit[:-1]}"
    return f"every {quantity} {normalized_unit}"


def format_interval_expression(value: str, unit: str) -> str:
    amount = _parse_schedule_amount(value)
    normalized_unit = _normalize_schedule_unit(unit)
    if amount is None or not normalized_unit:
        return ""
    if normalized_unit in {"seconds", "minutes", "hours", "days", "weeks"}:
        total_seconds = amount * SECONDS_PER_UNIT[normalized_unit]
        for candidate_unit in ("weeks", "days", "hours", "minutes", "seconds"):
            factor = SECONDS_PER_UNIT[candidate_unit]
            candidate_amount = total_seconds / factor
            if candidate_amount == candidate_amount.to_integral_value():
                return _format_every_phrase(candidate_amount, candidate_unit)
        return _format_every_phrase(amount, normalized_unit)
    if normalized_unit == "years":
        months = amount * Decimal("12")
        if months == months.to_integral_value():
            if months % Decimal("12") == 0:
                return _format_every_phrase(months / Decimal("12"), "years")
            return _format_every_phrase(months, "months")
    return _format_every_phrase(amount, normalized_unit)


def parse_schedule_expression(value: str) -> ScheduleInterval | None:
    text = str(value or "").strip().lower()
    if not text:
        return None
    if parse_daily_time_expression(text) is not None:
        return ScheduleInterval(amount=Decimal("1"), unit="days")
    if text in SCHEDULE_KEYWORDS:
        amount, unit = SCHEDULE_KEYWORDS[text]
        return ScheduleInterval(amount=Decimal(amount), unit=unit)
    if text.startswith("every "):
        text = text[6:].strip()
    match = re.match(r"^(\d+(?:\.\d+)?)\s*([a-z]+)$", text)
    if not match:
        return None
    amount = _parse_schedule_amount(match.group(1))
    unit = _normalize_schedule_unit(match.group(2))
    if amount is None or not unit:
        return None
    return ScheduleInterval(amount=amount, unit=unit)


def _days_in_month(year: int, month: int) -> int:
    return calendar.monthrange(year, month)[1]


def _add_months(anchor, months: int):
    if months == 0:
        return anchor
    month_index = (anchor.month - 1) + months
    year = anchor.year + month_index // 12
    month = month_index % 12 + 1
    day = min(anchor.day, _days_in_month(year, month))
    return anchor.replace(year=year, month=month, day=day)


def _add_years(anchor, years: int):
    if years == 0:
        return anchor
    year = anchor.year + years
    day = min(anchor.day, _days_in_month(year, anchor.month))
    return anchor.replace(year=year, day=day)


def add_schedule_interval(anchor, interval: ScheduleInterval):
    amount = interval.amount
    unit = interval.unit
    if unit in SECONDS_PER_UNIT:
        seconds = float(amount * SECONDS_PER_UNIT[unit])
        return anchor + timedelta(seconds=seconds)
    if unit == "months":
        whole = int(amount.to_integral_value(rounding=ROUND_FLOOR))
        result = _add_months(anchor, whole)
        remainder = amount - Decimal(whole)
        if remainder > 0:
            next_month = _add_months(result, 1)
            result = result + (next_month - result) * float(remainder)
        return result
    if unit == "years":
        whole = int(amount.to_integral_value(rounding=ROUND_FLOOR))
        result = _add_years(anchor, whole)
        remainder = amount - Decimal(whole)
        if remainder > 0:
            months = remainder * Decimal("12")
            whole_months = int(months.to_integral_value(rounding=ROUND_FLOOR))
            result = _add_months(result, whole_months)
            month_remainder = months - Decimal(whole_months)
            if month_remainder > 0:
                next_month = _add_months(result, 1)
                result = result + (next_month - result) * float(month_remainder)
        return result
    return anchor


def split_interval_schedule_expression(value: str) -> tuple[str, str]:
    interval = parse_schedule_expression(value)
    if interval is None:
        return "", ""
    return _clean_decimal_text(interval.amount), interval.unit


def describe_schedule_expression(value: str) -> str:
    text = str(value or "").strip()
    daily_time = parse_daily_time_expression(text)
    if daily_time is not None:
        return f"Daily at {daily_time.strftime('%H:%M:%S')}"
    interval = parse_schedule_expression(text)
    if interval is None:
        return "Manual only"
    normalized = format_interval_expression(
        _clean_decimal_text(interval.amount),
        interval.unit,
    )
    normalized_interval = parse_schedule_expression(normalized)
    if normalized_interval is None:
        normalized_interval = interval
    amount = normalized_interval.amount
    unit = normalized_interval.unit
    if amount == Decimal("1"):
        singular = {
            "seconds": "second",
            "minutes": "minute",
            "hours": "hour",
            "days": "day",
            "weeks": "week",
            "months": "month",
            "years": "year",
        }[unit]
        return f"Every {singular}"
    return f"Every {_clean_decimal_text(amount)} {unit}"


def _open_run_queryset(user):
    return DataEntryRun.objects.select_related(
        "definition",
        "definition__opencode_session",
        "definition__opencode_session__server",
        "definition__group",
        "definition__group__opencode_session",
        "definition__group__opencode_session__server",
    ).filter(
        user=user,
        status__in=ACTIVE_RUN_STATUSES | SCHEDULED_RUN_STATUSES,
    )


def _interactive_run_queryset(user):
    return DataEntryRun.objects.select_related(
        "definition",
        "definition__opencode_session",
        "definition__opencode_session__server",
        "definition__group",
        "definition__group__opencode_session",
        "definition__group__opencode_session__server",
    ).filter(
        user=user,
        status__in=INTERACTIVE_RUN_STATUSES,
    )


def _scheduled_run_queryset(user):
    return DataEntryRun.objects.select_related(
        "definition",
        "definition__opencode_session",
        "definition__opencode_session__server",
        "definition__group",
        "definition__group__opencode_session",
        "definition__group__opencode_session__server",
    ).filter(
        user=user,
        status__in=SCHEDULED_RUN_STATUSES,
    )


def _current_active_run(user):
    return (
        _interactive_run_queryset(user).order_by("-updated_at", "-created_at").first()
    )


def _next_scheduled_run(user):
    return (
        _scheduled_run_queryset(user)
        .order_by(
            "scheduled_for",
            "definition__sort_order",
            "created_at",
            "updated_at",
        )
        .first()
    )


def _latest_run_for_definition(definition: DataEntryDefinition):
    return definition.runs.order_by(
        "-scheduled_for", "-started_at", "-created_at"
    ).first()


def _latest_run_anchor_for_definition(definition: DataEntryDefinition):
    annotated_field_names = (
        "latest_run_scheduled_for",
        "latest_run_started_at",
        "latest_run_created_at",
    )
    if any(hasattr(definition, field_name) for field_name in annotated_field_names):
        return (
            getattr(definition, "latest_run_scheduled_for", None)
            or getattr(definition, "latest_run_started_at", None)
            or getattr(definition, "latest_run_created_at", None)
            or definition.created_at
        )
    latest_run = _latest_run_for_definition(definition)
    return (
        getattr(latest_run, "scheduled_for", None)
        or getattr(latest_run, "started_at", None)
        or getattr(latest_run, "created_at", None)
        or definition.created_at
    )


def next_due_at_for_definition(definition: DataEntryDefinition):
    anchor = _latest_run_anchor_for_definition(definition)
    user_timezone = _timezone_for_user(getattr(definition, "user", None))
    daily_time = parse_daily_time_expression(definition.schedule_expression)
    if daily_time is not None:
        local_anchor = anchor.astimezone(user_timezone)
        candidate = local_anchor.replace(
            hour=daily_time.hour,
            minute=daily_time.minute,
            second=daily_time.second,
            microsecond=0,
        )
        if candidate <= local_anchor:
            candidate += timedelta(days=1)
        return candidate
    interval = parse_schedule_expression(definition.schedule_expression)
    if interval is None:
        return None
    return add_schedule_interval(anchor, interval)


def _definition_by_name(user, name: str):
    normalized = _normalize_name(name)
    if not normalized:
        return None
    return DataEntryDefinition.objects.filter(
        user=user,
        normalized_name=normalized,
        active=True,
    ).first()


def _definition_any_by_name(user, name: str):
    normalized = _normalize_name(name)
    if not normalized:
        return None
    return DataEntryDefinition.objects.filter(
        user=user,
        normalized_name=normalized,
    ).first()


def _definitions_by_prefix(user, name: str, *, active_only: bool = True) -> list:
    """Resolve a gatherer name with prefix matching. Exact match wins; falls back to prefix."""
    normalized = _normalize_name(name)
    if not normalized:
        return []
    qs = DataEntryDefinition.objects.filter(user=user)
    if active_only:
        qs = qs.filter(active=True)
    exact = list(qs.filter(normalized_name=normalized))
    if exact:
        return exact
    return list(qs.filter(normalized_name__startswith=normalized).order_by("name"))


def _definitions_any_by_prefix(user, name: str) -> list:
    """Like _definitions_by_prefix but includes inactive definitions."""
    return _definitions_by_prefix(user, name, active_only=False)


def _fragments_for_run(run: DataEntryRun):
    return list(
        run.fragments.filter(deleted_at__isnull=True).order_by("ordinal", "created_at")
    )


def _render_fragment_text(run: DataEntryRun) -> str:
    rows = _fragments_for_run(run)
    return "\n".join(str(row.text or "") for row in rows).strip()


_BOOL_TRUTHY = {"y", "1", "yes", "true", "done", "ya", "ye", "on"}
_BOOL_FALSY = {"n", "0", "no", "false", "off"}


def _parse_bool(value: str) -> bool | None:
    normalized = str(value or "").strip().lower()
    if not normalized:
        return None
    if normalized in _BOOL_TRUTHY:
        return True
    if normalized in _BOOL_FALSY:
        return False
    return None


def boolean_value_error_feedback() -> str:
    return "Expected a boolean value. Try yes/no, y/n, true/false, on/off, or 1/0."


def _validate_numeric(entry_type: str, value: str) -> tuple[bool, str]:
    text = str(value or "").strip()
    if not text:
        return False, ""
    try:
        if entry_type == DataEntryDefinition.EntryType.INTEGER:
            int(text)
        elif entry_type == DataEntryDefinition.EntryType.FLOAT:
            float(text)
        else:
            return False, ""
    except Exception:
        return False, ""
    return True, text


def _session_log_state(run: DataEntryRun) -> dict:
    settings = dict(getattr(run, "settings", {}) or {})
    sl = dict(settings.get(RUN_SESSION_LOG_KEY) or {})
    return {
        "current_level": sl.get("current_level"),
        "groups": list(sl.get("groups") or []),
    }


def _session_log_total_readings(state: dict) -> int:
    return sum(len(g.get("readings") or []) for g in state.get("groups") or [])


def _save_session_log_state(run: DataEntryRun, state: dict):
    settings = dict(getattr(run, "settings", {}) or {})
    settings[RUN_SESSION_LOG_KEY] = state
    run.settings = settings
    run.save(update_fields=["settings", "updated_at"])


def _build_structured_payload(
    run: DataEntryRun, original_text: str, transformed_text: str
):
    entry_type = str(run.definition.entry_type or "")
    if entry_type == DataEntryDefinition.EntryType.STRING:
        return {"text": original_text, "transformed_text": transformed_text}
    if entry_type == DataEntryDefinition.EntryType.INTEGER:
        return {"value": int(original_text.strip())}
    if entry_type == DataEntryDefinition.EntryType.FLOAT:
        return {"value": float(original_text.strip())}
    if entry_type == DataEntryDefinition.EntryType.BOOLEAN:
        bool_value = _parse_bool(original_text)
        if bool_value is None:
            raise ValueError(boolean_value_error_feedback())
        return {"value": bool_value}
    if entry_type in {
        DataEntryDefinition.EntryType.BULLET_POINTS,
        DataEntryDefinition.EntryType.BULLET_POINTS_AI,
    }:
        original_items = [
            row.strip() for row in original_text.splitlines() if row.strip()
        ]
        transformed_items = [
            row.strip() for row in transformed_text.splitlines() if row.strip()
        ]
        return {
            "items": original_items,
            "transformed_items": transformed_items,
        }
    if entry_type in {
        DataEntryDefinition.EntryType.IMAGE,
        DataEntryDefinition.EntryType.VIDEO,
        DataEntryDefinition.EntryType.AUDIO,
    }:
        urls = [row.strip() for row in original_text.splitlines() if row.strip()]
        return {
            "media_type": entry_type,
            "items": [{"url": row} for row in urls],
            "text": original_text,
            "transformed_text": transformed_text,
        }
    if entry_type == DataEntryDefinition.EntryType.SESSION_LOG:
        state = _session_log_state(run)
        groups = state.get("groups") or []
        return {
            "groups": groups,
            "total_readings": _session_log_total_readings(state),
        }
    return {"text": original_text, "transformed_text": transformed_text}


def _opencode_attachment_staging_dir() -> Path:
    default_dir = (
        Path(getattr(settings, "BASE_DIR", Path.cwd())) / ".opencode-attachments"
    )
    configured = str(
        getattr(settings, "OPENCODE_ATTACHMENT_STAGING_DIR", "") or ""
    ).strip()
    if configured:
        return Path(configured)
    try:
        default_dir.mkdir(parents=True, exist_ok=True)
        return default_dir
    except OSError:
        fallback_dir = Path(tempfile.gettempdir()) / "gather-opencode-attachments"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        return fallback_dir


def _image_attachment_suffix(filename: str, *, index: int) -> str:
    safe_name = _sanitize_opencode_attachment_filename(filename, index=index)
    suffix = Path(safe_name).suffix.lower()
    if suffix == ".bin":
        return ".png"
    return suffix or ".png"


def _run_tesseract_ocr(*, content: bytes, filename: str, index: int) -> str:
    suffix = _image_attachment_suffix(filename, index=index)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temp_file:
            temp_file.write(content)
            temp_path = temp_file.name
        completed = subprocess.run(
            ["tesseract", temp_path, "stdout"],
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
    except FileNotFoundError:
        logger.warning("tesseract binary not available; skipping OCR image ingest")
        return ""
    except subprocess.TimeoutExpired:
        logger.warning("tesseract OCR timed out for %s", filename)
        return ""
    except Exception as exc:
        logger.warning("tesseract OCR failed for %s: %s", filename, exc)
        return ""
    finally:
        if temp_path:
            try:
                Path(temp_path).unlink(missing_ok=True)
            except Exception:
                pass
    if completed.returncode != 0:
        logger.warning(
            "tesseract OCR returned %s for %s: %s",
            completed.returncode,
            filename,
            str(completed.stderr or "").strip()[:300],
        )
        return ""
    lines = [
        line.strip()
        for line in str(completed.stdout or "").splitlines()
        if line.strip()
    ]
    return "\n".join(lines).strip()


async def _extract_attachment_ocr_text(
    *, content: bytes, filename: str, index: int
) -> str:
    return await sync_to_async(_run_tesseract_ocr)(
        content=content,
        filename=filename,
        index=index,
    )


def _collect_attachment_refs(payload) -> list[dict]:
    refs: list[dict] = []

    def _walk(node):
        if isinstance(node, dict):
            attachments = node.get("attachments")
            if isinstance(attachments, list):
                for item in attachments:
                    if isinstance(item, dict):
                        refs.append(dict(item))
            for value in node.values():
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(payload)
    return refs


def _sanitize_opencode_attachment_filename(filename: str, *, index: int) -> str:
    raw_name = os.path.basename(str(filename or "").strip())
    stem = Path(raw_name).stem or f"image-{index}"
    suffix = Path(raw_name).suffix.lower()
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-._") or f"image-{index}"
    if not suffix or suffix not in OPENCODE_IMAGE_SUFFIXES:
        suffix = ".bin"
    return f"{safe_stem}{suffix}"


def _store_opencode_attachment_file(
    run: DataEntryRun,
    *,
    content: bytes,
    filename: str,
    index: int,
) -> str:
    digest = hashlib.sha1(content).hexdigest()
    safe_name = _sanitize_opencode_attachment_filename(filename, index=index)
    root = _opencode_attachment_staging_dir()
    target_dir = root / f"user-{int(run.user_id or 0)}" / str(run.id)
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / f"{index:02d}-{digest[:12]}-{safe_name}"
    if not target_path.exists():
        target_path.write_bytes(content)
    return str(target_path)


def entry_type_supports_opencode_attachment_ingest(entry_type: str) -> bool:
    return str(entry_type or "") not in {
        DataEntryDefinition.EntryType.INTEGER,
        DataEntryDefinition.EntryType.FLOAT,
        DataEntryDefinition.EntryType.BOOLEAN,
        DataEntryDefinition.EntryType.SESSION_LOG,
    }


def _run_supports_opencode_attachment_ingest(run: DataEntryRun) -> bool:
    return entry_type_supports_opencode_attachment_ingest(run.definition.entry_type)


def _attachment_payloads(source_message=None, *, message_meta=None) -> list[dict]:
    payloads: list[dict] = []
    source_payload = dict(getattr(source_message, "message_meta", {}) or {})
    if source_payload:
        payloads.append(source_payload)
    meta_payload = dict(message_meta or {})
    if meta_payload:
        payloads.append(meta_payload)
    return payloads


async def _opencode_attachment_lines_for_message(
    run: DataEntryRun,
    *,
    service: str,
    source_message,
    message_meta=None,
) -> list[str]:
    payloads = _attachment_payloads(source_message, message_meta=message_meta)
    if not payloads:
        return []
    attachment_refs: list[dict] = []
    for payload in payloads:
        attachment_refs.extend(_collect_attachment_refs(payload))
    if not attachment_refs:
        return []
    source_service = str(
        getattr(source_message, "source_service", "")
        or service
        or run.service
        or "xmpp"
    ).strip()
    lines: list[str] = []
    ocr_enabled = definition_ocr_enabled(run.definition)
    allow_opencode_staging = bool(
        run_opencode_config(run)
    ) and _run_supports_opencode_attachment_ingest(run)
    for index, attachment_ref in enumerate(attachment_refs, start=1):
        fetched = await transport.fetch_attachment(source_service, dict(attachment_ref))
        if not fetched:
            continue
        content = fetched.get("content")
        content_type = str(fetched.get("content_type") or "").strip().lower()
        if not isinstance(content, (bytes, bytearray, memoryview)):
            continue
        if not content_type.startswith("image/"):
            continue
        filename = str(
            fetched.get("filename")
            or attachment_ref.get("filename")
            or f"image-{index}"
        ).strip()
        content_bytes = bytes(content)
        if ocr_enabled:
            ocr_text = await _extract_attachment_ocr_text(
                content=content_bytes,
                filename=filename,
                index=index,
            )
            if ocr_text:
                lines.append(ocr_text)
            continue
        if allow_opencode_staging:
            path = _store_opencode_attachment_file(
                run,
                content=content_bytes,
                filename=filename,
                index=index,
            )
            lines.append(f"{OPENCODE_ATTACHMENT_LINE_PREFIX} {path}")
    return lines


async def _merge_opencode_attachment_text(
    run: DataEntryRun,
    *,
    body: str,
    service: str,
    source_message,
    message_meta=None,
) -> str:
    if not definition_ocr_enabled(run.definition) and not run_opencode_config(run):
        return str(body or "")
    attachment_lines = await _opencode_attachment_lines_for_message(
        run,
        service=service,
        source_message=source_message,
        message_meta=message_meta,
    )
    if not attachment_lines:
        return str(body or "")
    parts = [str(body or "").strip(), *attachment_lines]
    return "\n".join(part for part in parts if part).strip()


async def has_active_run(user) -> bool:
    return bool(await sync_to_async(_current_active_run)(user))


async def get_active_run(user):
    return await sync_to_async(_current_active_run)(user)


async def get_next_scheduled_run(user):
    return await sync_to_async(_next_scheduled_run)(user)


async def create_definition(
    user,
    name: str,
    entry_type: str,
    group=None,
    schedule_expression: str = "",
    description: str = "",
    default_prompt: str = "",
    default_ai_enabled: bool = False,
    persist_enabled: bool = False,
    persist_amount=1,
    ocr_enabled: bool = False,
):
    resolved_type = _resolve_entry_type(entry_type)
    if not resolved_type:
        return DataEntryActionResult(
            handled=True,
            responses=[
                "Unknown type. Try text, text_ai, string, bullets, bullets_ai, int, float, session, image, video, or audio."
            ],
        )

    normalized_name = _normalize_name(name)
    if not normalized_name:
        return DataEntryActionResult(handled=True, responses=["Name is required."])
    schedule_value = str(schedule_expression or "").strip()
    if schedule_value and parse_schedule_expression(schedule_value) is None:
        return DataEntryActionResult(
            handled=True,
            responses=[
                "Unknown schedule. Try a daily time or a custom interval like every 4 hours."
            ],
        )
    interval_value, interval_unit = split_interval_schedule_expression(schedule_value)
    if interval_value and interval_unit:
        schedule_value = format_interval_expression(interval_value, interval_unit)
    resolved_persist_amount = normalize_persist_amount(
        persist_amount,
        default=1,
    )
    if resolved_persist_amount is None:
        return DataEntryActionResult(
            handled=True,
            responses=["Persist amount must be a whole number 0 or greater."],
        )

    def _create():
        existing = DataEntryDefinition.objects.filter(
            user=user,
            normalized_name=normalized_name,
        ).first()
        if existing is not None:
            return existing, False
        row = DataEntryDefinition.objects.create(
            user=user,
            group=group,
            name=" ".join(str(name or "").strip().split()),
            normalized_name=normalized_name,
            description=str(description or "").strip(),
            entry_type=resolved_type,
            schedule_expression=schedule_value,
            default_prompt=str(default_prompt or "").strip(),
            default_ai_enabled=(
                resolved_type
                in {
                    DataEntryDefinition.EntryType.MANUAL_TEXT_AI,
                    DataEntryDefinition.EntryType.BULLET_POINTS_AI,
                }
                or bool(default_ai_enabled and entry_type_supports_ai(resolved_type))
            ),
            settings=definition_settings_with_persist(
                definition_settings_with_ocr(
                    {},
                    enabled=bool(
                        ocr_enabled and entry_type_supports_ocr(resolved_type)
                    ),
                ),
                persist_enabled=bool(persist_enabled),
                persist_amount=int(resolved_persist_amount),
            ),
        )
        return row, True

    definition, created = await sync_to_async(_create)()
    if created:
        await sync_to_async(hub_billing.record_usage_for_user)(
            user,
            meter_code="gather_definitions",
            quantity=1,
            properties={
                "source": "gia",
                "definition_id": definition.id,
                "definition_name": str(definition.name or "").strip(),
                "entry_type": str(definition.entry_type or "").strip(),
            },
        )
        return DataEntryActionResult(
            handled=True,
            responses=[
                f"Created gatherer '{definition.name}' ({_format_type_label(definition.entry_type)}).",
                "Use .start <name> to begin. Commands can be shortened when unambiguous.",
            ],
        )
    return DataEntryActionResult(
        handled=True,
        responses=[
            f"Gatherer '{definition.name}' already exists.",
            "Use .start <name> to begin. Commands can be shortened when unambiguous.",
        ],
    )


async def start_run(
    user,
    *,
    name: str,
    service: str,
    channel_identifier: str,
    sender_identifier: str,
    help_level: str = "full",
):
    matches = await sync_to_async(_definitions_by_prefix)(user, name)
    if not matches:
        return DataEntryActionResult(
            handled=True,
            responses=[f"Gatherer '{name}' was not found."],
        )
    if len(matches) > 1:
        options = ", ".join(d.name for d in matches)
        return DataEntryActionResult(
            handled=True,
            responses=[f"Ambiguous: {options}. Be more specific."],
        )
    definition = matches[0]

    def _start():
        current = _current_active_run(user)
        if current is not None:
            return current, False, "active_exists"
        scheduled = (
            DataEntryRun.objects.filter(
                user=user,
                definition=definition,
                status=DataEntryRun.Status.SCHEDULED,
            )
            .order_by("scheduled_for", "created_at", "updated_at")
            .first()
        )
        if scheduled is not None:
            scheduled.status = DataEntryRun.Status.COLLECTING
            scheduled.ai_enabled = bool(
                definition.default_ai_enabled
                and entry_type_supports_ai(definition.entry_type)
            )
            scheduled.prompt_text = str(definition.default_prompt or "")
            refreshed_settings = dict(getattr(scheduled, "settings", {}) or {})
            refreshed_settings.update(_initial_run_settings_for_definition(definition))
            scheduled.settings = refreshed_settings
            scheduled.service = str(service or scheduled.service or "xmpp")
            scheduled.channel_identifier = str(
                channel_identifier or scheduled.channel_identifier or ""
            )
            scheduled.sender_identifier = str(
                sender_identifier or scheduled.sender_identifier or ""
            )
            scheduled.save(
                update_fields=[
                    "status",
                    "ai_enabled",
                    "prompt_text",
                    "settings",
                    "service",
                    "channel_identifier",
                    "sender_identifier",
                    "updated_at",
                ]
            )
            return scheduled, True, "promoted"
        row = DataEntryRun.objects.create(
            user=user,
            definition=definition,
            status=DataEntryRun.Status.COLLECTING,
            ai_enabled=bool(
                definition.default_ai_enabled
                and entry_type_supports_ai(definition.entry_type)
            ),
            prompt_text=str(definition.default_prompt or ""),
            service=str(service or "xmpp"),
            channel_identifier=str(channel_identifier or ""),
            sender_identifier=str(sender_identifier or ""),
            settings=_initial_run_settings_for_definition(definition),
        )
        return row, True, ""

    run, created, code = await sync_to_async(_start)()
    if not created and code == "active_exists":
        return DataEntryActionResult(
            handled=True,
            responses=[
                f"'{run.definition.name}' is already active. Use .save, .cancel, .help, or keep typing.",
            ],
        )

    verb = "Resumed" if code == "promoted" else "Started"
    return DataEntryActionResult(
        handled=True,
        responses=await sync_to_async(_start_messages_for_run)(
            run,
            verb=verb,
            help_level=help_level,
        ),
    )


async def append_fragment(
    user,
    *,
    text: str,
    service: str,
    channel_identifier: str,
    sender_identifier: str,
    source_message=None,
    message_meta=None,
):
    body = str(text or "")

    run = await get_active_run(user)
    if run is None:
        return DataEntryActionResult(
            handled=True,
            responses=[
                "No active gather. Use .create <name> <type> [schedule] or .start <name>.",
            ],
            response_kinds=["error"],
        )

    body = await _merge_opencode_attachment_text(
        run,
        body=body,
        service=service,
        source_message=source_message,
        message_meta=message_meta,
    )
    if not body.strip():
        return DataEntryActionResult(handled=False, responses=[])

    is_numeric, _value = _validate_numeric(run.definition.entry_type, body)
    if (
        run.definition.entry_type
        in {
            DataEntryDefinition.EntryType.INTEGER,
            DataEntryDefinition.EntryType.FLOAT,
        }
        and not is_numeric
    ):
        return DataEntryActionResult(
            handled=True,
            responses=[
                f"Expected a {_format_type_label(run.definition.entry_type).lower()} value. Use .undo to remove the previous fragment if needed.",
            ],
            response_kinds=["error"],
        )
    if run.definition.entry_type == DataEntryDefinition.EntryType.BOOLEAN:
        bool_value = _parse_bool(body)
        if bool_value is None:
            return DataEntryActionResult(
                handled=True,
                responses=[boolean_value_error_feedback()],
                response_kinds=["error"],
            )

    if run.definition.entry_type == DataEntryDefinition.EntryType.SESSION_LOG:
        text_stripped = body.strip()
        try:
            value = float(text_stripped)
        except ValueError:
            return DataEntryActionResult(
                handled=True,
                responses=[
                    "Expected a number. Use .set <value> to change the level or .save to finish."
                ],
                response_kinds=["error"],
            )

        def _append_session_log():
            state = _session_log_state(run)
            single_mode = _is_session_log_single_mode(run)
            current_level = state.get("current_level")
            groups = list(state.get("groups") or [])

            is_reading = False
            if single_mode:
                # In single mode the value is always a reading — no level-setting step.
                if current_level is None:
                    current_level = _definition_session_log_default_level(
                        run.definition
                    )
                    state["current_level"] = current_level
                if not groups or groups[-1].get("level") != current_level:
                    groups.append({"level": current_level, "readings": []})
                groups[-1]["readings"].append(value)
                state["groups"] = groups
                feedback = f"Logged {value:g}."
                is_reading = True
            elif current_level is None:
                state["current_level"] = value
                state["groups"] = groups
                feedback = f"Level set to {value:g}. Send numbers to log readings. Use .set <value> to change level. Use .save to save."
            else:
                if not groups or groups[-1].get("level") != current_level:
                    groups.append({"level": current_level, "readings": []})
                groups[-1]["readings"].append(value)
                state["groups"] = groups
                count = len(groups[-1]["readings"])
                feedback = f"Reading {count} logged at level {current_level:g}. Keep going or .save to save."
                is_reading = True

            fragments = list(run.fragments.order_by("-ordinal")[:1])
            ordinal = int(fragments[0].ordinal if fragments else 0) + 1
            DataEntryFragment.objects.create(
                user=user,
                run=run,
                ordinal=ordinal,
                text=text_stripped,
                source_service=str(service or "xmpp"),
                source_message=source_message,
                source_transport_message_id=str(
                    getattr(source_message, "id", "") or ""
                ),
                source_chat_id=str(channel_identifier or ""),
                sender_identifier=str(sender_identifier or ""),
            )
            run.status = DataEntryRun.Status.COLLECTING
            run.service = str(service or run.service or "xmpp")
            run.channel_identifier = str(
                channel_identifier or run.channel_identifier or ""
            )
            run.sender_identifier = str(
                sender_identifier or run.sender_identifier or ""
            )
            run.last_fragment_at = timezone.now()
            _save_session_log_state(run, state)
            run.save(
                update_fields=[
                    "status",
                    "service",
                    "channel_identifier",
                    "sender_identifier",
                    "last_fragment_at",
                    "updated_at",
                ]
            )
            return feedback, single_mode, is_reading

        feedback, auto_submit, is_reading = await sync_to_async(_append_session_log)()
        if auto_submit:
            # Single mode: one reading = one entry, finalize immediately (handles persist too)
            return await finalize_run(user)
        # Level-set feedback is informational; reading feedback is a value echo.
        feedback_kind = "value" if is_reading else "info"
        return DataEntryActionResult(
            handled=True, responses=[feedback], response_kinds=[feedback_kind]
        )

    def _append():
        fragments = list(run.fragments.order_by("-ordinal")[:1])
        ordinal = int(fragments[0].ordinal if fragments else 0) + 1
        fragment = DataEntryFragment.objects.create(
            user=user,
            run=run,
            ordinal=ordinal,
            text=body,
            source_service=str(service or "xmpp"),
            source_message=(
                source_message if isinstance(source_message, Message) else None
            ),
            source_transport_message_id=str(getattr(source_message, "id", "") or ""),
            source_chat_id=str(channel_identifier or ""),
            sender_identifier=str(sender_identifier or ""),
        )
        run.status = DataEntryRun.Status.COLLECTING
        run.service = str(service or run.service or "xmpp")
        run.channel_identifier = str(channel_identifier or run.channel_identifier or "")
        run.sender_identifier = str(sender_identifier or run.sender_identifier or "")
        run.last_fragment_at = timezone.now()
        run.save(
            update_fields=[
                "status",
                "service",
                "channel_identifier",
                "sender_identifier",
                "last_fragment_at",
                "updated_at",
            ]
        )
        return run, fragment, ""

    run, fragment, code = await sync_to_async(_append)()

    opencode_config = run_opencode_config(run)
    if (
        run.definition.entry_type == DataEntryDefinition.EntryType.STRING
        and opencode_config
        and str(opencode_config.get("mode") or "") == ADAPTER_MODE_LIVE
    ):
        try:
            responses = await _submit_run_to_opencode(run, fragments=[body])
        except Exception as exc:
            return DataEntryActionResult(
                handled=True,
                responses=[f"OpenCode live run failed: {exc}"],
                response_kinds=["error"],
            )
        return DataEntryActionResult(
            handled=True,
            responses=responses or ["OpenCode returned no text output."],
            response_kinds=["value"] * max(1, len(responses or [""])),
        )

    if run.definition.entry_type in AUTO_SUBMIT_ENTRY_TYPES:
        return await finalize_run(user)
    return DataEntryActionResult(handled=True, responses=[])


async def undo_last_fragment(user):
    def _undo():
        run = _current_active_run(user)
        if run is None:
            latest_entry = (
                DataEntryEntry.objects.filter(user=user)
                .select_related("definition", "run")
                .order_by("-created_at", "-updated_at")
                .first()
            )
            if latest_entry is None:
                return None, None, None
            definition_name = str(latest_entry.definition.name or "")
            run_id = latest_entry.run_id
            DataEntryRun.objects.filter(user=user, id=run_id).delete()
            return None, latest_entry, definition_name
        fragment = (
            run.fragments.filter(deleted_at__isnull=True)
            .order_by("-ordinal", "-created_at")
            .first()
        )
        if fragment is None:
            return run, None, None
        fragment.deleted_at = timezone.now()
        fragment.deleted_reason = "undo"
        fragment.save(update_fields=["deleted_at", "deleted_reason", "updated_at"])
        return run, fragment, None

    run, fragment_or_entry, deleted_definition_name = await sync_to_async(_undo)()
    if run is None and fragment_or_entry is None:
        return DataEntryActionResult(
            handled=True,
            responses=["Nothing to undo yet."],
        )
    if run is None and fragment_or_entry is not None:
        return DataEntryActionResult(
            handled=True,
            responses=[
                f"Removed the latest saved capture from '{deleted_definition_name}'."
            ],
        )
    if fragment_or_entry is None:
        return DataEntryActionResult(
            handled=True,
            responses=["Nothing to undo in the active gather."],
        )
    return DataEntryActionResult(
        handled=True,
        responses=["Removed the previous fragment from the active gather."],
    )


def _promote_next_scheduled_run_sync(
    user,
    *,
    service: str = "xmpp",
    channel_identifier: str = "",
    sender_identifier: str = "",
):
    if _current_active_run(user) is not None:
        return None
    run = _next_scheduled_run(user)
    if run is None:
        return None
    run.status = DataEntryRun.Status.COLLECTING
    run.service = str(service or run.service or "xmpp")
    run.channel_identifier = str(channel_identifier or run.channel_identifier or "")
    run.sender_identifier = str(sender_identifier or run.sender_identifier or "")
    run.save(
        update_fields=[
            "status",
            "service",
            "channel_identifier",
            "sender_identifier",
            "updated_at",
        ]
    )
    return run


def _start_messages_for_run(
    run: DataEntryRun,
    *,
    verb: str = "Started",
    include_help_line: bool = True,
    help_level: str = "full",
) -> list[str]:
    description = str(getattr(run.definition, "description", "") or "").strip()

    # Elitist mode: _flush_elitist() in builtin.py handles all output.
    if help_level == "elitist":
        return []

    persist_active, _persist_unlimited, _persist_remaining = _persist_state_for_run(run)
    single_mode = _is_session_log_single_mode(run)
    type_label = _format_type_label(run.definition.entry_type)
    if (
        run.definition.entry_type == DataEntryDefinition.EntryType.SESSION_LOG
        and single_mode
    ):
        type_label = f"{type_label} · single"
    lines = [f"{verb} '{run.definition.name}' ({type_label})."]

    if include_help_line and help_level != "minimal":
        if help_level == "compact":
            if persist_active and _run_supports_persistent_done(run):
                lines.append(".save to save and continue, .cancel to quit.")
            elif run.definition.entry_type == DataEntryDefinition.EntryType.SESSION_LOG:
                if single_mode:
                    lines.append(
                        "Send a number — saves immediately. .set <level> to change level. .cancel to exit."
                    )
                else:
                    lines.append(
                        "Send level first, then readings. .save to save, .cancel to exit."
                    )
            elif run.definition.entry_type in AUTO_SUBMIT_ENTRY_TYPES:
                lines.append("Saves on each message. .cancel to stop.")
            else:
                lines.append(".save to finish, .cancel to stop.")
        else:
            # full
            if persist_active and _run_supports_persistent_done(run):
                lines.append(
                    "Use .save to save the current entry and continue the persistent run, "
                    ".cancel to stop without saving, .undo to remove the previous fragment, "
                    "and .help for context-aware help."
                )
            elif run.definition.entry_type == DataEntryDefinition.EntryType.SESSION_LOG:
                if single_mode:
                    lines.append(
                        "Single mode: each number logs and saves immediately. "
                        "Use .set <level> to change the level. "
                        "Use .single off to switch to standard mode. "
                        "Use .cancel to exit without saving."
                    )
                else:
                    lines.append(
                        "Send a number to set the level, then send readings. "
                        "Use .set <value> to change the level. "
                        "Use .save to save, .cancel to exit, and .help for more."
                    )
            elif run.definition.entry_type in AUTO_SUBMIT_ENTRY_TYPES:
                lines.append(
                    "Each message saves immediately. "
                    "Use .cancel to stop, .undo to remove the previous fragment, "
                    "and .help for context-aware help."
                )
            else:
                lines.append(
                    "Use .save to finish, .cancel to stop, .undo to remove the previous fragment, "
                    "and .help for context-aware help."
                )

    lines.append(_last_entry_status_line(run))

    if description:
        lines.append(description)
    persist_line = _persist_status_line(run)
    if persist_line:
        lines.append(persist_line)
    return lines


async def activate_next_scheduled_run(
    user,
    *,
    service: str = "xmpp",
    channel_identifier: str = "",
    sender_identifier: str = "",
):
    run = await sync_to_async(_promote_next_scheduled_run_sync)(
        user,
        service=service,
        channel_identifier=channel_identifier,
        sender_identifier=sender_identifier,
    )
    if run is None:
        return DataEntryActionResult(handled=False, responses=[])
    return DataEntryActionResult(
        handled=True,
        responses=await sync_to_async(_start_messages_for_run)(run),
    )


async def set_session_level(user, level_str: str):
    run = await get_active_run(user)
    if run is None:
        return DataEntryActionResult(
            handled=True,
            responses=[inactive_feedback(attempted_command=True)],
            response_kinds=["error"],
        )
    if run.definition.entry_type != DataEntryDefinition.EntryType.SESSION_LOG:
        return DataEntryActionResult(
            handled=True,
            responses=[".set is only available in a session log gather."],
            response_kinds=["error"],
        )
    text = str(level_str or "").strip()
    try:
        value = float(text)
    except ValueError:
        return DataEntryActionResult(
            handled=True,
            responses=["Expected a numeric value. Usage: .set <value>"],
            response_kinds=["error"],
        )

    def _do_set():
        state = _session_log_state(run)
        state["current_level"] = value
        _save_session_log_state(run, state)

    await sync_to_async(_do_set)()
    return DataEntryActionResult(
        handled=True,
        responses=[f"Level changed to {value:g}. Send numbers to log readings."],
        response_kinds=["value"],
    )


async def set_session_single_mode(user, enabled: bool):
    """Toggle single-entry mode on the active session log run."""
    run = await get_active_run(user)
    if run is None:
        return DataEntryActionResult(
            handled=True,
            responses=[inactive_feedback(attempted_command=True)],
            response_kinds=["error"],
        )
    if run.definition.entry_type != DataEntryDefinition.EntryType.SESSION_LOG:
        return DataEntryActionResult(
            handled=True,
            responses=[".single is only available inside a session log gather."],
            response_kinds=["error"],
        )

    def _toggle():
        s = dict(getattr(run, "settings", {}) or {})
        s[RUN_SESSION_LOG_SINGLE_KEY] = bool(enabled)
        run.settings = s
        run.save(update_fields=["settings", "updated_at"])

    await sync_to_async(_toggle)()
    if enabled:
        return DataEntryActionResult(
            handled=True,
            responses=[
                "Single mode on. Each number logs and saves immediately.",
                "Use .set <level> to change the level (default 0). Use .cancel to exit.",
            ],
            response_kinds=["value", "info"],
        )
    return DataEntryActionResult(
        handled=True,
        responses=[
            "Single mode off. Send a level first, then readings. Use .save to save.",
        ],
        response_kinds=["value"],
    )


async def convert_definition_type(
    user,
    *,
    name: str,
    new_type: str,
    default_level: float = 0.0,
    single_mode: bool = False,
):
    """Convert a gatherer to a different type, migrating existing entries."""
    matches = await sync_to_async(_definitions_any_by_prefix)(user, name)
    if not matches:
        return DataEntryActionResult(
            handled=True,
            responses=[f"Gatherer '{name}' was not found."],
        )
    if len(matches) > 1:
        options = ", ".join(d.name for d in matches)
        return DataEntryActionResult(
            handled=True,
            responses=[f"Ambiguous: {options}. Be more specific."],
        )
    definition = matches[0]

    resolved_type = _resolve_entry_type(new_type)
    if not resolved_type:
        return DataEntryActionResult(
            handled=True,
            responses=[
                f"Unknown type '{new_type}'.",
                "Valid types: text, string, bullet, int, float, boolean, session_log.",
            ],
        )

    old_type = definition.entry_type
    if old_type == resolved_type:
        return DataEntryActionResult(
            handled=True,
            responses=[
                f"'{definition.name}' is already {definition.get_entry_type_display().lower()}."
            ],
        )

    ET = DataEntryDefinition.EntryType

    def _do_convert():
        entries = list(DataEntryEntry.objects.filter(definition=definition))
        migrated = 0
        errors: list[str] = []

        for entry in entries:
            old_payload = dict(entry.structured_payload or {})
            new_payload = None

            # integer/float → session_log
            if old_type in (ET.INTEGER, ET.FLOAT) and resolved_type == ET.SESSION_LOG:
                raw = old_payload.get("value")
                try:
                    fval = float(raw)
                    new_payload = {
                        "groups": [{"level": float(default_level), "readings": [fval]}],
                        "total_readings": 1,
                    }
                except (TypeError, ValueError):
                    errors.append(f"Skipped entry {entry.id}: non-numeric.")
                    continue

            # session_log → integer or float (average of all readings)
            elif old_type == ET.SESSION_LOG and resolved_type in (ET.INTEGER, ET.FLOAT):
                groups = old_payload.get("groups") or []
                readings = [r for g in groups for r in (g.get("readings") or [])]
                if readings:
                    avg = sum(readings) / len(readings)
                    new_payload = {"value": avg}

            # boolean → integer/float/session_log
            elif old_type == ET.BOOLEAN:
                bool_val = old_payload.get("value")
                if bool_val is not None:
                    numeric = 1.0 if bool_val else 0.0
                    if resolved_type == ET.SESSION_LOG:
                        new_payload = {
                            "groups": [
                                {"level": float(default_level), "readings": [numeric]}
                            ],
                            "total_readings": 1,
                        }
                    else:
                        new_payload = {"value": numeric}

            else:
                # Best effort — keep existing payload
                new_payload = old_payload

            if new_payload is not None:
                entry.structured_payload = new_payload
                entry.save(update_fields=["structured_payload", "updated_at"])
                migrated += 1

        def_settings = dict(getattr(definition, "settings", {}) or {})
        if resolved_type == ET.SESSION_LOG:
            if single_mode:
                def_settings[DEFINITION_SESSION_LOG_SINGLE_KEY] = True
            if default_level:
                def_settings[DEFINITION_SESSION_LOG_DEFAULT_LEVEL_KEY] = float(
                    default_level
                )
        elif DEFINITION_SESSION_LOG_SINGLE_KEY in def_settings:
            del def_settings[DEFINITION_SESSION_LOG_SINGLE_KEY]

        definition.entry_type = resolved_type
        definition.settings = def_settings
        definition.save(update_fields=["entry_type", "settings", "updated_at"])
        return migrated, errors, len(entries)

    migrated, errors, total = await sync_to_async(_do_convert)()
    old_label = DataEntryDefinition.EntryType(old_type).label.lower()
    new_label = DataEntryDefinition.EntryType(resolved_type).label.lower()
    responses = [
        f"Converted '{definition.name}' from {old_label} to {new_label}. {migrated}/{total} entries migrated.",
    ]
    if errors:
        responses.extend(errors[:3])
    if single_mode and resolved_type == DataEntryDefinition.EntryType.SESSION_LOG:
        responses.append(
            "Single mode set as default — new runs will start in single mode."
        )
    return DataEntryActionResult(handled=True, responses=responses)


async def cancel_run(user, *, promote_next: bool = True):
    def _cancel():
        run = _current_active_run(user)
        if run is None:
            return None
        run.status = DataEntryRun.Status.CANCELLED
        run.cancelled_at = timezone.now()
        run.completed_at = timezone.now()
        run.save(update_fields=["status", "cancelled_at", "completed_at", "updated_at"])
        return run

    run = await sync_to_async(_cancel)()
    if run is None:
        return DataEntryActionResult(
            handled=True,
            responses=[inactive_feedback(attempted_command=True)],
        )
    responses = [f"Cancelled '{run.definition.name}'."]
    if promote_next:
        next_result = await activate_next_scheduled_run(
            user,
            service="xmpp",
            channel_identifier=xmpp_jid_for_user(user),
            sender_identifier=xmpp_jid_for_user(user),
        )
        responses.extend(next_result.responses)
    return DataEntryActionResult(handled=True, responses=responses)


async def dismiss_scheduled_runs(user, *, definition=None):
    def _dismiss():
        queryset = DataEntryRun.objects.filter(
            user=user,
            status=DataEntryRun.Status.SCHEDULED,
        )
        if definition is not None:
            queryset = queryset.filter(definition=definition)
        rows = list(queryset.values_list("id", flat=True))
        if not rows:
            return 0
        queryset.delete()
        return len(rows)

    removed = await sync_to_async(_dismiss, thread_sensitive=True)()
    target_name = (
        str(getattr(definition, "name", "") or "").strip()
        if definition is not None
        else ""
    )
    if removed <= 0:
        if target_name:
            return DataEntryActionResult(
                handled=True,
                responses=[f"No queued prompts to dismiss for '{target_name}'."],
            )
        return DataEntryActionResult(
            handled=True, responses=["No queued prompts to dismiss."]
        )
    if target_name:
        return DataEntryActionResult(
            handled=True,
            responses=[f"Dismissed {removed} queued prompt(s) for '{target_name}'."],
        )
    return DataEntryActionResult(
        handled=True,
        responses=[f"Dismissed {removed} queued prompt(s)."],
    )


async def stop_all_runs(user, *, name: str = ""):
    run = await get_active_run(user)
    definition = None
    if run is not None:
        definition = run.definition
    if definition is None and str(name or "").strip():
        matches = await sync_to_async(_definitions_by_prefix)(user, name)
        if len(matches) > 1:
            options = ", ".join(d.name for d in matches)
            return DataEntryActionResult(
                handled=True,
                responses=[f"Ambiguous: {options}. Be more specific."],
            )
        definition = matches[0] if matches else None

    responses: list[str] = []
    if run is not None:
        cancel_result = await cancel_run(user, promote_next=False)
        responses.extend(cancel_result.responses)
    else:
        responses.append("No active gather to cancel.")

    dismiss_result = await dismiss_scheduled_runs(user, definition=definition)
    responses.extend(dismiss_result.responses)
    if definition is not None:
        await sync_to_async(
            lambda: DataEntryDefinition.objects.filter(id=definition.id).update(
                active=False,
            ),
            thread_sensitive=True,
        )()
        responses.append(f"Paused '{definition.name}' for future prompts.")
    return DataEntryActionResult(handled=True, responses=responses)


async def delete_definition(user, *, name: str):
    matches = await sync_to_async(_definitions_any_by_prefix)(user, name)
    if not matches:
        return DataEntryActionResult(
            handled=True,
            responses=[f"Gatherer '{name}' was not found."],
        )
    if len(matches) > 1:
        options = ", ".join(d.name for d in matches)
        return DataEntryActionResult(
            handled=True,
            responses=[f"Ambiguous: {options}. Be more specific."],
        )
    definition = matches[0]

    def _delete():
        active_run = _current_active_run(user)
        cancelled_name = ""
        if active_run is not None and active_run.definition_id == definition.id:
            active_run.status = DataEntryRun.Status.CANCELLED
            active_run.cancelled_at = timezone.now()
            active_run.completed_at = timezone.now()
            active_run.save(
                update_fields=["status", "cancelled_at", "completed_at", "updated_at"]
            )
            cancelled_name = str(active_run.definition.name or "")
        queued_count = DataEntryRun.objects.filter(
            user=user,
            definition=definition,
            status=DataEntryRun.Status.SCHEDULED,
        ).count()
        entry_count = definition.entries.count()
        deleted_name = str(definition.name or "")
        definition.delete()
        return (
            deleted_name,
            cancelled_name,
            int(queued_count or 0),
            int(entry_count or 0),
        )

    deleted_name, cancelled_name, queued_count, entry_count = await sync_to_async(
        _delete,
        thread_sensitive=True,
    )()
    responses: list[str] = []
    if cancelled_name:
        responses.append(f"Cancelled '{cancelled_name}'.")
    if queued_count:
        responses.append(
            f"Dismissed {queued_count} queued prompt(s) for '{deleted_name}'."
        )
    entry_label = "entry" if entry_count == 1 else "entries"
    responses.append(
        f"Deleted gatherer '{deleted_name}' and {entry_count} saved {entry_label}."
    )
    return DataEntryActionResult(handled=True, responses=responses)


async def purge_definition_records(user, *, name: str):
    definition = await sync_to_async(_definition_any_by_name)(user, name)
    if definition is None:
        return DataEntryActionResult(
            handled=True,
            responses=[f"Gatherer '{name}' was not found."],
        )

    def _purge():
        purgeable_runs = DataEntryRun.objects.filter(
            user=user,
            definition=definition,
        ).exclude(
            status__in=ACTIVE_RUN_STATUSES | SCHEDULED_RUN_STATUSES,
        )
        run_count = purgeable_runs.count()
        entry_count = DataEntryEntry.objects.filter(
            user=user,
            definition=definition,
            run__in=purgeable_runs,
        ).count()
        if run_count <= 0:
            return str(definition.name or ""), 0, 0, False, False
        purgeable_runs.delete()
        has_active = DataEntryRun.objects.filter(
            user=user,
            definition=definition,
            status__in=ACTIVE_RUN_STATUSES,
        ).exists()
        has_scheduled = DataEntryRun.objects.filter(
            user=user,
            definition=definition,
            status__in=SCHEDULED_RUN_STATUSES,
        ).exists()
        return (
            str(definition.name or ""),
            int(run_count),
            int(entry_count),
            bool(has_active),
            bool(has_scheduled),
        )

    (
        definition_name,
        run_count,
        entry_count,
        has_active,
        has_scheduled,
    ) = await sync_to_async(_purge, thread_sensitive=True)()
    if run_count <= 0:
        return DataEntryActionResult(
            handled=True,
            responses=[f"No saved records to purge for '{definition_name}'."],
        )
    entry_label = "entry" if entry_count == 1 else "entries"
    run_label = "run" if run_count == 1 else "runs"
    responses = [
        f"Purged {entry_count} saved {entry_label} and {run_count} {run_label} from '{definition_name}'."
    ]
    if has_active or has_scheduled:
        responses.append("The gatherer itself is still in place.")
    return DataEntryActionResult(handled=True, responses=responses)


async def _summarise_text_for_user(user, text: str, prompt_text: str = "") -> str:
    ai_row = await _active_ai_for_user(user)
    if ai_row is None:
        return ""
    instructions = (
        str(prompt_text or "").strip()
        or "Summarise the user's draft faithfully and concisely. Do not invent facts."
    )
    prompt = [
        {"role": "system", "content": instructions},
        {"role": "user", "content": str(text or "")},
    ]
    result = await _run_prompt_with_retries(
        prompt,
        ai_row,
        operation="data_entry_summary",
    )
    return str(result or "").strip()


async def _summarise_bullets_for_user(user, text: str, prompt_text: str = "") -> str:
    ai_row = await _active_ai_for_user(user)
    if ai_row is None:
        return ""
    instructions = str(prompt_text or "").strip() or (
        "You will receive bullet points. Summarise each bullet point individually. "
        "Do not change the number of bullet points. Return one line per input line."
    )
    prompt = [
        {"role": "system", "content": instructions},
        {"role": "user", "content": str(text or "")},
    ]
    result = await _run_prompt_with_retries(
        prompt,
        ai_row,
        operation="data_entry_bullets",
    )
    lines = [row.strip() for row in str(result or "").splitlines() if row.strip()]
    original_lines = [
        row.strip() for row in str(text or "").splitlines() if row.strip()
    ]
    if len(lines) != len(original_lines):
        return ""
    return "\n".join(lines)


async def preview_ai(user):
    run = await get_active_run(user)
    if run is None:
        return DataEntryActionResult(
            handled=True,
            responses=[inactive_feedback(attempted_command=True)],
        )
    if not entry_type_supports_ai(run.definition.entry_type):
        return DataEntryActionResult(
            handled=True,
            responses=[
                f"AI preview is not available for {_format_type_label(run.definition.entry_type).lower()} gathers."
            ],
        )
    original_text = await sync_to_async(_render_fragment_text)(run)
    if not original_text:
        return DataEntryActionResult(
            handled=True,
            responses=["Nothing has been entered yet."],
        )
    transformed = ""
    try:
        if run.definition.entry_type in {
            DataEntryDefinition.EntryType.BULLET_POINTS,
            DataEntryDefinition.EntryType.BULLET_POINTS_AI,
        }:
            transformed = await _summarise_bullets_for_user(
                user, original_text, run.prompt_text
            )
        else:
            transformed = await _summarise_text_for_user(
                user, original_text, run.prompt_text
            )
    except Exception as exc:
        return DataEntryActionResult(
            handled=True,
            responses=[f"AI preview failed after retries: {exc}"],
            response_kinds=["error"],
        )
    if not transformed:
        return DataEntryActionResult(
            handled=True,
            responses=["AI preview is unavailable. Configure an AI model first."],
        )

    def _mark_preview():
        run.status = DataEntryRun.Status.AI_PREVIEWED
        run.save(update_fields=["status", "updated_at"])

    await sync_to_async(_mark_preview)()
    return DataEntryActionResult(handled=True, responses=[transformed])


async def set_ai_enabled(user, enabled: bool):
    def _set_flag():
        run = _current_active_run(user)
        if run is None:
            return None
        run.ai_enabled = bool(enabled)
        run.save(update_fields=["ai_enabled", "updated_at"])
        return run

    run = await sync_to_async(_set_flag)()
    if run is None:
        return DataEntryActionResult(
            handled=True,
            responses=[inactive_feedback(attempted_command=True)],
        )
    if not entry_type_supports_ai(run.definition.entry_type):
        return DataEntryActionResult(
            handled=True,
            responses=[
                f"AI is not available for {_format_type_label(run.definition.entry_type).lower()} gathers."
            ],
        )
    return DataEntryActionResult(
        handled=True,
        responses=[
            "AI transformation will be applied on submit."
            if enabled
            else "AI transformation has been disabled for the active gather."
        ],
    )


async def set_prompt_text(user, prompt_text: str):
    def _set_prompt():
        run = _current_active_run(user)
        if run is None:
            return None
        value = str(prompt_text or "").strip()
        run.prompt_text = value
        run.save(update_fields=["prompt_text", "updated_at"])
        definition = run.definition
        definition.default_prompt = value
        definition.save(update_fields=["default_prompt", "updated_at"])
        return run

    run = await sync_to_async(_set_prompt)()
    if run is None:
        return DataEntryActionResult(
            handled=True,
            responses=[inactive_feedback(attempted_command=True)],
        )
    return DataEntryActionResult(
        handled=True,
        responses=["Updated the active prompt and saved it to the gatherer."],
    )


async def improve_prompt_with_ai(user):
    run = await get_active_run(user)
    if run is None:
        return DataEntryActionResult(
            handled=True,
            responses=[inactive_feedback(attempted_command=True)],
        )
    source_prompt = str(run.prompt_text or "").strip()
    if not source_prompt:
        return DataEntryActionResult(
            handled=True,
            responses=["There is no active prompt to improve."],
        )
    try:
        improved = await _summarise_text_for_user(
            user,
            source_prompt,
            "Rewrite this prompt to be clearer and more useful for summarising user-entered data. Return prompt text only.",
        )
    except Exception as exc:
        return DataEntryActionResult(
            handled=True,
            responses=[f"AI prompt improvement failed after retries: {exc}"],
            response_kinds=["error"],
        )
    if not improved:
        return DataEntryActionResult(
            handled=True,
            responses=[
                "AI prompt improvement is unavailable. Configure an AI model first."
            ],
        )
    return await set_prompt_text(user, improved)


async def list_ai_providers(user):
    run = await get_active_run(user)
    rows = await sync_to_async(list)(AI.objects.filter(user=user).order_by("id"))
    if not rows:
        return DataEntryActionResult(
            handled=True,
            responses=["No AI providers are configured for this account."],
            response_kinds=["error"],
        )
    active_ai = await _active_ai_for_user(user, run=run)
    responses = ["AI providers:"]
    for index, row in enumerate(rows, start=1):
        marker = (
            " [current]" if active_ai is not None and row.id == active_ai.id else ""
        )
        base_url = str(row.base_url or "").strip()
        provider_name = _provider_display_name(row)
        model_suffix = f" -> {row.model}" if str(row.model or "").strip() else ""
        base_suffix = f" @ {base_url}" if base_url else ""
        responses.append(
            f"{index}. {provider_name}{model_suffix}{base_suffix}{marker} [#{row.id}]"
        )
    responses.append("Use .providers set <number> to change the default provider.")
    return DataEntryActionResult(handled=True, responses=["\n".join(responses)])


async def set_ai_provider(user, selector: str):
    run = await get_active_run(user)
    token = str(selector or "").strip()
    if not token:
        return await list_ai_providers(user)

    def _match():
        rows = list(AI.objects.filter(user=user).order_by("id"))
        if not rows:
            return None
        lowered = token.lower()
        exact = []
        partial = []
        for index, row in enumerate(rows, start=1):
            labels = [label.lower() for label in _candidate_ai_model_labels(row)]
            labels.extend([str(index), f"#{index}"])
            if lowered in labels:
                exact.append(row)
                continue
            if any(label.startswith(lowered) for label in labels):
                partial.append(row)
        if len(exact) == 1:
            return exact[0]
        if not exact and len(partial) == 1:
            return partial[0]
        return exact or partial

    matched = await sync_to_async(_match)()
    if matched is None:
        return DataEntryActionResult(
            handled=True,
            responses=["No AI providers are configured for this account."],
            response_kinds=["error"],
        )
    if isinstance(matched, list):
        if not matched:
            return DataEntryActionResult(
                handled=True,
                responses=[
                    f"No AI provider matched '{token}'. Use .provider to list providers."
                ],
                response_kinds=["error"],
            )
        return DataEntryActionResult(
            handled=True,
            responses=[
                "Ambiguous AI provider: "
                + ", ".join(
                    f"#{row.id} {_provider_display_name(row)}" for row in matched
                )
            ],
            response_kinds=["error"],
        )

    def _save():
        _save_default_ai_for_user(user, matched)
        if run is not None and entry_type_supports_ai(run.definition.entry_type):
            definition = run.definition
            run_settings = dict(getattr(run, "settings", {}) or {})
            run_settings[RUN_AI_MODEL_ID_KEY] = int(matched.id)
            run.settings = run_settings
            run.save(update_fields=["settings", "updated_at"])
            definition_settings = dict(getattr(definition, "settings", {}) or {})
            definition_settings[DEFINITION_AI_MODEL_ID_KEY] = int(matched.id)
            definition.settings = definition_settings
            definition.save(update_fields=["settings", "updated_at"])

    await sync_to_async(_save)()
    return DataEntryActionResult(
        handled=True,
        responses=[
            f"AI provider set to {_provider_display_name(matched)} [#{matched.id}]."
        ],
        response_kinds=["value"],
    )


def _current_provider_for_user(user, *, run=None) -> AI | None:
    definition = getattr(run, "definition", None)
    row = _resolve_ai_sync(user, run=run, definition=definition)
    if row is not None:
        return row
    return AI.objects.filter(user=user).order_by("id").first()


async def list_provider_models(user):
    run = await get_active_run(user)
    provider = await sync_to_async(_current_provider_for_user)(user, run=run)
    if provider is None:
        return DataEntryActionResult(
            handled=True,
            responses=["No AI providers are configured for this account."],
            response_kinds=["error"],
        )
    rows = await sync_to_async(_saved_provider_models)(provider)
    responses = [f"Models for {_provider_display_name(provider)}:"]
    for index, row in enumerate(rows, start=1):
        name = str(row.get("name") or "").strip() or "(unnamed model)"
        provider_model = str(row.get("provider_model") or "").strip()
        suffix = (
            f" ({provider_model})" if provider_model and provider_model != name else ""
        )
        marker = (
            " [current]"
            if provider_model and provider_model == str(provider.model or "").strip()
            else ""
        )
        responses.append(f"{index}. {name}{suffix}{marker}")
    responses.append("Use .model fetch to refresh models from the provider.")
    responses.append("Use .model set <number> to change the current model.")
    responses.append("Use .model add <name> [provider_model] to save another model.")
    return DataEntryActionResult(handled=True, responses=["\n".join(responses)])


async def manage_provider_model(user, arguments: list[str]):
    args = [
        str(item or "").strip()
        for item in list(arguments or [])
        if str(item or "").strip()
    ]
    if not args or args[0].lower() in {"list", "ls", "l"}:
        return await list_provider_models(user)

    run = await get_active_run(user)
    provider = await sync_to_async(_current_provider_for_user)(user, run=run)
    if provider is None:
        return DataEntryActionResult(
            handled=True,
            responses=["No AI providers are configured for this account."],
            response_kinds=["error"],
        )

    action = args[0].lower()
    rows = await sync_to_async(_saved_provider_models)(provider)

    if action == "fetch":
        base_url = str(getattr(provider, "base_url", "") or "").strip()
        if not base_url:
            return DataEntryActionResult(
                handled=True,
                responses=[
                    f"{_provider_display_name(provider)} does not have a provider URL to fetch models from."
                ],
                response_kinds=["error"],
            )
        try:
            fetched = await ai_runner.fetch_provider_models(
                base_url,
                str(getattr(provider, "api_key", "") or ""),
            )
        except Exception as exc:
            return DataEntryActionResult(
                handled=True,
                responses=[
                    f"Could not fetch models for {_provider_display_name(provider)}: {exc}"
                ],
                response_kinds=["error"],
            )
        updated = _normalize_available_ai_models(
            [{"name": item, "provider_model": item} for item in fetched],
            current_model=str(getattr(provider, "model", "") or "").strip(),
        )

        def _save_fetch():
            provider.available_models = updated
            if not str(provider.model or "").strip() and updated:
                provider.model = str(updated[0].get("provider_model") or "").strip()
                provider.save(update_fields=["available_models", "model"])
            else:
                provider.save(update_fields=["available_models"])

        await sync_to_async(_save_fetch)()
        if not updated:
            return DataEntryActionResult(
                handled=True,
                responses=[
                    f"No models returned for {_provider_display_name(provider)}."
                ],
                response_kinds=["info"],
            )
        lines = [
            f"Fetched {len(updated)} model(s) for {_provider_display_name(provider)}."
        ]
        for index, row in enumerate(updated, start=1):
            name = str(row.get("name") or row.get("provider_model") or "").strip()
            provider_model = str(row.get("provider_model") or "").strip()
            suffix = (
                f" ({provider_model})"
                if provider_model and provider_model != name
                else ""
            )
            marker = (
                " [current]"
                if provider_model
                and provider_model == str(provider.model or "").strip()
                else ""
            )
            lines.append(f"{index}. {name or '(unnamed model)'}{suffix}{marker}")
        return DataEntryActionResult(handled=True, responses=["\n".join(lines)])

    if action == "set":
        token = str(args[1] if len(args) > 1 else "").strip()
        if not token:
            return DataEntryActionResult(
                handled=True,
                responses=["Usage: .model set <number>"],
                response_kinds=["error"],
            )

        lowered = token.lower()
        matches = []
        for index, row in enumerate(rows, start=1):
            labels = [
                label.lower() for label in _provider_model_labels(row, index=index)
            ]
            if lowered in labels or any(label.startswith(lowered) for label in labels):
                matches.append((index, row))
        if not matches:
            return DataEntryActionResult(
                handled=True,
                responses=[
                    f"No saved model matched '{token}'. Use .models to list models."
                ],
                response_kinds=["error"],
            )
        if len(matches) > 1:
            return DataEntryActionResult(
                handled=True,
                responses=[
                    "Ambiguous saved model: "
                    + ", ".join(
                        f"{index}. {row.get('name') or row.get('provider_model') or '(unnamed model)'}"
                        for index, row in matches
                    )
                ],
                response_kinds=["error"],
            )
        index, matched = matches[0]

        def _save_set():
            provider.model = str(matched.get("provider_model") or "").strip()
            provider.available_models = rows
            provider.save(update_fields=["model", "available_models"])

        await sync_to_async(_save_set)()
        display_name = str(
            matched.get("name") or matched.get("provider_model") or ""
        ).strip()
        return DataEntryActionResult(
            handled=True,
            responses=[
                f"Provider model set to {index}. {display_name or '(unnamed model)'} for {_provider_display_name(provider)}."
            ],
            response_kinds=["value"],
        )

    if action == "add":
        payload = args[1:]
        if not payload:
            return DataEntryActionResult(
                handled=True,
                responses=["Usage: .model add <name> [provider_model]"],
                response_kinds=["error"],
            )
        if len(payload) == 1:
            name = payload[0]
            provider_model = payload[0]
        else:
            name = " ".join(payload[:-1]).strip()
            provider_model = payload[-1]
        if not name or not provider_model:
            return DataEntryActionResult(
                handled=True,
                responses=["Usage: .model add <name> [provider_model]"],
                response_kinds=["error"],
            )
        updated = [
            row
            for row in rows
            if str(row.get("name") or "").strip().lower() != name.lower()
            and str(row.get("provider_model") or "").strip().lower()
            != provider_model.lower()
        ]
        updated.append({"name": name, "provider_model": provider_model})

        def _save_add():
            provider.available_models = updated
            if not str(provider.model or "").strip():
                provider.model = provider_model
                provider.save(update_fields=["available_models", "model"])
            else:
                provider.save(update_fields=["available_models"])

        await sync_to_async(_save_add)()
        return DataEntryActionResult(
            handled=True,
            responses=[
                f"Saved model {name} ({provider_model}) for {_provider_display_name(provider)}."
            ],
            response_kinds=["value"],
        )

    if action in {"del", "delete", "rm"}:
        token = str(args[1] if len(args) > 1 else "").strip()
        if not token:
            return DataEntryActionResult(
                handled=True,
                responses=["Usage: .model del <number>"],
                response_kinds=["error"],
            )
        try:
            index = int(token)
        except (TypeError, ValueError):
            index = 0
        if index < 1 or index > len(rows):
            return DataEntryActionResult(
                handled=True,
                responses=[f"No saved model #{token}. Use .models to list models."],
                response_kinds=["error"],
            )
        removed = rows[index - 1]
        updated = [row for idx, row in enumerate(rows, start=1) if idx != index]

        def _save_delete():
            removed_provider_model = str(removed.get("provider_model") or "").strip()
            provider.available_models = updated
            if (
                removed_provider_model
                and removed_provider_model == str(provider.model or "").strip()
            ):
                provider.model = (
                    str(updated[0].get("provider_model") or "").strip()
                    if updated
                    else ""
                )
                provider.save(update_fields=["available_models", "model"])
            else:
                provider.save(update_fields=["available_models"])

        await sync_to_async(_save_delete)()
        removed_name = str(
            removed.get("name") or removed.get("provider_model") or ""
        ).strip()
        return DataEntryActionResult(
            handled=True,
            responses=[
                f"Deleted saved model {index}. {removed_name or '(unnamed model)'} from {_provider_display_name(provider)}."
            ],
            response_kinds=["value"],
        )

    return DataEntryActionResult(
        handled=True,
        responses=[
            "Usage: .model [list|ls|l|fetch|set <number>|add <name> [provider_model]|del <number>]"
        ],
        response_kinds=["error"],
    )


async def list_ai_models(user):
    return await list_ai_providers(user)


async def set_ai_model(user, selector: str):
    return await set_ai_provider(user, selector)


async def list_active_objects(user):
    run = await get_active_run(user)
    if run is None:
        return await list_definitions(user)
    fragments = await sync_to_async(list)(
        run.fragments.filter(deleted_at__isnull=True)
        .order_by("ordinal", "created_at")
        .values_list("text", flat=True)
    )
    if not fragments:
        return DataEntryActionResult(
            handled=True,
            responses=[f"No objects captured yet for '{run.definition.name}'."],
            response_kinds=["info"],
        )
    lines = [f"Objects in '{run.definition.name}':"]
    for index, row in enumerate(fragments, start=1):
        lines.append(f"{index}. {str(row or '').strip()}")
    return DataEntryActionResult(handled=True, responses=["\n".join(lines)])


async def show_composed_so_far(user):
    run = await get_active_run(user)
    if run is None:
        return DataEntryActionResult(
            handled=True,
            responses=[inactive_feedback(attempted_command=True)],
            response_kinds=["error"],
        )
    rendered = await sync_to_async(_render_fragment_text)(run)
    if not str(rendered or "").strip():
        return DataEntryActionResult(
            handled=True,
            responses=[f"Nothing captured yet for '{run.definition.name}'."],
            response_kinds=["info"],
        )
    return DataEntryActionResult(
        handled=True,
        responses=[f"So far for '{run.definition.name}':\n{str(rendered).strip()}"],
        response_kinds=["value"],
    )


async def submit_tagged_entry(user, tag_name: str):
    run = await get_active_run(user)
    if run is None:
        return DataEntryActionResult(
            handled=True,
            responses=[inactive_feedback(attempted_command=True)],
            response_kinds=["error"],
        )
    config = run_opencode_config(run)
    if not config or str(config.get("mode") or "") != ADAPTER_MODE_LIVE:
        return DataEntryActionResult(
            handled=True,
            responses=[".tag is only available for OpenCode live gathers."],
            response_kinds=["error"],
        )
    if run.definition.entry_type != DataEntryDefinition.EntryType.STRING:
        return DataEntryActionResult(
            handled=True,
            responses=[".tag is only available for string gathers in live mode."],
            response_kinds=["error"],
        )
    normalized = _normalize_data_tag_name(tag_name)
    if not normalized:
        return DataEntryActionResult(
            handled=True,
            responses=["Usage: .tag <name>"],
            response_kinds=["error"],
        )
    tag = await sync_to_async(
        lambda: (
            DataEntryEntryTag.objects.select_related("entry", "entry__definition")
            .filter(user=user, normalized_name=normalized)
            .order_by("-updated_at")
            .first()
        )
    )()
    if tag is None:
        return DataEntryActionResult(
            handled=True,
            responses=[f"No tagged data named '{tag_name}'."],
            response_kinds=["error"],
        )
    content = await sync_to_async(_tag_content_sync)(tag)
    if not content:
        return DataEntryActionResult(
            handled=True,
            responses=[f"Tagged data '{tag.name}' is empty."],
            response_kinds=["error"],
        )
    try:
        responses = await _submit_run_to_opencode(run, fragments=[content])
    except Exception as exc:
        return DataEntryActionResult(
            handled=True,
            responses=[f"OpenCode live run failed: {exc}"],
            response_kinds=["error"],
        )

    def _save_tag_state():
        settings_payload = dict(getattr(run, "settings", {}) or {})
        settings_payload[RUN_LAST_TAG_NAME_KEY] = str(tag.name or "").strip()
        run.settings = settings_payload
        run.save(update_fields=["settings", "updated_at"])

    await sync_to_async(_save_tag_state)()
    lines = [f"Loaded tag '{tag.name}'."]
    lines.extend(responses or ["OpenCode returned no text output."])
    return DataEntryActionResult(handled=True, responses=lines)


async def list_tags(user):
    tags = await sync_to_async(list)(
        DataEntryEntryTag.objects.select_related("entry", "entry__definition")
        .filter(user=user)
        .order_by("normalized_name", "name")
    )
    if not tags:
        return DataEntryActionResult(
            handled=True,
            responses=["No saved tags yet."],
            response_kinds=["info"],
        )
    lines = ["Tags:"]
    for tag in tags:
        definition_name = str(getattr(tag.entry.definition, "name", "") or "").strip()
        variant = str(tag.get_content_variant_display() or "").strip()
        lines.append(f"  {tag.name} ({variant}) · {definition_name}")
    return DataEntryActionResult(handled=True, responses=["\n".join(lines)])


async def list_definitions(user):
    run = await get_active_run(user)
    definitions = await sync_to_async(list)(
        DataEntryDefinition.objects.filter(user=user).order_by("name")
    )
    if not definitions:
        return DataEntryActionResult(
            handled=True,
            responses=["No gatherers yet. Use .create <name> <type> to add one."],
        )
    lines = []
    for defn in definitions:
        type_label = _format_type_label(defn.entry_type)
        status = ""
        if run is not None and run.definition_id == defn.id:
            status = " [active]"
        elif not defn.active:
            status = " [paused]"
        schedule = str(defn.schedule_expression or "").strip()
        schedule_part = f" · {schedule}" if schedule else ""
        lines.append(f"  {defn.name} ({type_label}){schedule_part}{status}")
    return DataEntryActionResult(
        handled=True,
        responses=["\n".join(["Gatherers:", *lines])],
    )


async def show_help(user):
    run = await get_active_run(user)
    if run is None:
        return DataEntryActionResult(
            handled=True,
            responses=[
                "\n".join(
                    [
                        "You can use commands in XMPP.",
                        "Use .help at any time to see what is available right now.",
                        "",
                        "When no gather is active:",
                        ".list / .lg",
                        ".lt",
                        ".gather",
                        ".create <name> <type> [schedule]",
                        ".start <name>",
                        ".undo",
                        ".delete <name>",
                        ".stopall <name>",
                        "",
                        ".undo removes the latest saved capture.",
                        "",
                        "Commands can be shortened when unambiguous.",
                    ]
                ),
            ],
        )
    type_label = _format_type_label(run.definition.entry_type)
    persist_active, _persist_unlimited, _persist_remaining = _persist_state_for_run(run)
    can_persist_done = persist_active and _run_supports_persistent_done(run)
    opencode_config = run_opencode_config(run)
    has_opencode = bool(opencode_config)
    lines = [f"Active gather: {run.definition.name} ({type_label})."]
    description = str(getattr(run.definition, "description", "") or "").strip()
    if description:
        lines.append(description)
    persist_line = _persist_status_line(run)
    if persist_line:
        lines.extend(["", persist_line])
    lines.extend(
        [
            "",
            "To leave this capture now, use .cancel.",
            "To leave this capture, clear queued future prompts, and pause this gatherer, use .stopall.",
            "",
            "Primary commands:",
            ".save",
        ]
    )
    if run.definition.entry_type == DataEntryDefinition.EntryType.SESSION_LOG:
        lines.append(".set <value>")
    lines.extend(
        [
            ".cancel",
            ".stopall",
            ".delete <name>",
            ".undo",
            ".l",
            ".lg",
            ".lt",
            ".show",
            ".ai",
            ".prompt",
            ".providers",
            ".models",
            "",
            ".undo removes the previous fragment while you are capturing.",
        ]
    )
    if has_opencode:
        lines.insert(-2, ".output [short|xshort|normal|all]")
        lines.insert(-2, ".tag <name>")
    lines.extend(
        [
            "",
            PROMPT_HELP_TEXT,
            "Use .l to list captured objects, .lg to list gathers, and .lt to list tasks.",
            "Use .show to see the full captured text so far when your input may contain commands.",
            "Use .providers to list providers, .models to list saved models, and .model fetch to refresh them.",
            "Use .output to control XMPP OpenCode verbosity for this gather.",
            "",
            "Commands can be shortened when unambiguous.",
            "If you make a mistake, use .undo to remove the previous fragment.",
        ]
    )
    if has_opencode:
        lines.insert(
            -3,
            "Use .tag <name> in OpenCode live gathers to submit a previously tagged data record.",
        )
    if run.definition.entry_type in {
        DataEntryDefinition.EntryType.STRING,
    }:
        lines.extend(
            ["", "Enter one text message. Each message is submitted immediately."]
        )
    elif run.definition.entry_type in {
        DataEntryDefinition.EntryType.INTEGER,
        DataEntryDefinition.EntryType.FLOAT,
    }:
        lines.extend(
            ["", "Enter one numeric value. A valid value is submitted immediately."]
        )
    elif run.definition.entry_type in {
        DataEntryDefinition.EntryType.BULLET_POINTS,
        DataEntryDefinition.EntryType.BULLET_POINTS_AI,
    }:
        lines.extend(
            ["", "Enter one bullet point per message, then use .save when finished."]
        )
    elif run.definition.entry_type == DataEntryDefinition.EntryType.SESSION_LOG:
        lines.extend(
            [
                "",
                "Session log — records readings against an adjustable level.",
                "Send a number to set the initial level.",
                "Each number after that is a reading at the current level.",
                "Use .set <value> to change the level.",
                "Use .save to save the session.",
            ]
        )
    else:
        lines.extend(
            ["", "Enter one or more text lines, then use .save when finished."]
        )
    return DataEntryActionResult(handled=True, responses=["\n".join(lines)])


async def finalize_run(user, *, stop_persist: bool = False):
    run = await get_active_run(user)
    if run is None:
        return DataEntryActionResult(
            handled=True,
            responses=[inactive_feedback(attempted_command=True)],
            response_kinds=["error"],
        )
    original_text = await sync_to_async(_render_fragment_text)(run)
    if not original_text:
        return DataEntryActionResult(
            handled=True,
            responses=["Nothing has been entered yet."],
            response_kinds=["error"],
        )

    if run.definition.entry_type == DataEntryDefinition.EntryType.SESSION_LOG:
        state = await sync_to_async(_session_log_state)(run)
        if not _session_log_total_readings(state):
            return DataEntryActionResult(
                handled=True,
                responses=[
                    "No readings recorded yet. Send a number after setting a level, or use .cancel to exit."
                ],
                response_kinds=["error"],
            )

    transformed_text = original_text
    opencode_config = run_opencode_config(run)
    if run.ai_enabled:
        if run.definition.entry_type in {
            DataEntryDefinition.EntryType.BULLET_POINTS,
            DataEntryDefinition.EntryType.BULLET_POINTS_AI,
        }:
            candidate = await _summarise_bullets_for_user(
                user, original_text, run.prompt_text
            )
        else:
            candidate = await _summarise_text_for_user(
                user, original_text, run.prompt_text
            )
        if candidate:
            transformed_text = candidate

    structured_payload = _build_structured_payload(run, original_text, transformed_text)

    def _finalize():
        completed_at = timezone.now()
        stats = {"fragment_count": len(_fragments_for_run(run))}
        if run.scheduled_for is not None:
            stats["adherence_seconds"] = round(
                (completed_at - run.scheduled_for).total_seconds()
            )
        DataEntryEntry.objects.update_or_create(
            run=run,
            defaults={
                "user": user,
                "definition": run.definition,
                "original_text": original_text,
                "transformed_text": transformed_text,
                "structured_payload": structured_payload,
                "stats": stats,
            },
        )
        run.ai_enabled = bool(
            run.ai_enabled and entry_type_supports_ai(run.definition.entry_type)
        )
        run.status = DataEntryRun.Status.SUBMITTED
        run.completed_at = completed_at
        run.save(update_fields=["ai_enabled", "status", "completed_at", "updated_at"])
        next_run = None
        if not stop_persist:
            next_settings = _next_persist_run_settings(run)
            if next_settings is not None:
                next_run = DataEntryRun.objects.create(
                    user=user,
                    definition=run.definition,
                    status=DataEntryRun.Status.COLLECTING,
                    ai_enabled=bool(
                        run.ai_enabled
                        and entry_type_supports_ai(run.definition.entry_type)
                    ),
                    prompt_text=str(run.prompt_text or ""),
                    service=str(run.service or "xmpp"),
                    channel_identifier=str(run.channel_identifier or ""),
                    sender_identifier=str(run.sender_identifier or ""),
                    settings=next_settings,
                )
        return run, next_run

    _saved_run, next_persist_run = await sync_to_async(_finalize)()
    await sync_to_async(hub_billing.record_usage_for_user)(
        user,
        meter_code="gather_entries",
        quantity=1,
        properties={
            "source": "gia",
            "definition_id": run.definition_id,
            "definition_name": str(run.definition.name or "").strip(),
            "run_id": run.id,
            "entry_type": str(run.definition.entry_type or "").strip(),
        },
    )
    if opencode_config and _run_supports_opencode_attachment_ingest(run):
        mode = str(opencode_config.get("mode") or ADAPTER_MODE_LIVE)
        if mode == ADAPTER_MODE_QUEUE:
            try:
                adapter_lines = await _submit_run_to_opencode(run)
            except Exception as exc:
                adapter_lines = [f"OpenCode queue run failed: {exc}"]
            try:
                await _notify_run_xmpp(run, adapter_lines)
            except Exception:
                logger.exception(
                    "queue opencode notify failed run=%s",
                    getattr(run, "id", None),
                )
        elif mode == ADAPTER_MODE_APPROVAL:
            approval_fragments = await sync_to_async(
                lambda: [row.text for row in _fragments_for_run(run)]
            )()
            approval_message_id = await _send_approval_message(run, approval_fragments)
            if approval_message_id:
                settings_payload = dict(getattr(run, "settings", {}) or {})
                settings_payload[RUN_APPROVAL_MESSAGE_ID_KEY] = str(approval_message_id)
                settings_payload.pop(RUN_APPROVAL_APPROVED_AT_KEY, None)
                run.settings = settings_payload
                await sync_to_async(run.save)(update_fields=["settings", "updated_at"])
    if next_persist_run is not None:
        responses = [_continuation_response_line(run, next_persist_run)]
        response_kinds = ["persist"]
    else:
        responses = [f"Saved '{run.definition.name}'."]
        response_kinds = ["value"]
        next_result = await activate_next_scheduled_run(
            user,
            service="xmpp",
            channel_identifier=xmpp_jid_for_user(user),
            sender_identifier=xmpp_jid_for_user(user),
        )
        responses.extend(next_result.responses)
        response_kinds.extend(["info"] * len(next_result.responses))
    return DataEntryActionResult(
        handled=True,
        responses=responses,
        response_kinds=response_kinds,
    )


async def persistent_done(user):
    run = await get_active_run(user)
    if run is None:
        return DataEntryActionResult(
            handled=True,
            responses=[inactive_feedback(attempted_command=True)],
        )
    if not _run_supports_persistent_done(run):
        return DataEntryActionResult(
            handled=True,
            responses=[
                "Persistent done is only available for text gathers that you finish manually."
            ],
        )
    return await finalize_run(user, stop_persist=True)


def enqueue_due_runs(*, now=None, service: str = "xmpp") -> dict:
    current_time = now or timezone.now()
    created_runs = []
    checked = 0
    definitions = (
        DataEntryDefinition.objects.filter(active=True)
        .exclude(schedule_expression="")
        .select_related("user")
        .order_by("user_id", "sort_order", "name")
    )
    for definition in definitions:
        checked += 1
        next_due_at = next_due_at_for_definition(definition)
        if next_due_at is None or next_due_at > current_time:
            continue
        window_start = definition.schedule_window_start
        window_end = definition.schedule_window_end
        if window_start is not None and window_end is not None:
            local_hour = current_time.astimezone(
                _timezone_for_user(definition.user)
            ).hour
            if window_start <= window_end:
                in_window = window_start <= local_hour < window_end
            else:
                in_window = local_hour >= window_start or local_hour < window_end
            if not in_window:
                continue
        existing_due = (
            DataEntryRun.objects.filter(
                user=definition.user,
                definition=definition,
                status=DataEntryRun.Status.SCHEDULED,
                scheduled_for=next_due_at,
            )
            .order_by("created_at")
            .first()
        )
        if existing_due is not None:
            continue
        run = DataEntryRun.objects.create(
            user=definition.user,
            definition=definition,
            status=DataEntryRun.Status.SCHEDULED,
            ai_enabled=bool(
                definition.default_ai_enabled
                and entry_type_supports_ai(definition.entry_type)
            ),
            prompt_text=str(definition.default_prompt or ""),
            service=str(service or "xmpp"),
            scheduled_for=next_due_at,
            settings=_initial_run_settings_for_definition(definition),
        )
        created_runs.append(run)
    return {"checked": checked, "created": len(created_runs), "runs": created_runs}


def timeout_stale_runs(*, now=None, stale_after: timedelta = RUN_TIMEOUT) -> dict:
    current_time = now or timezone.now()
    cutoff = current_time - stale_after
    timed_out = 0
    runs = list(
        DataEntryRun.objects.filter(
            status__in=INTERACTIVE_RUN_STATUSES,
            updated_at__lt=cutoff,
        )
    )
    for run in runs:
        run.status = DataEntryRun.Status.TIMED_OUT
        run.timed_out_at = current_time
        run.completed_at = current_time
        run.save(
            update_fields=[
                "status",
                "timed_out_at",
                "completed_at",
                "updated_at",
            ]
        )
        timed_out += 1
    return {"timed_out": timed_out, "runs": runs}


def _supersede_unanswered_scheduled_run_sync(user, *, now=None):
    current_time = now or timezone.now()
    run = _current_active_run(user)
    if run is None:
        return None
    if str(getattr(run, "status", "") or "") not in INTERACTIVE_RUN_STATUSES:
        return None
    if getattr(run, "scheduled_for", None) is None:
        return None
    if getattr(run, "last_fragment_at", None) is not None:
        return None
    has_due_backlog = DataEntryRun.objects.filter(
        user=user,
        status=DataEntryRun.Status.SCHEDULED,
        scheduled_for__lte=current_time,
    ).exists()
    if not has_due_backlog:
        return None
    run.status = DataEntryRun.Status.TIMED_OUT
    run.timed_out_at = current_time
    run.completed_at = current_time
    run.save(
        update_fields=[
            "status",
            "timed_out_at",
            "completed_at",
            "updated_at",
        ]
    )
    return run


async def process_scheduler_tick(*, now=None, service: str = "xmpp") -> dict:
    due_summary = await sync_to_async(enqueue_due_runs, thread_sensitive=True)(
        now=now,
        service=service,
    )
    timeout_summary = await sync_to_async(timeout_stale_runs, thread_sensitive=True)(
        now=now,
    )
    promoted_runs: list[DataEntryRun] = []
    superseded_runs: list[DataEntryRun] = []
    current_time = now or timezone.now()

    due_runs = list(due_summary.get("runs") or [])
    timed_out_runs = list(timeout_summary.get("runs") or [])
    scheduled_user_ids = await sync_to_async(
        lambda: list(
            DataEntryRun.objects.filter(
                status=DataEntryRun.Status.SCHEDULED,
                scheduled_for__lte=current_time,
            )
            .values_list("user_id", flat=True)
            .distinct()
        ),
        thread_sensitive=True,
    )()

    candidate_user_ids = {
        int(run.user_id)
        for run in due_runs + timed_out_runs
        if getattr(run, "user_id", None)
    }
    candidate_user_ids.update(int(user_id) for user_id in scheduled_user_ids if user_id)
    for user_id in sorted(candidate_user_ids):
        user = await sync_to_async(
            lambda: User.objects.filter(id=user_id).first(),
            thread_sensitive=True,
        )()
        if user is None:
            continue
        jid = xmpp_jid_for_user(user)
        for timed_out_run in [row for row in timed_out_runs if row.user_id == user_id]:
            await notify_xmpp_user(
                user,
                [f"Timed out '{timed_out_run.definition.name}'."],
            )
        superseded = await sync_to_async(
            _supersede_unanswered_scheduled_run_sync,
            thread_sensitive=True,
        )(
            user,
            now=current_time,
        )
        if superseded is not None:
            superseded_runs.append(superseded)
            await notify_xmpp_user(
                user,
                [f"Timed out '{superseded.definition.name}'."],
            )
        promoted = await sync_to_async(
            _promote_next_scheduled_run_sync,
            thread_sensitive=True,
        )(
            user,
            service=service,
            channel_identifier=jid,
            sender_identifier=jid,
        )
        if promoted is not None:
            promoted_runs.append(promoted)
            await notify_xmpp_user(
                user,
                await sync_to_async(_start_messages_for_run)(promoted),
            )

    return {
        "checked": int(due_summary.get("checked") or 0),
        "created": int(due_summary.get("created") or 0),
        "timed_out": int(timeout_summary.get("timed_out") or 0) + len(superseded_runs),
        "promoted": len(promoted_runs),
        "runs": promoted_runs,
    }


# ── Stats queries ─────────────────────────────────────────────────────────────

_STAT_ENTRY_TYPES = {
    DataEntryDefinition.EntryType.INTEGER,
    DataEntryDefinition.EntryType.FLOAT,
    DataEntryDefinition.EntryType.SESSION_LOG,
}

_STAT_PERIODS = {"hour", "day", "week"}


def _stat_values_from_entries(entry_type: str, entries) -> list[float]:
    """Extract individual numeric readings from a list of DataEntryEntry objects."""
    values: list[float] = []
    if entry_type in {
        DataEntryDefinition.EntryType.INTEGER,
        DataEntryDefinition.EntryType.FLOAT,
    }:
        for e in entries:
            v = (e.structured_payload or {}).get("value")
            if v is not None:
                try:
                    values.append(float(v))
                except (TypeError, ValueError):
                    pass
    elif entry_type == DataEntryDefinition.EntryType.SESSION_LOG:
        for e in entries:
            groups = (e.structured_payload or {}).get("groups") or []
            for g in groups:
                for r in g.get("readings") or []:
                    try:
                        values.append(float(r))
                    except (TypeError, ValueError):
                        pass
    return values


async def query_stats(
    user,
    name: str,
    stat: str,
    period: str = "",
) -> DataEntryActionResult:
    """Compute sum/min/max/avg over saved entries for a gatherer.

    ``stat`` must be one of: sum, min, max, avg.
    ``period`` optionally restricts to the last hour/day/week.
    ``name`` supports prefix matching with disambiguation.
    """
    matches = await sync_to_async(_definitions_any_by_prefix)(user, name)
    if not matches:
        return DataEntryActionResult(
            handled=True,
            responses=[f"Gatherer '{name}' not found."],
            response_kinds=["error"],
        )
    if len(matches) > 1:
        options = ", ".join(d.name for d in matches)
        return DataEntryActionResult(
            handled=True,
            responses=[f"Ambiguous: {options}. Be more specific."],
            response_kinds=["error"],
        )
    definition = matches[0]

    if definition.entry_type not in _STAT_ENTRY_TYPES:
        type_label = _format_type_label(definition.entry_type)
        return DataEntryActionResult(
            handled=True,
            responses=[
                f"Stats not available for {type_label} gatherers. Use int, float, or session log."
            ],
            response_kinds=["error"],
        )

    period_norm = str(period or "").strip().lower()

    def _period_start(period_key: str):
        """Return the start of the current calendar hour/day/week in local time."""
        now_local = timezone.now().astimezone(timezone.get_current_timezone())
        if period_key == "hour":
            return now_local.replace(minute=0, second=0, microsecond=0)
        if period_key == "day":
            return now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        if period_key == "week":
            # ISO week: Monday = 0
            return (now_local - timedelta(days=now_local.weekday())).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
        return None

    # Compute since once — used for both filtering and display.
    since = _period_start(period_norm) if period_norm in _STAT_PERIODS else None

    def _fetch_entries():
        qs = DataEntryEntry.objects.filter(definition=definition)
        if since is not None:
            qs = qs.filter(created_at__gte=since)
        return list(qs.order_by("created_at"))

    entries = await sync_to_async(_fetch_entries)()
    values = _stat_values_from_entries(definition.entry_type, entries)

    if not values:
        period_note = f" this {period_norm}" if period_norm else ""
        return DataEntryActionResult(
            handled=True,
            responses=[f"No data{period_note} for '{definition.name}'."],
            response_kinds=["info"],
        )

    if stat == "sum":
        result_val = sum(values)
    elif stat == "min":
        result_val = min(values)
    elif stat == "max":
        result_val = max(values)
    elif stat == "avg":
        result_val = sum(values) / len(values)
    else:
        return DataEntryActionResult(
            handled=True,
            responses=[f"Unknown stat: {stat}."],
            response_kinds=["error"],
        )

    # Format: integer if the result is whole, otherwise up to 6 significant figures.
    if result_val == int(result_val) and abs(result_val) < 1e15:
        formatted = str(int(result_val))
    else:
        formatted = f"{result_val:.6g}"

    n = len(values)
    is_session = definition.entry_type == DataEntryDefinition.EntryType.SESSION_LOG
    unit = "reading" if is_session else "value"
    units = f"{n} {unit}{'s' if n != 1 else ''}"
    stat_label = {
        "sum": "total of",
        "avg": "mean of",
        "min": "lowest of",
        "max": "highest of",
    }[stat]

    if since is not None:
        since_fmt = since.strftime(f"%a %-d %b %H:%M {since.strftime('%Z')}")
        period_note = f", this {period_norm} · since {since_fmt}"
    else:
        period_note = ""

    return DataEntryActionResult(
        handled=True,
        responses=[
            f"{definition.name} {stat}: {formatted}  ({stat_label} {units}{period_note})"
        ],
        response_kinds=["value"],
    )
