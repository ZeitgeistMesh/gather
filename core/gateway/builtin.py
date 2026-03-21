from __future__ import annotations

import re

from asgiref.sync import sync_to_async

from core.gateway import data_entry
from core.gateway.commands import (
    GatewayCommandContext,
    GatewayCommandRoute,
    dispatch_gateway_command,
)
from core.gateway.definitions import (
    COMMAND_PREFIXES,
    CommandResolution,
    ambiguous_command_candidates,
    command_definitions,
    help_lines_from_definitions,
    resolve_command,
    suggest_command,
)
from core.models import (
    DerivedTask,
    Person,
    TaskProject,
)
from core.tasks.engine import create_task_record_and_sync, mark_task_completed_and_sync

TASK_COMMAND_MATCH_RE = re.compile(
    r"^\s*(?:[.!](?:tasks\b|l\b|list\b))", re.IGNORECASE
)
def gateway_help_lines() -> list[str]:
    return help_lines_from_definitions()


def gateway_help_message() -> str:
    return "\n".join(gateway_help_lines())


def _parse_task_create(rest: str) -> tuple[str, str]:
    text = str(rest or "").strip()
    if not text.lower().startswith("add "):
        return "", ""
    payload = text[4:].strip()
    if "::" in payload:
        project_name, title = payload.split("::", 1)
        return str(project_name or "").strip(), str(title or "").strip()
    return "", ""


def _rebuild_primary_command(resolved: CommandResolution) -> str:
    primary = str(resolved.spec.name or "").strip().lower()
    args = [str(item or "") for item in resolved.args]
    token = f".{primary}"
    if args:
        return f"{token} {' '.join(args)}".strip()
    return token


def _resolved_name(value: str) -> str:
    resolved = resolve_command(value)
    if resolved is None:
        return ""
    return str(resolved.spec.name or "").strip().lower()


def _parse_create_arguments(args: tuple[str, ...]) -> tuple[str, str, str]:
    values = [str(item or "").strip() for item in args if str(item or "").strip()]
    if len(values) < 2:
        return "", "", ""
    for type_index in range(len(values) - 1, 0, -1):
        candidate_type = values[type_index]
        if not data_entry._resolve_entry_type(candidate_type):
            continue
        candidate_name = " ".join(values[:type_index]).strip()
        candidate_schedule = " ".join(values[type_index + 1 :]).strip()
        if not candidate_name:
            continue
        if candidate_schedule and data_entry.parse_schedule_expression(candidate_schedule) is None:
            continue
        return candidate_name, candidate_type, candidate_schedule
    return "", "", ""


