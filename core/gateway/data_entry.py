from __future__ import annotations

import difflib
import calendar
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_FLOOR

from asgiref.sync import sync_to_async
from django.conf import settings
from django.utils import timezone

from core.clients import transport
from core.messaging import ai as ai_runner
from core.models import AI, DataEntryDefinition, DataEntryEntry, DataEntryFragment, DataEntryRun, User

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
}


NON_AI_ENTRY_TYPES = {
    DataEntryDefinition.EntryType.STRING,
    DataEntryDefinition.EntryType.INTEGER,
    DataEntryDefinition.EntryType.FLOAT,
    DataEntryDefinition.EntryType.BOOLEAN,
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
NO_EFFECT_COMMAND_FEEDBACK = (
    "Nothing changed. Use .help to see what you can do here."
)

DEFINITION_PERSIST_ENABLED_KEY = "persist_enabled"
DEFINITION_PERSIST_AMOUNT_KEY = "persist_amount"
RUN_PERSIST_ENABLED_KEY = "persist_enabled"
RUN_PERSIST_REMAINING_KEY = "persist_remaining"
RUN_PERSIST_UNLIMITED_KEY = "persist_unlimited"


@dataclass(slots=True)
class DataEntryActionResult:
    handled: bool
    responses: list[str]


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
    amount = normalize_persist_amount(settings.get(DEFINITION_PERSIST_AMOUNT_KEY), default=1)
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


def _initial_run_settings_for_definition(definition: DataEntryDefinition):
    if not definition_persist_enabled(definition):
        return {}
    persist_amount = definition_persist_amount(definition)
    settings = {
        RUN_PERSIST_ENABLED_KEY: True,
        RUN_PERSIST_UNLIMITED_KEY: persist_amount == 0,
    }
    if persist_amount > 0:
        settings[RUN_PERSIST_REMAINING_KEY] = persist_amount
    return settings


def _persist_state_for_run(run: DataEntryRun) -> tuple[bool, bool, int]:
    settings = dict(getattr(run, "settings", {}) or {})
    enabled = bool(settings.get(RUN_PERSIST_ENABLED_KEY))
    unlimited = bool(settings.get(RUN_PERSIST_UNLIMITED_KEY))
    remaining = normalize_persist_amount(settings.get(RUN_PERSIST_REMAINING_KEY), default=0)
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


async def notify_xmpp_user(user, lines: list[str] | tuple[str, ...]):
    recipient = xmpp_jid_for_user(user)
    if not recipient:
        return False
    normalized = [str(row or "").strip() for row in (lines or []) if str(row or "").strip()]
    if not normalized:
        return False
    body = "\n".join(f"[>] {line}" for line in normalized)
    result = await transport.send_message_raw(
        "xmpp",
        recipient,
        body,
    )
    return bool(result)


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
    return DataEntryRun.objects.select_related("definition").filter(
        user=user,
        status__in=ACTIVE_RUN_STATUSES | SCHEDULED_RUN_STATUSES,
    )


def _interactive_run_queryset(user):
    return DataEntryRun.objects.select_related("definition").filter(
        user=user,
        status__in=INTERACTIVE_RUN_STATUSES,
    )


def _scheduled_run_queryset(user):
    return DataEntryRun.objects.select_related("definition").filter(
        user=user,
        status__in=SCHEDULED_RUN_STATUSES,
    )


def _current_active_run(user):
    return _interactive_run_queryset(user).order_by("-updated_at", "-created_at").first()


def _next_scheduled_run(user):
    return _scheduled_run_queryset(user).order_by(
        "scheduled_for",
        "created_at",
        "updated_at",
    ).first()


def _latest_run_for_definition(definition: DataEntryDefinition):
    return definition.runs.order_by("-scheduled_for", "-started_at", "-created_at").first()


def next_due_at_for_definition(definition: DataEntryDefinition):
    latest_run = _latest_run_for_definition(definition)
    anchor = (
        getattr(latest_run, "scheduled_for", None)
        or getattr(latest_run, "started_at", None)
        or getattr(latest_run, "created_at", None)
        or definition.created_at
    )
    daily_time = parse_daily_time_expression(definition.schedule_expression)
    if daily_time is not None:
        candidate = anchor.astimezone(timezone.get_current_timezone()).replace(
            hour=daily_time.hour,
            minute=daily_time.minute,
            second=daily_time.second,
            microsecond=0,
        )
        if candidate <= anchor:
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


def _fragments_for_run(run: DataEntryRun):
    return list(
        run.fragments.filter(deleted_at__isnull=True).order_by("ordinal", "created_at")
    )


def _render_fragment_text(run: DataEntryRun) -> str:
    rows = _fragments_for_run(run)
    return "\n".join(str(row.text or "") for row in rows).strip()


_BOOL_TRUTHY = {"y", "1", "yes", "true", "done", "ya", "ye"}


def _parse_bool(value: str) -> bool:
    return value.strip().lower() in _BOOL_TRUTHY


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


def _build_structured_payload(run: DataEntryRun, original_text: str, transformed_text: str):
    entry_type = str(run.definition.entry_type or "")
    if entry_type == DataEntryDefinition.EntryType.STRING:
        return {"text": original_text, "transformed_text": transformed_text}
    if entry_type == DataEntryDefinition.EntryType.INTEGER:
        return {"value": int(original_text.strip())}
    if entry_type == DataEntryDefinition.EntryType.FLOAT:
        return {"value": float(original_text.strip())}
    if entry_type == DataEntryDefinition.EntryType.BOOLEAN:
        return {"value": _parse_bool(original_text)}
    if entry_type in {
        DataEntryDefinition.EntryType.BULLET_POINTS,
        DataEntryDefinition.EntryType.BULLET_POINTS_AI,
    }:
        original_items = [row.strip() for row in original_text.splitlines() if row.strip()]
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
    return {"text": original_text, "transformed_text": transformed_text}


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
    schedule_expression: str = "",
    description: str = "",
    default_prompt: str = "",
    default_ai_enabled: bool = False,
    persist_enabled: bool = False,
    persist_amount=1,
):
    resolved_type = _resolve_entry_type(entry_type)
    if not resolved_type:
        return DataEntryActionResult(
            handled=True,
            responses=[
                "Unknown type. Try text, text_ai, string, bullets, bullets_ai, int, float, image, video, or audio."
            ],
        )

    normalized_name = _normalize_name(name)
    if not normalized_name:
        return DataEntryActionResult(handled=True, responses=["Name is required."])
    schedule_value = str(schedule_expression or "").strip()
    if schedule_value and parse_schedule_expression(schedule_value) is None:
        return DataEntryActionResult(
            handled=True,
            responses=["Unknown schedule. Try a daily time or a custom interval like every 4 hours."],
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
            name=" ".join(str(name or "").strip().split()),
            normalized_name=normalized_name,
            description=str(description or "").strip(),
            entry_type=resolved_type,
            schedule_expression=schedule_value,
            default_prompt=str(default_prompt or "").strip(),
            default_ai_enabled=(
                resolved_type in {
                    DataEntryDefinition.EntryType.MANUAL_TEXT_AI,
                    DataEntryDefinition.EntryType.BULLET_POINTS_AI,
                }
                or bool(default_ai_enabled and entry_type_supports_ai(resolved_type))
            ),
            settings=definition_settings_with_persist(
                {},
                persist_enabled=bool(persist_enabled),
                persist_amount=int(resolved_persist_amount),
            ),
        )
        return row, True

    definition, created = await sync_to_async(_create)()
    if created:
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
):
    definition = await sync_to_async(_definition_by_name)(user, name)
    if definition is None:
        return DataEntryActionResult(
            handled=True,
            responses=[f"Gatherer '{name}' was not found."],
        )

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
            ai_enabled=bool(definition.default_ai_enabled and entry_type_supports_ai(definition.entry_type)),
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
                f"'{run.definition.name}' is already active. Use .done, .cancel, .help, or keep typing.",
            ],
        )

    verb = "Resumed" if code == "promoted" else "Started"
    return DataEntryActionResult(
        handled=True,
        responses=_start_messages_for_run(run, verb=verb),
    )


