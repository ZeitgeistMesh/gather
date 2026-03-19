from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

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
    "bullet": DataEntryDefinition.EntryType.BULLET_POINTS,
    "bullets": DataEntryDefinition.EntryType.BULLET_POINTS,
    "bullet_points": DataEntryDefinition.EntryType.BULLET_POINTS,
    "bullet_ai": DataEntryDefinition.EntryType.BULLET_POINTS_AI,
    "bullets_ai": DataEntryDefinition.EntryType.BULLET_POINTS_AI,
    "bullet_points_ai": DataEntryDefinition.EntryType.BULLET_POINTS_AI,
    "int": DataEntryDefinition.EntryType.INTEGER,
    "integer": DataEntryDefinition.EntryType.INTEGER,
    "float": DataEntryDefinition.EntryType.FLOAT,
    "image": DataEntryDefinition.EntryType.IMAGE,
    "video": DataEntryDefinition.EntryType.VIDEO,
    "audio": DataEntryDefinition.EntryType.AUDIO,
}


NON_AI_ENTRY_TYPES = {
    DataEntryDefinition.EntryType.INTEGER,
    DataEntryDefinition.EntryType.FLOAT,
}


@dataclass(slots=True)
class DataEntryActionResult:
    handled: bool
    responses: list[str]


SCHEDULE_KEYWORDS = {
    "hourly": timedelta(hours=1),
    "daily": timedelta(days=1),
    "weekly": timedelta(days=7),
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


def parse_schedule_expression(value: str) -> timedelta | None:
    text = str(value or "").strip().lower()
    if not text:
        return None
    if parse_daily_time_expression(text) is not None:
        return timedelta(days=1)
    if text in SCHEDULE_KEYWORDS:
        return SCHEDULE_KEYWORDS[text]
    if text.startswith("every "):
        text = text[6:].strip()
    match = re.match(r"^(\d+)\s*([smhdw])$", text)
    if not match:
        return None
    amount = max(1, int(match.group(1)))
    unit = match.group(2)
    if unit == "s":
        return timedelta(seconds=amount)
    if unit == "m":
        return timedelta(minutes=amount)
    if unit == "h":
        return timedelta(hours=amount)
    if unit == "d":
        return timedelta(days=amount)
    if unit == "w":
        return timedelta(days=amount * 7)
    return None


def describe_schedule_expression(value: str) -> str:
    text = str(value or "").strip()
    daily_time = parse_daily_time_expression(text)
    if daily_time is not None:
        return f"Daily at {daily_time.strftime('%H:%M:%S')}"
    interval = parse_schedule_expression(text)
    if interval is None:
        return "Manual only"
    if text:
        return text
    seconds = int(interval.total_seconds())
    if seconds % 86400 == 0:
        days = seconds // 86400
        return "daily" if days == 1 else f"{days}d"
    if seconds % 3600 == 0:
        hours = seconds // 3600
        return "hourly" if hours == 1 else f"{hours}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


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
    return anchor + interval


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
    if entry_type == DataEntryDefinition.EntryType.INTEGER:
        return {"value": int(original_text.strip())}
    if entry_type == DataEntryDefinition.EntryType.FLOAT:
        return {"value": float(original_text.strip())}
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
):
    resolved_type = _resolve_entry_type(entry_type)
    if not resolved_type:
        return DataEntryActionResult(
            handled=True,
            responses=[
                "Unknown type. Try text, text_ai, bullets, bullets_ai, int, float, image, video, or audio."
            ],
        )

    normalized_name = _normalize_name(name)
    if not normalized_name:
        return DataEntryActionResult(handled=True, responses=["Name is required."])
    schedule_value = str(schedule_expression or "").strip()
    if schedule_value and parse_schedule_expression(schedule_value) is None:
        return DataEntryActionResult(
            handled=True,
            responses=["Unknown schedule. Try 15m, 2h, 1d, hourly, or daily."],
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
            default_ai_enabled=resolved_type in {
                DataEntryDefinition.EntryType.MANUAL_TEXT_AI,
                DataEntryDefinition.EntryType.BULLET_POINTS_AI,
            },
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

    if is_numeric:
        return await finalize_run(user)
    return DataEntryActionResult(handled=True, responses=[])


async def undo_last_fragment(user):
    def _undo():
        run = _current_active_run(user)
        if run is None:
            return None, None
        fragment = (
            run.fragments.filter(deleted_at__isnull=True)
            .order_by("-ordinal", "-created_at")
            .first()
        )
        if fragment is None:
            return run, None
        fragment.deleted_at = timezone.now()
        fragment.deleted_reason = "undo"
        fragment.save(update_fields=["deleted_at", "deleted_reason", "updated_at"])
        return run, fragment

    run, fragment = await sync_to_async(_undo)()
    if run is None:
        return DataEntryActionResult(handled=True, responses=["No active gather."])
    if fragment is None:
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


def _start_messages_for_run(run: DataEntryRun, *, verb: str = "Started") -> list[str]:
    lines = [
        f"{verb} '{run.definition.name}' ({_format_type_label(run.definition.entry_type)}).",
        "Use .done to finish, .cancel to stop, .undo to remove the previous fragment, and .help for context-aware help.",
    ]
    description = str(getattr(run.definition, "description", "") or "").strip()
    if description:
        lines.append(description)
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
        return DataEntryActionResult(handled=True, responses=["No active gather."])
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
        return DataEntryActionResult(handled=True, responses=["No active gather."])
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
        return DataEntryActionResult(handled=True, responses=["No active gather."])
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
        return DataEntryActionResult(handled=True, responses=["No active gather."])
    return DataEntryActionResult(
        handled=True,
        responses=["Updated the active prompt."],
    )


async def improve_prompt_with_ai(user):
    run = await get_active_run(user)
    if run is None:
        return DataEntryActionResult(handled=True, responses=["No active gather."])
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
                        ".delete <name>",
                        ".stopall <name>",
                        "",
                        "Commands can be shortened when unambiguous.",
                    ]
                ),
            ],
        )
    type_label = _format_type_label(run.definition.entry_type)
    lines = [f"Active gather: {run.definition.name} ({type_label})."]
    description = str(getattr(run.definition, "description", "") or "").strip()
    if description:
        lines.append(description)
    lines.extend(
        [
            "",
            "To leave this capture now, use .cancel.",
            "To leave this capture, clear queued future prompts, and pause this gatherer, use .stopall.",
            "",
            "Primary commands:",
            ".done",
            ".cancel",
            ".stopall",
            ".delete <name>",
            ".undo",
            ".ai",
            ".prompt",
            "",
            "Commands can be shortened when unambiguous.",
            "If you make a mistake, use .undo to remove the previous fragment.",
        ]
    )
    if run.definition.entry_type in {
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


async def finalize_run(user):
    run = await get_active_run(user)
    if run is None:
        return DataEntryActionResult(handled=True, responses=["No active gather."])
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
        return run

    await sync_to_async(_finalize)()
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
