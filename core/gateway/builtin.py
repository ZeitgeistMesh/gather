from __future__ import annotations

import re
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.utils import timezone

from core.gateway import data_entry
from core.gateway import feedback as gateway_feedback
from core.gateway.commands import (
    GatewayCommandContext,
    GatewayCommandRoute,
    dispatch_gateway_command,
)
from core.gateway.definitions import (
    COMMAND_PREFIXES,
    CommandResolution,
    all_help_lines,
    ambiguous_command_candidates,
    command_definitions,
    find_help_command,
    find_help_section,
    help_lines_from_definitions,
    resolve_command,
    suggest_command,
)
from core.models import (
    DerivedTask,
    Person,
    TaskProject,
    UserGatewayProfile,
)
from core.tasks.engine import create_task_record_and_sync, mark_task_completed_and_sync

# ── Help level thresholds ─────────────────────────────────────────────────────
HELP_SCORE_COMPACT = 8.0  # expertise_score >= this → compact help
HELP_SCORE_MINIMAL = 25.0  # expertise_score >= this → minimal help
HELP_BOOST_DURATION = timedelta(minutes=10)


def _get_gateway_profile_sync(user) -> UserGatewayProfile:
    profile, _ = UserGatewayProfile.objects.get_or_create(user=user)
    return profile


async def _get_gateway_profile(user) -> UserGatewayProfile:
    return await sync_to_async(_get_gateway_profile_sync)(user)


def _effective_elitism_tier(profile: UserGatewayProfile) -> int:
    """Return the active elitism tier (0-3).

    Tier is derived from the operator-controlled ``elitist_mode`` toggle and
    advances naturally with ``expertise_score``:

    - tier 0: elitist_mode off — normal verbosity
    - tier 1: elitist_mode on, score < HELP_SCORE_COMPACT — values only
    - tier 2: elitist_mode on, score >= HELP_SCORE_COMPACT — values + errors
    - tier 3: elitist_mode on, score >= HELP_SCORE_MINIMAL — values + errors + persist
    """
    if not getattr(profile, "elitist_mode", False):
        return 0
    score = float(profile.expertise_score or 0)
    if score >= HELP_SCORE_MINIMAL:
        return 3
    if score >= HELP_SCORE_COMPACT:
        return 2
    return 1


def _compute_help_level(profile: UserGatewayProfile) -> str:
    """Return 'full', 'compact', 'minimal', or 'elitist'."""
    if _effective_elitism_tier(profile) > 0:
        return "elitist"
    now = timezone.now()
    if profile.help_boost_until and profile.help_boost_until > now:
        return "full"
    score = float(profile.expertise_score or 0)
    if score >= HELP_SCORE_MINIMAL:
        return "minimal"
    if score >= HELP_SCORE_COMPACT:
        return "compact"
    return "full"


def _command_score_delta(token: str, via_alias: str, is_prefix: bool) -> float:
    """Score a command invocation based on how abbreviated it was.

    Short keywords score highest. Prefix/alias completions score more than
    typing the full command. Gatherer name prefix completions add a bonus.
    """
    token_len = len(str(token or ""))
    # Shorter token → higher score (command shortening)
    if token_len <= 1:
        base = 3.0
    elif token_len <= 2:
        base = 2.0
    elif token_len <= 3:
        base = 1.5
    elif token_len <= 4:
        base = 1.0
    else:
        base = 0.4
    # Prefix completion (not exact name) → extra credit
    if is_prefix:
        base += 0.5
    return base


async def _record_command_usage(
    user, token: str, via_alias: str, is_prefix: bool = False
) -> None:
    """Update expertise score for a successful command dispatch."""
    delta = _command_score_delta(token, via_alias, is_prefix)

    def _update():
        profile, _ = UserGatewayProfile.objects.get_or_create(user=user)
        profile.expertise_score = min(
            200.0, float(profile.expertise_score or 0) + delta
        )
        profile.save(update_fields=["expertise_score", "updated_at"])

    await sync_to_async(_update)()


async def _boost_help(user) -> None:
    """Reset expertise score partially and set a full-help boost window."""

    def _update():
        profile, _ = UserGatewayProfile.objects.get_or_create(user=user)
        profile.expertise_score = max(0.0, float(profile.expertise_score or 0) - 5.0)
        profile.help_boost_until = timezone.now() + HELP_BOOST_DURATION
        profile.save(
            update_fields=["expertise_score", "help_boost_until", "updated_at"]
        )

    await sync_to_async(_update)()