async def handle_tasks_command(
    user,
    body,
    emit,
    *,
    service: str = "",
    channel_identifier: str = "",
    sender_identifier: str = "",
):
    resolved = resolve_command(body)
    command = (
        _rebuild_primary_command(resolved)
        if resolved is not None and resolved.spec.name == "tasks"
        else str(body or "").strip()
    )
    lower_command = command.lower()
    if not TASK_COMMAND_MATCH_RE.match(command):
        return False
    if lower_command.startswith(".tasks"):
        rest = command[len(".tasks") :].strip()
    elif lower_command.startswith(".list") or lower_command.startswith(".l"):
        rest = "list"
    else:
        rest = "list " + command[2:].strip() if len(command) > 2 else "list"

    if rest.startswith("list"):
        parts = rest.split()
        status_filter = parts[1] if len(parts) > 1 else "open"
        limit = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 10
        tasks = await sync_to_async(list)(
            DerivedTask.objects.filter(
                user=user, status_snapshot=status_filter
            ).order_by("-id")[:limit]
        )
        if not tasks:
            emit(f"no {status_filter} tasks")
        else:
            for task in tasks:
                emit(f"#{task.reference_code} [{task.status_snapshot}] {task.title}")
        return True

    project_name, title = _parse_task_create(rest)
    if project_name or rest.startswith("add "):
        if not project_name or not title:
            emit("usage: .tasks add <project> :: <title>")
            return True
        project = await sync_to_async(
            lambda: TaskProject.objects.filter(user=user, name__iexact=project_name)
            .order_by("name")
            .first()
        )()
        if project is None:
            emit(f"project_not_found:{project_name}")
            return True
        task, _event = await create_task_record_and_sync(
            user=user,
            project=project,
            title=title,
            source_service=str(service or "web").strip().lower() or "web",
            source_channel=str(channel_identifier or "").strip(),
            actor_identifier=str(sender_identifier or "").strip(),
            immutable_payload={
                "origin": "gateway.tasks.add",
                "channel_service": str(service or "").strip().lower(),
                "channel_identifier": str(channel_identifier or "").strip(),
            },
            event_payload={
                "command": ".tasks add",
                "via": "gateway_builtin",
            },
        )
        emit(f"created #{task.reference_code} [{project.name}] {task.title}")
        return True

    if rest.startswith("show "):
        ref = rest[len("show ") :].strip().lstrip("#")
        try:
            task = await sync_to_async(DerivedTask.objects.get)(
                user=user, reference_code=ref
            )
            emit(f"#{task.reference_code} {task.title}")
            emit(f"status: {task.status_snapshot}")
        except DerivedTask.DoesNotExist:
            emit(f"task_not_found:#{ref}")
        return True

    if rest.startswith("complete "):
        ref = rest[len("complete ") :].strip().lstrip("#")
        try:
            task = await sync_to_async(DerivedTask.objects.select_related("project").get)(
                user=user, reference_code=ref
            )
            await mark_task_completed_and_sync(
                task=task,
                actor_identifier=str(sender_identifier or "").strip(),
                payload={
                    "marker": ref,
                    "command": ".tasks complete",
                    "via": "gateway_builtin",
                },
            )
            emit(f"completed #{ref}")
        except DerivedTask.DoesNotExist:
            emit(f"task_not_found:#{ref}")
        return True

    if rest.startswith("undo "):
        ref = rest[len("undo ") :].strip().lstrip("#")
        try:
            task = await sync_to_async(DerivedTask.objects.get)(
                user=user, reference_code=ref
            )
            await sync_to_async(task.delete)()
            emit(f"removed #{ref}")
        except DerivedTask.DoesNotExist:
            emit(f"task_not_found:#{ref}")
        return True

    emit(
        "tasks: .l | .tasks list [status] [limit] | "
        ".tasks add <project> :: <title> | "
        ".tasks show #<ref> | "
        ".tasks complete #<ref> | "
        ".tasks undo #<ref>"
    )
    return True