async def append_fragment(
    user,
    *,
    text: str,
    service: str,
    channel_identifier: str,
    sender_identifier: str,
    source_message=None,
):
    body = str(text or "")
    if not body.strip():
        return DataEntryActionResult(handled=False, responses=[])

    run = await get_active_run(user)
    if run is None:
        return DataEntryActionResult(
            handled=True,
            responses=[
                "No active gather. Use .create <name> <type> [schedule] or .start <name>.",
            ],
        )

    is_numeric, _value = _validate_numeric(run.definition.entry_type, body)
    if run.definition.entry_type in {
        DataEntryDefinition.EntryType.INTEGER,
        DataEntryDefinition.EntryType.FLOAT,
    } and not is_numeric:
        return DataEntryActionResult(
            handled=True,
            responses=[
                f"Expected a {_format_type_label(run.definition.entry_type).lower()} value. Use .undo to remove the previous fragment if needed.",
            ],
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
            source_message=source_message,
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
            responses=[f"Removed the latest saved capture from '{deleted_definition_name}'."],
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
) -> list[str]:
    persist_active, _persist_unlimited, _persist_remaining = _persist_state_for_run(run)
    lines = [
        f"{verb} '{run.definition.name}' ({_format_type_label(run.definition.entry_type)}).",
    ]
    if include_help_line:
        if persist_active and _run_supports_persistent_done(run):
            lines.append(
                "Use .done to save and continue, .pd to save and stop the persistent run, .cancel to stop without saving, .undo to remove the previous fragment, and .help for context-aware help."
            )
        elif run.definition.entry_type in AUTO_SUBMIT_ENTRY_TYPES:
            lines.append(
                "Each message saves immediately. Use .cancel to stop, .undo to remove the previous fragment, and .help for context-aware help."
            )
        else:
            lines.append(
                "Use .done to finish, .cancel to stop, .undo to remove the previous fragment, and .help for context-aware help."
            )
    description = str(getattr(run.definition, "description", "") or "").strip()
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
        responses=_start_messages_for_run(run),
    )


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
        str(getattr(definition, "name", "") or "").strip() if definition is not None else ""
    )
    if removed <= 0:
        if target_name:
            return DataEntryActionResult(
                handled=True,
                responses=[f"No queued prompts to dismiss for '{target_name}'."],
            )
        return DataEntryActionResult(handled=True, responses=["No queued prompts to dismiss."])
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
        definition = await sync_to_async(_definition_by_name)(user, name)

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
    definition = await sync_to_async(_definition_any_by_name)(user, name)
    if definition is None:
        return DataEntryActionResult(
            handled=True,
            responses=[f"Gatherer '{name}' was not found."],
        )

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
        return deleted_name, cancelled_name, int(queued_count or 0), int(entry_count or 0)

    deleted_name, cancelled_name, queued_count, entry_count = await sync_to_async(
        _delete,
        thread_sensitive=True,
    )()
    responses: list[str] = []
    if cancelled_name:
        responses.append(f"Cancelled '{cancelled_name}'.")
    if queued_count:
        responses.append(f"Dismissed {queued_count} queued prompt(s) for '{deleted_name}'.")
    entry_label = "entry" if entry_count == 1 else "entries"
    responses.append(f"Deleted gatherer '{deleted_name}' and {entry_count} saved {entry_label}.")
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
        return str(definition.name or ""), int(run_count), int(entry_count), bool(has_active), bool(has_scheduled)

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
    ai_row = await sync_to_async(
        lambda: AI.objects.filter(user=user).order_by("id").first()
    )()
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
    result = await ai_runner.run_prompt(prompt, ai_row, operation="data_entry_summary")
    return str(result or "").strip()


