from __future__ import annotations

from dataclasses import dataclass
import difflib


COMMAND_PREFIXES = (".", "!")


@dataclass(frozen=True, slots=True)
class CommandArgument:
    name: str
    required: bool = False
    variadic: bool = False
    help_text: str = ""


@dataclass(frozen=True, slots=True)
class CommandDefinition:
    name: str
    aliases: tuple[str, ...] = ()
    min_args: int = 0
    max_args: int | None = 0
    summary: str = ""
    usage: str = ""
    transport_neutral: bool = True
    arguments: tuple[CommandArgument, ...] = ()
    category: str = "general"
    scope_key: str = ""


@dataclass(frozen=True, slots=True)
class CommandResolution:
    spec: CommandDefinition
    prefix: str
    token: str
    args: tuple[str, ...]
    via_alias: str = ""


BUILTIN_COMMAND_DEFINITIONS: tuple[CommandDefinition, ...] = (
    CommandDefinition(
        name="contacts",
        summary="List contacts",
        usage=".contacts",
        scope_key="gateway.contacts",
    ),
    CommandDefinition(
        name="help",
        summary="Show help",
        usage=".help",
        scope_key="gateway.help",
    ),
    CommandDefinition(
        name="whoami",
        summary="Show current user",
        usage=".whoami",
        scope_key="gateway.whoami",
    ),
    CommandDefinition(
        name="tasks",
        aliases=("l", "list"),
        min_args=0,
        max_args=None,
        summary="List or manage tasks",
        usage=".tasks list [status] [limit]",
        category="tasks",
        scope_key="gateway.tasks",
        arguments=(
            CommandArgument("subcommand", required=False, help_text="Task action"),
            CommandArgument("args", required=False, variadic=True, help_text="Task arguments"),
        ),
    ),
    CommandDefinition(
        name="create",
        min_args=2,
        max_args=None,
        summary="Create a gatherer",
        usage=".create <name> <type> [schedule]",
        category="data_entry",
        scope_key="gateway.data_entry.create",
        arguments=(
            CommandArgument("name", required=True, help_text="Gatherer name"),
            CommandArgument("type", required=True, help_text="Entry type"),
            CommandArgument("schedule", required=False, variadic=True, help_text="Schedule expression"),
        ),
    ),
    CommandDefinition(
        name="start",
        aliases=("resume",),
        min_args=1,
        max_args=None,
        summary="Start or resume a gather",
        usage=".start <name>",
        category="data_entry",
        scope_key="gateway.data_entry.start",
        arguments=(CommandArgument("name", required=True, variadic=True, help_text="Gatherer name"),),
    ),
    CommandDefinition(
        name="done",
        aliases=("finish", "end", "submit"),
        summary="Finish the active gather",
        usage=".done",
        category="data_entry",
        scope_key="gateway.data_entry.done",
    ),
    CommandDefinition(
        name="pd",
        aliases=("persistdone", "persistentdone"),
        summary="Save the current entry and end the persistent run",
        usage=".pd",
        category="data_entry",
        scope_key="gateway.data_entry.pd",
    ),
    CommandDefinition(
        name="cancel",
        aliases=("abort", "stop", "exit", "close"),
        summary="Cancel the active gather",
        usage=".cancel",
        category="data_entry",
        scope_key="gateway.data_entry.cancel",
    ),
    CommandDefinition(
        name="stopall",
        aliases=("dismiss", "skip", "clear"),
        min_args=0,
        max_args=None,
        summary="Exit the active gather, dismiss queued future prompts, and pause the gatherer",
        usage=".stopall [name]",
        category="data_entry",
        scope_key="gateway.data_entry.stopall",
        arguments=(CommandArgument("name", required=False, variadic=True, help_text="Optional gatherer name"),),
    ),
    CommandDefinition(
        name="delete",
        aliases=("destroy", "purge"),
        min_args=1,
        max_args=None,
        summary="Delete a gatherer and its captured history",
        usage=".delete <name>",
        category="data_entry",
        scope_key="gateway.data_entry.delete",
        arguments=(CommandArgument("name", required=True, variadic=True, help_text="Gatherer name"),),
    ),
    CommandDefinition(
        name="undo",
        aliases=("delete", "erase", "remove"),
        summary="Undo the previous fragment or the latest saved capture",
        usage=".undo",
        category="data_entry",
        scope_key="gateway.data_entry.undo",
    ),
    CommandDefinition(
        name="ai",
        min_args=0,
        max_args=1,
        summary="Preview AI output or toggle AI on submit",
        usage=".ai [on|off]",
        category="data_entry",
        scope_key="gateway.data_entry.ai",
        arguments=(CommandArgument("mode", required=False, help_text="Optional on/off"),),
    ),
    CommandDefinition(
        name="prompt",
        min_args=0,
        max_args=None,
        summary="View or update the active prompt",
        usage=".prompt [text|ai]",
        category="data_entry",
        scope_key="gateway.data_entry.prompt",
        arguments=(CommandArgument("text", required=False, variadic=True, help_text="Prompt text or ai"),),
    ),
)


def command_definitions(*, category: str | None = None) -> tuple[CommandDefinition, ...]:
    rows = BUILTIN_COMMAND_DEFINITIONS
    if not category:
        return rows
    return tuple(row for row in rows if row.category == category)


def _normalize_command_text(value: str) -> tuple[str, str, list[str]]:
    text = str(value or "").strip()
    if not text or text[0] not in COMMAND_PREFIXES:
        return "", "", []
    parts = text[1:].strip().split()
    if not parts:
        return text[0], "", []
    return text[0], str(parts[0] or "").strip().lower(), list(parts[1:])


