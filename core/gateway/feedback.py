from __future__ import annotations

from asgiref.sync import sync_to_async
from django.utils import timezone

from core.gateway import opencode_adapter
from core.gateway.data_entry import DataEntryActionResult
from core.models import (
    DataEntryFragment,
    DataEntryRun,
    GatewayCommandEvent,
    GatewayFeedback,
    OpenCodeServer,
    OpenCodeSessionLink,
)


def _active_feedback_draft(user):
    return (
        GatewayFeedback.objects.filter(
            user=user,
            status=GatewayFeedback.Status.DRAFT,
        )
        .order_by("-updated_at", "-created_at")
        .first()
    )


def _serialize_active_run(user) -> dict:
    run = (
        DataEntryRun.objects.select_related("definition")
        .filter(
            user=user,
            status__in=(
                DataEntryRun.Status.COLLECTING,
                DataEntryRun.Status.AI_PREVIEWED,
                DataEntryRun.Status.READY_TO_SUBMIT,
            ),
        )
        .order_by("-updated_at", "-created_at")
        .first()
    )
    if run is None:
        return {}
    fragments = list(
        DataEntryFragment.objects.filter(run=run, deleted_at__isnull=True)
        .order_by("ordinal", "created_at")
        .values_list("text", flat=True)[:12]
    )
    return {
        "run_id": str(run.id),
        "definition_id": str(run.definition_id),
        "definition_name": str(run.definition.name or "").strip(),
        "entry_type": str(run.definition.entry_type or "").strip(),
        "ai_enabled": bool(run.ai_enabled),
        "prompt_text": str(run.prompt_text or "").strip(),
        "service": str(run.service or "").strip(),
        "channel_identifier": str(run.channel_identifier or "").strip(),
        "sender_identifier": str(run.sender_identifier or "").strip(),
        "fragment_count": len(fragments),
        "fragment_preview": [
            str(row or "") for row in fragments if str(row or "").strip()
        ],
    }


def _serialize_recent_command(user) -> dict:
    events = list(
        GatewayCommandEvent.objects.filter(user=user).order_by(
            "-updated_at", "-created_at"
        )[:5]
    )
    event = None
    for candidate in events:
        if str(candidate.command_name or "").strip().lower() == "feedback":
            continue
        event = candidate
        break
    if event is None:
        return {}
    return {
        "event_id": int(event.id),
        "command_name": str(event.command_name or "").strip(),
        "command_text": str(event.command_text or "").strip(),
        "status": str(event.status or "").strip(),
        "error": str(event.error or "").strip(),
        "created_at": event.created_at.isoformat() if event.created_at else "",
        "request_meta": dict(event.request_meta or {}),
        "response_meta": dict(event.response_meta or {}),
    }


async def get_active_feedback_draft(user):
    return await sync_to_async(_active_feedback_draft)(user)


async def start_feedback(
    user,
    *,
    service: str,
    channel_identifier: str,
    sender_identifier: str,
    source_message=None,
    message_meta: dict | None = None,
    payload: dict | None = None,
):
    existing = await get_active_feedback_draft(user)
    if existing is not None:
        return DataEntryActionResult(
            handled=True,
            responses=[
                "Feedback mode is already active. Keep typing, then use .save/.end to submit or .cancel/.abort to discard."
            ],
            response_kinds=["info"],
        )

    def _create():
        return GatewayFeedback.objects.create(
            user=user,
            source_message=source_message,
            source_service=str(service or "xmpp").strip() or "xmpp",
            channel_identifier=str(channel_identifier or "").strip(),
            sender_identifier=str(sender_identifier or "").strip(),
            status=GatewayFeedback.Status.DRAFT,
            context={
                "active_run": _serialize_active_run(user),
                "latest_command": _serialize_recent_command(user),
                "message_meta": dict(message_meta or {}),
                "payload": dict(payload or {}),
            },
        )

    feedback = await sync_to_async(_create)()
    return DataEntryActionResult(
        handled=True,
        responses=[
            "Feedback mode started. Type feedback over one or more messages. Use .save/.end to submit or .cancel/.abort to discard.",
            f"Feedback draft #{feedback.id} is tracking the current gateway context.",
        ],
        response_kinds=["info", "info"],
    )