async def _summarise_bullets_for_user(user, text: str, prompt_text: str = "") -> str:
    ai_row = await sync_to_async(
        lambda: AI.objects.filter(user=user).order_by("id").first()
    )()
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
    result = await ai_runner.run_prompt(prompt, ai_row, operation="data_entry_bullets")
    lines = [row.strip() for row in str(result or "").splitlines() if row.strip()]
    original_lines = [row.strip() for row in str(text or "").splitlines() if row.strip()]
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
            responses=[f"AI preview is not available for {_format_type_label(run.definition.entry_type).lower()} gathers."],
        )
    original_text = await sync_to_async(_render_fragment_text)(run)
    if not original_text:
        return DataEntryActionResult(
            handled=True,
            responses=["Nothing has been entered yet."],
        )
    transformed = ""
    if run.definition.entry_type in {
        DataEntryDefinition.EntryType.BULLET_POINTS,
        DataEntryDefinition.EntryType.BULLET_POINTS_AI,
    }:
        transformed = await _summarise_bullets_for_user(user, original_text, run.prompt_text)
    else:
        transformed = await _summarise_text_for_user(user, original_text, run.prompt_text)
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
            responses=[f"AI is not available for {_format_type_label(run.definition.entry_type).lower()} gathers."],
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
        run.prompt_text = str(prompt_text or "").strip()
        run.save(update_fields=["prompt_text", "updated_at"])
        return run

    run = await sync_to_async(_set_prompt)()
    if run is None:
        return DataEntryActionResult(
            handled=True,
            responses=[inactive_feedback(attempted_command=True)],
        )
    return DataEntryActionResult(
        handled=True,
        responses=["Updated the active prompt."],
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
    improved = await _summarise_text_for_user(
        user,
        source_prompt,
        "Rewrite this prompt to be clearer and more useful for summarising user-entered data. Return prompt text only.",
    )
    if not improved:
        return DataEntryActionResult(
            handled=True,
            responses=["AI prompt improvement is unavailable. Configure an AI model first."],
        )
    return await set_prompt_text(user, improved)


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
            ".done",
        ]
    )
    if can_persist_done:
        lines.append(".pd")
    lines.extend(
        [
            ".cancel",
            ".stopall",
            ".delete <name>",
            ".undo",
            ".ai",
            ".prompt",
            "",
            ".undo removes the previous fragment while you are capturing.",
        ]
    )
    if can_persist_done:
        lines.append(".pd saves this entry and ends the persistent run after this capture.")
    lines.extend(
        [
            "",
            PROMPT_HELP_TEXT,
            "",
            "Commands can be shortened when unambiguous.",
            "If you make a mistake, use .undo to remove the previous fragment.",
        ]
    )
    if run.definition.entry_type in {
        DataEntryDefinition.EntryType.STRING,
    }:
        lines.extend(["", "Enter one text message. Each message is submitted immediately."])
    elif run.definition.entry_type in {
        DataEntryDefinition.EntryType.INTEGER,
        DataEntryDefinition.EntryType.FLOAT,
    }:
        lines.extend(["", "Enter one numeric value. A valid value is submitted immediately."])
    elif run.definition.entry_type in {
        DataEntryDefinition.EntryType.BULLET_POINTS,
        DataEntryDefinition.EntryType.BULLET_POINTS_AI,
    }:
        lines.extend(["", "Enter one bullet point per message, then use .done when finished."])
    else:
        lines.extend(["", "Enter one or more text lines, then use .done when finished."])
    return DataEntryActionResult(handled=True, responses=["\n".join(lines)])