async def dispatch_builtin_gateway_command(
    *,
    user,
    command_text: str,
    service: str,
    channel_identifier: str,
    sender_identifier: str,
    source_message,
    message_meta: dict,
    payload: dict,
    emit,
) -> bool:
    text = str(command_text or "").strip()
    resolved = resolve_command(text)
    has_prefix = bool(text) and text[0] in COMMAND_PREFIXES
    active_run = await data_entry.get_active_run(user)

    async def _contacts_handler(_ctx, out):
        persons = await sync_to_async(list)(Person.objects.filter(user=user).order_by("name"))
        if not persons:
            out("No contacts found.")
            return True
        out("Contacts: " + ", ".join([p.name for p in persons]))
        return True

    async def _help_handler(_ctx, out):
        if active_run is not None:
            result = await data_entry.show_help(user)
            out("\n".join(str(line or "") for line in result.responses if str(line or "").strip()))
            return result.handled
        out(gateway_help_message())
        return True

    async def _whoami_handler(_ctx, out):
        out(str(user.__dict__))
        return True

    async def _tasks_handler(_ctx, out):
        return await handle_tasks_command(
            user,
            text,
            out,
            service=service,
            channel_identifier=channel_identifier,
            sender_identifier=sender_identifier,
        )

    async def _create_handler(_ctx, out):
        args = resolved.args if resolved is not None else ()
        name, entry_type, schedule_expression = _parse_create_arguments(args)
        if not name or not entry_type:
            out("Usage: .create <name> <type> [schedule]")
            out("Try .create pushups float 1d or .create morning journal text.")
            return True
        result = await data_entry.create_definition(
            user,
            name=name,
            entry_type=entry_type,
            schedule_expression=schedule_expression,
        )
        for line in result.responses:
            out(line)
        return result.handled

    async def _start_handler(_ctx, out):
        args = resolved.args if resolved is not None else ()
        name = " ".join(args).strip()
        result = await data_entry.start_run(
            user,
            name=name,
            service=service,
            channel_identifier=channel_identifier,
            sender_identifier=sender_identifier,
        )
        for line in result.responses:
            out(line)
        return result.handled

    async def _done_handler(_ctx, out):
        result = await data_entry.finalize_run(user)
        for line in result.responses:
            out(line)
        return result.handled

    async def _pd_handler(_ctx, out):
        result = await data_entry.persistent_done(user)
        for line in result.responses:
            out(line)
        return result.handled

    async def _cancel_handler(_ctx, out):
        result = await data_entry.cancel_run(user)
        for line in result.responses:
            out(line)
        return result.handled

    async def _stopall_handler(_ctx, out):
        args = resolved.args if resolved is not None else ()
        name = " ".join(args).strip()
        result = await data_entry.stop_all_runs(user, name=name)
        for line in result.responses:
            out(line)
        return result.handled

    async def _delete_handler(_ctx, out):
        args = resolved.args if resolved is not None else ()
        name = " ".join(args).strip()
        if not name:
            out("Usage: .delete <name>")
            return True
        result = await data_entry.delete_definition(user, name=name)
        for line in result.responses:
            out(line)
        return result.handled

    async def _undo_handler(_ctx, out):
        result = await data_entry.undo_last_fragment(user)
        for line in result.responses:
            out(line)
        return result.handled

    async def _ai_handler(_ctx, out):
        args = tuple(item.lower() for item in (resolved.args if resolved is not None else ()))
        if not args:
            result = await data_entry.preview_ai(user)
        elif args[0] == "on":
            result = await data_entry.set_ai_enabled(user, True)
        elif args[0] == "off":
            result = await data_entry.set_ai_enabled(user, False)
        else:
            result = data_entry.DataEntryActionResult(
                handled=True,
                responses=["Usage: .ai | .ai on | .ai off"],
            )
        for line in result.responses:
            out(line)
        return result.handled

    async def _prompt_handler(_ctx, out):
        args = resolved.args if resolved is not None else ()
        if not args:
            active = await data_entry.get_active_run(user)
            if active is None:
                result = data_entry.DataEntryActionResult(
                    handled=True,
                    responses=["No active gather."],
                )
            else:
                prompt_text = str(active.prompt_text or "").strip() or "(empty)"
                result = data_entry.DataEntryActionResult(
                    handled=True,
                    responses=[f"Prompt: {prompt_text}"],
                )
        elif len(args) == 1 and str(args[0]).strip().lower() == "ai":
            result = await data_entry.improve_prompt_with_ai(user)
        else:
            result = await data_entry.set_prompt_text(user, " ".join(args).strip())
        for line in result.responses:
            out(line)
        return result.handled

    if resolved is None:
        if has_prefix:
            ambiguous = ambiguous_command_candidates(text)
            if ambiguous:
                p = text[0]
                options = ", ".join(f"{p}{name}" for name in ambiguous)
                emit(f"Ambiguous command: {options}.")
                return True
        suggestion = suggest_command(text) if has_prefix else None
        if suggestion is not None:
            primary, matched = suggestion
            alias_note = ""
            if matched != primary:
                alias_note = f" ({text[0]}{matched})"
            emit(f"Did you mean: {text[0]}{primary}{alias_note}?")
            return True
        if active_run is not None:
            result = await data_entry.append_fragment(
                user,
                text=text,
                service=service,
                channel_identifier=channel_identifier,
                sender_identifier=sender_identifier,
                source_message=source_message,
            )
            for line in result.responses:
                emit(line)
            return result.handled
        emit(data_entry.inactive_feedback(attempted_command=has_prefix))
        return True

    canonical_text = _rebuild_primary_command(resolved)

    handler_map = {
        "contacts": _contacts_handler,
        "help": _help_handler,
        "whoami": _whoami_handler,
        "tasks": _tasks_handler,
        "create": _create_handler,
        "start": _start_handler,
        "done": _done_handler,
        "pd": _pd_handler,
        "cancel": _cancel_handler,
        "stopall": _stopall_handler,
        "delete": _delete_handler,
        "undo": _undo_handler,
        "ai": _ai_handler,
        "prompt": _prompt_handler,
    }
    routes = [
        GatewayCommandRoute(
            name=spec.name,
            scope_key=str(spec.scope_key or f"gateway.{spec.name}"),
            matcher=lambda value, command_name=spec.name: _resolved_name(value) == command_name,
            handler=handler_map[spec.name],
        )
        for spec in command_definitions()
        if spec.name in handler_map
    ]

    handled = await dispatch_gateway_command(
        context=GatewayCommandContext(
            user=user,
            source_message=source_message,
            service=str(service or "xmpp"),
            channel_identifier=str(channel_identifier or ""),
            sender_identifier=str(sender_identifier or ""),
            message_text=canonical_text,
            message_meta=dict(message_meta or {}),
            payload=dict(payload or {}),
        ),
        routes=routes,
        emit=emit,
    )
    return handled