async def append_feedback(user, text: str):
    body = str(text or "")
    if not body.strip():
        return DataEntryActionResult(handled=False, responses=[])
    draft = await get_active_feedback_draft(user)
    if draft is None:
        return DataEntryActionResult(handled=False, responses=[])

    def _append():
        current = str(draft.body or "")
        current = f"{current}\n{body}".strip() if current.strip() else body.strip()
        draft.body = current
        draft.save(update_fields=["body", "updated_at"])
        line_count = len([row for row in current.splitlines() if row.strip()])
        return line_count

    line_count = await sync_to_async(_append)()
    return DataEntryActionResult(
        handled=True,
        responses=[
            f"Feedback noted ({line_count} line{'s' if line_count != 1 else ''})."
        ],
        response_kinds=["value"],
    )


async def save_feedback(user):
    draft = await get_active_feedback_draft(user)
    if draft is None:
        return DataEntryActionResult(handled=False, responses=[])
    if not str(draft.body or "").strip():
        return DataEntryActionResult(
            handled=True,
            responses=[
                "Feedback draft is empty. Type some feedback first or use .cancel."
            ],
            response_kinds=["error"],
        )

    def _save():
        draft.status = GatewayFeedback.Status.SUBMITTED
        draft.save(update_fields=["status", "updated_at"])

    await sync_to_async(_save)()
    return DataEntryActionResult(
        handled=True,
        responses=[
            f"Submitted feedback #{draft.id}. It is now visible in the feedback review panel."
        ],
        response_kinds=["value"],
    )


async def cancel_feedback(user):
    draft = await get_active_feedback_draft(user)
    if draft is None:
        return DataEntryActionResult(handled=False, responses=[])

    def _cancel():
        draft.status = GatewayFeedback.Status.CANCELLED
        draft.save(update_fields=["status", "updated_at"])

    await sync_to_async(_cancel)()
    return DataEntryActionResult(
        handled=True,
        responses=[f"Discarded feedback draft #{draft.id}."],
        response_kinds=["info"],
    )


def _address_prompt(
    feedback: GatewayFeedback, *, submission_text: str | None = None
) -> str:
    effective_text = str(submission_text or feedback.body or "").strip()
    return "\n".join(
        [
            "Implement the following:",
            "",
            "Feedback from the user:",
            effective_text,
            "",
            "If available, use the MCP browser to verify functionality if you made UI changes.",
        ]
    ).strip()


async def address_feedback(
    feedback: GatewayFeedback,
    *,
    operator,
    server: OpenCodeServer,
    session: OpenCodeSessionLink,
    submission_text: str | None = None,
) -> list[str]:
    config = {
        "base_url": str(server.base_url or "").strip(),
        "session_id": str(session.remote_session_id or "").strip(),
        "username": str(server.username or "").strip(),
        "password": str(server.password or "").strip(),
    }
    rows = await opencode_adapter.submit_message(
        config=config,
        prompt=_address_prompt(feedback, submission_text=submission_text),
    )

    def _save():
        feedback.status = GatewayFeedback.Status.ADDRESSED
        feedback.addressed_by = operator
        feedback.addressed_at = timezone.now()
        feedback.addressed_server = server
        feedback.addressed_session = session
        feedback.addressed_output = "\n".join(
            str(row or "").strip() for row in rows if str(row or "").strip()
        )
        feedback.address_meta = {
            "server_name": str(server.name or "").strip(),
            "session_name": str(session.name or "").strip(),
            "remote_session_id": str(session.remote_session_id or "").strip(),
            "submitted_feedback_text": str(
                submission_text if submission_text is not None else feedback.body or ""
            ).strip(),
        }
        feedback.save(
            update_fields=[
                "status",
                "addressed_by",
                "addressed_at",
                "addressed_server",
                "addressed_session",
                "addressed_output",
                "address_meta",
                "updated_at",
            ]
        )

    await sync_to_async(_save)()
    return rows