async def finalize_run(user, *, stop_persist: bool = False):
    run = await get_active_run(user)
    if run is None:
        return DataEntryActionResult(
            handled=True,
            responses=[inactive_feedback(attempted_command=True)],
        )
    original_text = await sync_to_async(_render_fragment_text)(run)
    if not original_text:
        return DataEntryActionResult(
            handled=True,
            responses=["Nothing has been entered yet."],
        )

    transformed_text = original_text
    if run.ai_enabled:
        if run.definition.entry_type in {
            DataEntryDefinition.EntryType.BULLET_POINTS,
            DataEntryDefinition.EntryType.BULLET_POINTS_AI,
        }:
            candidate = await _summarise_bullets_for_user(user, original_text, run.prompt_text)
        else:
            candidate = await _summarise_text_for_user(user, original_text, run.prompt_text)
        if candidate:
            transformed_text = candidate

    structured_payload = _build_structured_payload(run, original_text, transformed_text)

    def _finalize():
        DataEntryEntry.objects.update_or_create(
            run=run,
            defaults={
                "user": user,
                "definition": run.definition,
                "original_text": original_text,
                "transformed_text": transformed_text,
                "structured_payload": structured_payload,
                "stats": {"fragment_count": len(_fragments_for_run(run))},
            },
        )
        run.ai_enabled = bool(run.ai_enabled and entry_type_supports_ai(run.definition.entry_type))
        run.status = DataEntryRun.Status.SUBMITTED
        run.completed_at = timezone.now()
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
                        run.ai_enabled and entry_type_supports_ai(run.definition.entry_type)
                    ),
                    prompt_text=str(run.prompt_text or ""),
                    service=str(run.service or "xmpp"),
                    channel_identifier=str(run.channel_identifier or ""),
                    sender_identifier=str(run.sender_identifier or ""),
                    settings=next_settings,
                )
        return run, next_run

    _saved_run, next_persist_run = await sync_to_async(_finalize)()
    if next_persist_run is not None:
        responses = [_continuation_response_line(run, next_persist_run)]
    else:
        responses = [f"Saved '{run.definition.name}'."]
        next_result = await activate_next_scheduled_run(
            user,
            service="xmpp",
            channel_identifier=xmpp_jid_for_user(user),
            sender_identifier=xmpp_jid_for_user(user),
        )
        responses.extend(next_result.responses)
    return DataEntryActionResult(
        handled=True,
        responses=responses,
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
            responses=["Persistent done is only available for text gathers that you finish manually."],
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
        .order_by("user_id", "name")
    )
    for definition in definitions:
        checked += 1
        next_due_at = next_due_at_for_definition(definition)
        if next_due_at is None or next_due_at > current_time:
            continue
        window_start = definition.schedule_window_start
        window_end = definition.schedule_window_end
        if window_start is not None and window_end is not None:
            local_hour = current_time.astimezone(timezone.get_current_timezone()).hour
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
            ai_enabled=bool(definition.default_ai_enabled and entry_type_supports_ai(definition.entry_type)),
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


async def process_scheduler_tick(*, now=None, service: str = "xmpp") -> dict:
    due_summary = await sync_to_async(enqueue_due_runs, thread_sensitive=True)(
        now=now,
        service=service,
    )
    timeout_summary = await sync_to_async(timeout_stale_runs, thread_sensitive=True)(
        now=now,
    )
    promoted_runs: list[DataEntryRun] = []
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
            await notify_xmpp_user(user, _start_messages_for_run(promoted))

    return {
        "checked": int(due_summary.get("checked") or 0),
        "created": int(due_summary.get("created") or 0),
        "timed_out": int(timeout_summary.get("timed_out") or 0),
        "promoted": len(promoted_runs),
        "runs": promoted_runs,
    }