def arg_count_matches(spec: CommandDefinition, arg_count: int) -> bool:
    if arg_count < int(spec.min_args or 0):
        return False
    if spec.max_args is None:
        return True
    return arg_count <= int(spec.max_args or 0)


def resolve_command(
    value: str,
    *,
    definitions: tuple[CommandDefinition, ...] | None = None,
) -> CommandResolution | None:
    prefix, token, args = _normalize_command_text(value)
    if not prefix or not token:
        return None
    definitions = definitions or BUILTIN_COMMAND_DEFINITIONS
    arg_count = len(args)
    exact_primary = next(
        (
            spec
            for spec in definitions
            if spec.name == token and arg_count_matches(spec, arg_count)
        ),
        None,
    )
    if exact_primary is not None:
        return CommandResolution(exact_primary, prefix, token, tuple(args))

    exact_alias = next(
        (
            (spec, alias)
            for spec in definitions
            for alias in spec.aliases
            if alias == token and arg_count_matches(spec, arg_count)
        ),
        None,
    )
    if exact_alias is not None:
        spec, alias = exact_alias
        return CommandResolution(spec, prefix, token, tuple(args), via_alias=alias)

    candidates: list[tuple[CommandDefinition, str]] = []
    for spec in definitions:
        if not arg_count_matches(spec, arg_count):
            continue
        if spec.name.startswith(token):
            candidates.append((spec, spec.name))
        for alias in spec.aliases:
            if alias.startswith(token):
                candidates.append((spec, alias))
    deduped: dict[str, tuple[CommandDefinition, str]] = {}
    for spec, alias in candidates:
        deduped.setdefault(spec.name, (spec, alias))
    if len(deduped) == 1:
        spec, alias = next(iter(deduped.values()))
        return CommandResolution(
            spec,
            prefix,
            token,
            tuple(args),
            via_alias="" if alias == spec.name else alias,
        )
    return None


def ambiguous_command_candidates(
    value: str,
    *,
    definitions: tuple[CommandDefinition, ...] | None = None,
) -> list[str] | None:
    """Return sorted list of primary command names when token prefix-matches multiple commands.

    Returns None if the token exactly matches a name/alias (not ambiguous), matches
    exactly one command (not ambiguous), or matches nothing.
    """
    prefix, token, args = _normalize_command_text(value)
    if not prefix or not token:
        return None
    definitions = definitions or BUILTIN_COMMAND_DEFINITIONS
    arg_count = len(args)
    # Exact name or alias match → resolve_command will handle it, not ambiguous
    for spec in definitions:
        if spec.name == token and arg_count_matches(spec, arg_count):
            return None
        for alias in spec.aliases:
            if alias == token and arg_count_matches(spec, arg_count):
                return None
    # Collect all commands whose name or alias starts with the token
    deduped: dict[str, None] = {}
    for spec in definitions:
        if not arg_count_matches(spec, arg_count):
            continue
        if spec.name.startswith(token):
            deduped[spec.name] = None
        for alias in spec.aliases:
            if alias.startswith(token):
                deduped[spec.name] = None
    if len(deduped) > 1:
        return sorted(deduped.keys())
    return None


def suggest_command(
    value: str,
    *,
    definitions: tuple[CommandDefinition, ...] | None = None,
) -> tuple[str, str] | None:
    prefix, token, args = _normalize_command_text(value)
    if not prefix or not token:
        return None
    definitions = definitions or BUILTIN_COMMAND_DEFINITIONS
    arg_count = len(args)
    candidates: list[tuple[str, str]] = []
    for spec in definitions:
        if not arg_count_matches(spec, arg_count):
            continue
        candidates.append((spec.name, spec.name))
        for alias in spec.aliases:
            candidates.append((alias, spec.name))
    names = [name for name, _primary in candidates]
    close = difflib.get_close_matches(token, names, n=1, cutoff=0.7)
    if not close:
        return None
    matched = close[0]
    primary = next((primary for name, primary in candidates if name == matched), "")
    if not primary:
        return None
    return primary, matched


def serialize_command_definitions(*, category: str | None = None) -> list[dict]:
    rows = []
    for spec in command_definitions(category=category):
        rows.append(
            {
                "name": spec.name,
                "aliases": list(spec.aliases),
                "summary": spec.summary,
                "usage": spec.usage,
                "category": spec.category,
                "scope_key": spec.scope_key,
                "transport_neutral": bool(spec.transport_neutral),
                "arguments": [
                    {
                        "name": argument.name,
                        "required": bool(argument.required),
                        "variadic": bool(argument.variadic),
                        "help_text": argument.help_text,
                    }
                    for argument in spec.arguments
                ],
            }
        )
    return rows


def help_lines_from_definitions() -> list[str]:
    lines = [
        "Gateway commands:",
        "  .contacts — list contacts",
        "  .whoami — show current user",
        "  .help — show this help",
        "Gatherer commands:",
        "  .create <name> <type> [schedule] — create a gatherer",
        "  .start <name> — start or resume a gather",
        "  .done — finish the active gather",
        "  .cancel — cancel the active gather",
        "  .stopall [name] — exit current capture, dismiss queued future prompts, and pause the gatherer",
        "  .delete <name> — delete a gatherer and its captured history",
        "  .undo — remove the previous fragment from the active gather, or the latest saved capture",
        "  .ai [on|off] — preview or configure AI for the active gather",
        "  .prompt [text|ai] — view or update the active prompt",
        "Task commands:",
        "  .l — shortcut for open task list",
        "  .tasks list [status] [limit] — list tasks",
        "  .tasks add <project> :: <title> — create task in project",
        "  .tasks show #<ref> — show task details",
        "  .tasks complete #<ref> — mark task complete",
        "  .tasks undo #<ref> — remove task",
        "Commands can be shortened when unambiguous.",
    ]
    return lines