TASK_COMMAND_MATCH_RE = re.compile(r"^\s*(?:[.!](?:tasks\b|lt\b))", re.IGNORECASE)

_HELPALL_CHUNK_LIMIT = 1800  # characters per message; below typical XMPP stanza limits


def _emit_helpall_chunks(lines: list[str], out) -> None:
    """Split the full manual into chunks under _HELPALL_CHUNK_LIMIT characters.

    Splits at blank-line boundaries so command entries are never bisected.
    """
    current_lines: list[str] = []
    current_len = 0

    def _flush():
        if current_lines:
            out("\n".join(current_lines))

    for line in lines:
        # A blank line is a natural split point — flush if the chunk is already large.
        if line == "" and current_len >= _HELPALL_CHUNK_LIMIT:
            _flush()
            current_lines = []
            current_len = 0
            continue
        current_lines.append(line)
        current_len += len(line) + 1  # +1 for the newline

    _flush()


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
        if (
            candidate_schedule
            and data_entry.parse_schedule_expression(candidate_schedule) is None
        ):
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
    command = str(body or "").strip()
    if resolved is not None and resolved.spec.name == "tasks":
        if str(resolved.via_alias or "").strip().lower() == "lt" or (
            len(resolved.args) == 0 and str(command).strip().lower() != ".tasks"
        ):
            command = ".lt"
    lower_command = command.lower()
    if not TASK_COMMAND_MATCH_RE.match(command):
        return False
    if lower_command.startswith(".tasks"):
        rest = command[len(".tasks") :].strip()
    elif lower_command.startswith(".lt"):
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
            lambda: (
                TaskProject.objects.filter(user=user, name__iexact=project_name)
                .order_by("name")
                .first()
            )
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
            task = await sync_to_async(
                DerivedTask.objects.select_related("project").get
            )(user=user, reference_code=ref)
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
        "tasks: .lt | .tasks list [status] [limit] | "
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
    active_feedback = await gateway_feedback.get_active_feedback_draft(user)
    _active_run_id_before = active_run.id if active_run is not None else None
    pending_outputs = await data_entry.has_foreign_pending_outputs(
        user,
        current_run=active_run,
        include_current=active_feedback is not None,
    )

    # Load user profile for help-level and elitism tier decisions.
    profile = await _get_gateway_profile(user)
    help_level = _compute_help_level(profile)
    elitism_tier = _effective_elitism_tier(profile)
    elitist = elitism_tier > 0

    # ── Elitist-mode emit wrapper ─────────────────────────────────────────────
    # In elitist mode (tier > 0) we collect all messages into a buffer.
    # _flush_elitist() applies tier rules to decide what to actually send:
    #
    #   Tier 1 — values only:
    #     New gather started → emit description (if set) or ".".
    #     Any other action   → emit ".".
    #
    #   Tier 2 — values and errors:
    #     Tagged-value messages → emitted verbatim.
    #     Tagged-error messages → emitted verbatim.
    #     Everything else       → suppressed (no dot).
    #
    #   Tier 3 — values, errors, and persist confirmations:
    #     Same as tier 2, plus tagged-persist messages are emitted.
    #
    # Handlers tag messages by prefixing with a private sentinel that is
    # stripped before delivery:
    #   "\x00value\x00<text>"  — a captured value echo
    #   "\x00error\x00<text>"  — an error / rejection
    #   "\x00persist\x00<text>"— a persist-chain confirmation
    #
    # Untagged messages are treated as informational and suppressed in tier 2+.
    _VALUE_TAG = "\x00value\x00"
    _ERROR_TAG = "\x00error\x00"
    _PERSIST_TAG = "\x00persist\x00"

    _ALL_TAGS = ("\x00value\x00", "\x00error\x00", "\x00persist\x00")

    def _strip_tag(msg: str) -> str:
        """Strip any leading elitism sentinel tag, returning the bare message."""
        for tag in _ALL_TAGS:
            if msg.startswith(tag):
                return msg[len(tag) :]
        return msg

    _real_emit = emit
    _elitist_buf: list[str] = []

    def _emit(msg: str) -> None:
        if elitist:
            _elitist_buf.append(str(msg or ""))
        else:
            # Strip tags before delivery in non-elitist mode.
            _real_emit(
                data_entry.apply_pending_prefix(
                    _strip_tag(str(msg or "")), has_pending=pending_outputs
                )
            )

    async def _absorb_pending_feedback_outputs() -> None:
        if active_feedback is None:
            return
        items = await data_entry.drain_pending_output_items(
            user,
            current_run=active_run,
            include_current=True,
        )
        absorbed_lines: list[str] = []
        for item in items:
            text = str(dict(item or {}).get("text") or "").strip()
            quoted = bool(dict(item or {}).get("quoted"))
            if not text:
                continue
            if quoted:
                absorbed_lines.append(
                    "\n".join(f"> {line}" for line in text.splitlines())
                )
            else:
                absorbed_lines.append(text)
        if absorbed_lines:
            await gateway_feedback.append_feedback(user, "\n".join(absorbed_lines))

    async def _flush_elitist() -> None:
        if not elitist or not _elitist_buf:
            return
        if elitism_tier == 1:
            # Tier 1: values only — emit description if new gather, else ".".
            active = await data_entry.get_active_run(user)
            active_id_after = active.id if active is not None else None
            if active_id_after is not None and active_id_after != _active_run_id_before:
                description = str(
                    getattr(active.definition, "description", "") or ""
                ).strip()
                if description:
                    _real_emit(description)
                    return
            # Emit any value-tagged messages; fall back to "." if none.
            value_msgs = [
                m[len(_VALUE_TAG) :] for m in _elitist_buf if m.startswith(_VALUE_TAG)
            ]
            if value_msgs:
                for v in value_msgs:
                    _real_emit(v)
            else:
                _real_emit(".")
        else:
            # Tiers 2 and 3: emit tagged messages that qualify.
            for msg in _elitist_buf:
                if msg.startswith(_VALUE_TAG):
                    _real_emit(msg[len(_VALUE_TAG) :])
                elif msg.startswith(_ERROR_TAG):
                    _real_emit(msg[len(_ERROR_TAG) :])
                elif elitism_tier >= 3 and msg.startswith(_PERSIST_TAG):
                    _real_emit(msg[len(_PERSIST_TAG) :])

    def _emit_result(result, out=None) -> None:
        """Emit each response in result using the appropriate tagged emitter.

        Uses ``out`` when provided (routes through _captured_emit for logging),
        otherwise falls back to ``_emit`` directly.
        """
        send = out if out is not None else _emit
        for i, line in enumerate(result.responses):
            kind = result._kind(i)
            if kind == "value":
                send(f"{_VALUE_TAG}{line}")
            elif kind == "error":
                send(f"{_ERROR_TAG}{line}")
            elif kind == "persist":
                send(f"{_PERSIST_TAG}{line}")
            else:
                send(line)

    # ── Handlers ──────────────────────────────────────────────────────────────

    async def _contacts_handler(_ctx, out):
        persons = await sync_to_async(list)(
            Person.objects.filter(user=user).order_by("name")
        )
        if not persons:
            out("No contacts found.")
            return True
        out("Contacts: " + ", ".join([p.name for p in persons]))
        return True

    async def _help_handler(_ctx, out):
        # .help with args → detailed per-command help, or section listing
        args = resolved.args if resolved is not None else ()
        if args:
            cmd_key = " ".join(str(a) for a in args).strip().lower()
            command_help = find_help_command(cmd_key)
            if isinstance(command_help, tuple):
                _primary_name, lines = command_help
                out("\n".join(lines))
                await _boost_help(user)
                return True
            if isinstance(command_help, list):
                options = ", ".join(f".{name}" for name in command_help)
                out(f"Ambiguous command help: {options}.")
                await _boost_help(user)
                return True
            # Try section prefix lookup (e.g. .h g / .h ga / .h gath → gather section)
            section = find_help_section(cmd_key)
            if isinstance(section, list):
                options = ", ".join(section)
                out(
                    f"Ambiguous section: {options}. Try: .h gather, .h stats, .h tasks."
                )
            elif section is not None:
                _, section_lines = section
                out("\n".join(section_lines))
            else:
                out(f"No help found for '{cmd_key}'. Try .helpall to see all commands.")
            await _boost_help(user)
            return True
        # boost help regardless
        await _boost_help(user)
        if active_run is not None:
            result = await data_entry.show_help(user)
            out(
                "\n".join(
                    str(line or "")
                    for line in result.responses
                    if str(line or "").strip()
                )
            )
            return result.handled
        out(gateway_help_message())
        return True

    async def _helpall_handler(_ctx, out):
        await _boost_help(user)
        _emit_helpall_chunks(all_help_lines(), out)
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
        _emit_result(result, out)
        return result.handled

    async def _start_handler(_ctx, out):
        args = resolved.args if resolved is not None else ()
        name = " ".join(args).strip()
        # Gatherer prefix match → score bonus
        is_prefix_match = False
        if name:
            from core.gateway.data_entry import _definitions_by_prefix, _normalize_name

            exact = await sync_to_async(
                lambda: list(
                    __import__(
                        "core.models", fromlist=["DataEntryDefinition"]
                    ).DataEntryDefinition.objects.filter(
                        user=user, normalized_name=_normalize_name(name), active=True
                    )
                )
            )()
            is_prefix_match = len(exact) == 0  # resolved via prefix, not exact
        await _record_command_usage(
            user,
            resolved.token if resolved else "",
            resolved.via_alias if resolved else "",
            is_prefix_match,
        )
        result = await data_entry.start_run(
            user,
            name=name,
            service=service,
            channel_identifier=channel_identifier,
            sender_identifier=sender_identifier,
            help_level=help_level,
        )
        _emit_result(result, out)
        return result.handled

    async def _done_handler(_ctx, out):
        await _absorb_pending_feedback_outputs()
        result = await gateway_feedback.save_feedback(user)
        if not result.handled:
            result = await data_entry.finalize_run(user)
        _emit_result(result, out)
        return result.handled

    async def _feedback_handler(_ctx, out):
        result = await gateway_feedback.start_feedback(
            user,
            service=service,
            channel_identifier=channel_identifier,
            sender_identifier=sender_identifier,
            source_message=source_message,
            message_meta=message_meta,
            payload=payload,
        )
        _emit_result(result, out)
        return result.handled

    async def _run_handler(_ctx, out):
        result = await data_entry.run_active_adapter(user)
        _emit_result(result, out)
        return result.handled

    async def _pending_handler(_ctx, out):
        active = await data_entry.get_active_run(user)
        lines = await data_entry.drain_foreign_pending_outputs(
            user,
            current_run=active,
            include_current=active_feedback is not None,
        )
        if not lines:
            out("No queued gather output.")
            return True
        for line in lines:
            out(line)
        return True

    async def _output_handler(_ctx, out):
        args = resolved.args if resolved is not None else ()
        result = await data_entry.set_opencode_output_mode(user, list(args))
        _emit_result(result, out)
        return result.handled

    async def _approve_handler(_ctx, out):
        args = resolved.args if resolved is not None else ()
        mode = str(args[0] if args else "once").strip().lower() or "once"
        if mode not in {"once", "always"}:
            out("Usage: .approve [once|always]")
            return True
        result = await data_entry.reply_pending_permission(user, mode)
        _emit_result(result, out)
        return result.handled

    async def _reject_handler(_ctx, out):
        result = await data_entry.reply_pending_permission(user, "reject")
        _emit_result(result, out)
        return result.handled

    async def _cancel_handler(_ctx, out):
        result = await gateway_feedback.cancel_feedback(user)
        if not result.handled:
            result = await data_entry.cancel_run(user)
        _emit_result(result, out)
        return result.handled

    async def _stopall_handler(_ctx, out):
        args = resolved.args if resolved is not None else ()
        name = " ".join(args).strip()
        result = await data_entry.stop_all_runs(user, name=name)
        _emit_result(result, out)
        return result.handled

    async def _delete_handler(_ctx, out):
        args = resolved.args if resolved is not None else ()
        name = " ".join(args).strip()
        if not name:
            out(f"{_ERROR_TAG}Usage: .delete <name>")
            return True
        result = await data_entry.delete_definition(user, name=name)
        _emit_result(result, out)
        return result.handled

    async def _undo_handler(_ctx, out):
        result = await data_entry.undo_last_fragment(user)
        _emit_result(result, out)
        return result.handled

    async def _ai_handler(_ctx, out):
        args = tuple(
            item.lower() for item in (resolved.args if resolved is not None else ())
        )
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
        _emit_result(result, out)
        return result.handled

    async def _prompt_handler(_ctx, out):
        args = resolved.args if resolved is not None else ()
        if not args:
            active = await data_entry.get_active_run(user)
            if active is None:
                result = data_entry.DataEntryActionResult(
                    handled=True,
                    responses=["No active gather."],
                    response_kinds=["error"],
                )
            else:
                prompt_text = str(active.prompt_text or "").strip() or "(empty)"
                result = data_entry.DataEntryActionResult(
                    handled=True,
                    responses=[f"Prompt: {prompt_text}"],
                    response_kinds=["value"],
                )
        elif len(args) == 1 and str(args[0]).strip().lower() == "ai":
            result = await data_entry.improve_prompt_with_ai(user)
        else:
            result = await data_entry.set_prompt_text(user, " ".join(args).strip())
        _emit_result(result, out)
        return result.handled

    async def _set_handler(_ctx, out):
        args = resolved.args if resolved is not None else ()
        level_str = str(args[0]).strip() if args else ""
        result = await data_entry.set_session_level(user, level_str)
        _emit_result(result, out)
        return result.handled

    async def _show_handler(_ctx, out):
        result = await data_entry.show_composed_so_far(user)
        _emit_result(result, out)
        return result.handled

    async def _tag_handler(_ctx, out):
        args = resolved.args if resolved is not None else ()
        result = await data_entry.submit_tagged_entry(user, " ".join(args).strip())
        _emit_result(result, out)
        return result.handled

    async def _tags_handler(_ctx, out):
        result = await data_entry.list_tags(user)
        _emit_result(result, out)
        return result.handled

    async def _list_handler(_ctx, out):
        args = [
            str(item or "").strip().lower()
            for item in (resolved.args if resolved is not None else ())
            if str(item or "").strip()
        ]
        if args and args[0] in {"task", "tasks"}:
            handled = await handle_tasks_command(
                user,
                ".tasks list",
                out,
                service=service,
                channel_identifier=channel_identifier,
                sender_identifier=sender_identifier,
            )
            return handled
        if args and args[0] in {"gather", "gathers", "gatherer", "gatherers"}:
            result = await data_entry.list_definitions(user)
        elif args and args[0] in {"provider", "providers", "ai", "ais"}:
            result = await data_entry.list_ai_providers(user)
        elif args and args[0] in {"model", "models"}:
            result = await data_entry.list_provider_models(user)
        elif (
            active_run is not None
            and not args
            and str(resolved.via_alias or "").strip().lower() == "l"
        ):
            result = await data_entry.list_active_objects(user)
        else:
            result = await data_entry.list_definitions(user)
        _emit_result(result, out)
        return result.handled

    async def _provider_handler(_ctx, out):
        args = resolved.args if resolved is not None else ()
        normalized = [
            str(item or "").strip() for item in args if str(item or "").strip()
        ]
        selector = ""
        if normalized:
            first = normalized[0].lower()
            if "list".startswith(first):
                selector = ""
            elif "set".startswith(first):
                selector = " ".join(normalized[1:]).strip()
            else:
                selector = " ".join(normalized).strip()
        result = await data_entry.set_ai_provider(user, selector)
        _emit_result(result, out)
        return result.handled

    async def _model_handler(_ctx, out):
        args = resolved.args if resolved is not None else ()
        normalized = [
            str(item or "").strip() for item in args if str(item or "").strip()
        ]
        result = await data_entry.manage_provider_model(user, normalized)
        _emit_result(result, out)
        return result.handled

    async def _single_handler(_ctx, out):
        args = resolved.args if resolved is not None else ()
        mode_str = str(args[0]).strip().lower() if args else ""
        if mode_str == "on":
            enabled = True
        elif mode_str == "off":
            enabled = False
        else:
            # Toggle: check current state
            run = await data_entry.get_active_run(user)
            if run is None:
                out(
                    f"{_ERROR_TAG}{data_entry.inactive_feedback(attempted_command=True)}"
                )
                return True
            from core.gateway.data_entry import _is_session_log_single_mode

            enabled = not _is_session_log_single_mode(run)
        result = await data_entry.set_session_single_mode(user, enabled)
        _emit_result(result, out)
        return result.handled

    def _make_stat_handler(stat_name: str):
        async def _handler(_ctx, out):
            args = resolved.args if resolved is not None else ()
            if not args:
                out(f"Usage: .{stat_name} <gatherer> [hour|day|week]")
                return True
            parts = list(args)
            period = ""
            if parts and parts[-1].lower() in ("hour", "day", "week"):
                period = parts[-1].lower()
                parts = parts[:-1]
            name = " ".join(parts).strip()
            if not name:
                out(f"Usage: .{stat_name} <gatherer> [hour|day|week]")
                return True
            result = await data_entry.query_stats(user, name, stat_name, period)
            _emit_result(result, out)
            return result.handled

        return _handler

    _sum_handler = _make_stat_handler("sum")
    _avg_handler = _make_stat_handler("avg")
    _min_handler = _make_stat_handler("min")
    _max_handler = _make_stat_handler("max")

    async def _convert_handler(_ctx, out):
        args = list(resolved.args if resolved is not None else ())
        if len(args) < 2:
            out("Usage: .convert <name> <new_type> [--level <n>] [--single]")
            return True
        # Parse positional args (stop at first --flag), then parse flags.
        positional: list[str] = []
        flags: list[str] = []
        in_flags = False
        for a in args:
            s = str(a)
            if s.startswith("--"):
                in_flags = True
            if in_flags:
                flags.append(s)
            else:
                positional.append(s)
        if len(positional) < 2:
            out("Usage: .convert <name> <new_type> [--level <n>] [--single]")
            return True
        new_type = positional[-1]
        name = " ".join(positional[:-1]).strip()
        default_level = 0.0
        single_mode = "--single" in flags
        i = 0
        while i < len(flags):
            if flags[i] == "--level" and i + 1 < len(flags):
                try:
                    default_level = float(flags[i + 1])
                except (ValueError, TypeError):
                    pass
                i += 2
            else:
                i += 1
        result = await data_entry.convert_definition_type(
            user,
            name=name,
            new_type=new_type,
            default_level=default_level,
            single_mode=single_mode,
        )
        _emit_result(result, out)
        return result.handled

    # ── Unresolved command path ────────────────────────────────────────────────
    if resolved is None:
        if has_prefix:
            ambiguous = ambiguous_command_candidates(text)
            if ambiguous:
                p = text[0]
                options = ", ".join(f"{p}{name}" for name in ambiguous)
                _emit(f"Ambiguous command: {options}.")
                await _flush_elitist()
                return True
        suggestion = suggest_command(text) if has_prefix else None
        if suggestion is not None:
            primary, matched = suggestion
            alias_note = ""
            if matched != primary:
                alias_note = f" ({text[0]}{matched})"
            _emit(f"Did you mean: {text[0]}{primary}{alias_note}?")
            await _flush_elitist()
            return True
        if active_run is not None:
            if active_feedback is not None:
                await _absorb_pending_feedback_outputs()
                result = await gateway_feedback.append_feedback(user, text)
                _emit_result(result)
                await _flush_elitist()
                return result.handled
            result = await data_entry.append_fragment(
                user,
                text=text,
                service=service,
                channel_identifier=channel_identifier,
                sender_identifier=sender_identifier,
                source_message=source_message,
                message_meta=message_meta,
            )
            _emit_result(result)
            await _flush_elitist()
            return result.handled
        if active_feedback is not None:
            await _absorb_pending_feedback_outputs()
            result = await gateway_feedback.append_feedback(user, text)
            _emit_result(result)
            await _flush_elitist()
            return result.handled
        _emit(
            f"{_ERROR_TAG}{data_entry.inactive_feedback(attempted_command=has_prefix)}"
        )
        await _flush_elitist()
        return True

    # ── Resolved command path ─────────────────────────────────────────────────
    canonical_text = _rebuild_primary_command(resolved)

    # Score all resolved commands (except help which handles its own boost)
    if resolved.spec.name not in ("help", "helpall"):
        await _record_command_usage(
            user,
            resolved.token,
            resolved.via_alias,
            is_prefix=False,  # command-level scoring; name-prefix handled in _start_handler
        )

    handler_map = {
        "contacts": _contacts_handler,
        "help": _help_handler,
        "helpall": _helpall_handler,
        "whoami": _whoami_handler,
        "tasks": _tasks_handler,
        "create": _create_handler,
        "start": _start_handler,
        "feedback": _feedback_handler,
        "run": _run_handler,
        "output": _output_handler,
        "pending": _pending_handler,
        "approve": _approve_handler,
        "reject": _reject_handler,
        "done": _done_handler,
        "cancel": _cancel_handler,
        "stopall": _stopall_handler,
        "delete": _delete_handler,
        "undo": _undo_handler,
        "ai": _ai_handler,
        "prompt": _prompt_handler,
        "show": _show_handler,
        "tag": _tag_handler,
        "tags": _tags_handler,
        "set": _set_handler,
        "list": _list_handler,
        "provider": _provider_handler,
        "model": _model_handler,
        "single": _single_handler,
        "convert": _convert_handler,
        "sum": _sum_handler,
        "avg": _avg_handler,
        "min": _min_handler,
        "max": _max_handler,
    }
    routes = [
        GatewayCommandRoute(
            name=spec.name,
            scope_key=str(spec.scope_key or f"gateway.{spec.name}"),
            matcher=lambda value, command_name=spec.name: (
                _resolved_name(value) == command_name
            ),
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
        emit=_emit,
    )
    await _flush_elitist()
    return handled
