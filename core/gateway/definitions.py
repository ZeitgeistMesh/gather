from __future__ import annotations

from dataclasses import dataclass
import difflib


COMMAND_PREFIXES = (".", "!")

# Commands that are never blocked by ambiguity detection.
DISAMBIGUATION_EXEMPT = frozenset({"helpall"})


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
        min_args=0,
        max_args=None,
        summary="Show help",
        usage=".help [command]",
        scope_key="gateway.help",
        arguments=(
            CommandArgument(
                "command",
                required=False,
                variadic=True,
                help_text="Command name for detailed help",
            ),
        ),
    ),
    CommandDefinition(
        name="whoami",
        summary="Show current user",
        usage=".whoami",
        scope_key="gateway.whoami",
    ),
    CommandDefinition(
        name="tasks",
        aliases=("lt", "t"),
        min_args=0,
        max_args=None,
        summary="List or manage tasks",
        usage=".tasks list [status] [limit]",
        category="tasks",
        scope_key="gateway.tasks",
        arguments=(
            CommandArgument("subcommand", required=False, help_text="Task action"),
            CommandArgument(
                "args", required=False, variadic=True, help_text="Task arguments"
            ),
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
            CommandArgument(
                "schedule",
                required=False,
                variadic=True,
                help_text="Schedule expression",
            ),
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
        arguments=(
            CommandArgument(
                "name", required=True, variadic=True, help_text="Gatherer name"
            ),
        ),
    ),
    CommandDefinition(
        name="run",
        aliases=("go",),
        summary="Run the active adaptor-backed gather now",
        usage=".run",
        category="data_entry",
        scope_key="gateway.data_entry.run",
    ),
    CommandDefinition(
        name="output",
        min_args=0,
        max_args=None,
        summary="Set XMPP OpenCode output verbosity for the active gather",
        usage=".output [short|xshort|normal|all] [flags]",
        category="data_entry",
        scope_key="gateway.data_entry.output",
        arguments=(
            CommandArgument(
                "mode",
                required=False,
                help_text="short, xshort, normal, all, or flag assignments",
            ),
            CommandArgument(
                "flags",
                required=False,
                variadic=True,
                help_text="thinking=off tools=off toolchain=off stream=on truncate=3",
            ),
        ),
    ),
    CommandDefinition(
        name="pending",
        aliases=("next", "inbox"),
        summary="Show and clear queued outputs from other gathers",
        usage=".pending",
        category="data_entry",
        scope_key="gateway.data_entry.pending",
    ),
    CommandDefinition(
        name="approve",
        aliases=("allow",),
        min_args=0,
        max_args=1,
        summary="Approve the active OpenCode permission request",
        usage=".approve [once|always]",
        category="data_entry",
        scope_key="gateway.data_entry.approve",
    ),
    CommandDefinition(
        name="reject",
        aliases=("deny",),
        summary="Reject the active OpenCode permission request",
        usage=".reject",
        category="data_entry",
        scope_key="gateway.data_entry.reject",
    ),
    CommandDefinition(
        name="feedback",
        aliases=("f", "fb", "report"),
        summary="Enter context-aware feedback mode",
        usage=".f",
        category="data_entry",
        scope_key="gateway.data_entry.feedback",
    ),
    CommandDefinition(
        name="done",
        aliases=("save", "finish", "end", "submit"),
        summary="Save the active feedback draft or finish the current gather",
        usage=".save",
        category="data_entry",
        scope_key="gateway.data_entry.done",
    ),
    CommandDefinition(
        name="cancel",
        aliases=("abort", "stop", "exit", "close"),
        summary="Discard active feedback mode or cancel the active gather",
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
        arguments=(
            CommandArgument(
                "name",
                required=False,
                variadic=True,
                help_text="Optional gatherer name",
            ),
        ),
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
        arguments=(
            CommandArgument(
                "name", required=True, variadic=True, help_text="Gatherer name"
            ),
        ),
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
        arguments=(
            CommandArgument("mode", required=False, help_text="Optional on/off"),
        ),
    ),
    CommandDefinition(
        name="prompt",
        min_args=0,
        max_args=None,
        summary="View or update the active prompt",
        usage=".prompt [text|ai]",
        category="data_entry",
        scope_key="gateway.data_entry.prompt",
        arguments=(
            CommandArgument(
                "text", required=False, variadic=True, help_text="Prompt text or ai"
            ),
        ),
    ),
    CommandDefinition(
        name="show",
        aliases=("draft", "sofar", "written"),
        summary="Show what has been captured so far in the active gather",
        usage=".show",
        category="data_entry",
        scope_key="gateway.data_entry.show",
    ),
    CommandDefinition(
        name="tag",
        aliases=(),
        min_args=1,
        max_args=None,
        summary="Submit a previously tagged data record to the active live OpenCode gather",
        usage=".tag <name>",
        category="data_entry",
        scope_key="gateway.data_entry.tag",
        arguments=(
            CommandArgument(
                "name",
                required=True,
                variadic=True,
                help_text="tagged data name",
            ),
        ),
    ),
    CommandDefinition(
        name="tags",
        aliases=(),
        min_args=0,
        max_args=0,
        summary="List saved tagged data records",
        usage=".tags",
        category="data_entry",
        scope_key="gateway.data_entry.tags",
    ),
    CommandDefinition(
        name="set",
        min_args=1,
        max_args=1,
        summary="Set the level for the active session log",
        usage=".set <value>",
        category="data_entry",
        scope_key="gateway.data_entry.set",
        arguments=(
            CommandArgument("value", required=True, help_text="Numeric level value"),
        ),
    ),
    CommandDefinition(
        name="list",
        aliases=("l", "ls", "gatherers", "lg", "gather", "gathers"),
        max_args=None,
        summary="List gatherers",
        usage=".list",
        category="data_entry",
        scope_key="gateway.data_entry.list",
        arguments=(
            CommandArgument(
                "target",
                required=False,
                variadic=True,
                help_text="objects, gather, tasks, providers, or models",
            ),
        ),
    ),
    CommandDefinition(
        name="provider",
        aliases=("providers",),
        min_args=0,
        max_args=None,
        summary="List or set the active AI provider",
        usage=".providers [list|set <number>]",
        category="data_entry",
        scope_key="gateway.data_entry.provider",
        arguments=(
            CommandArgument(
                "selector",
                required=False,
                variadic=True,
                help_text="list or set <number>",
            ),
        ),
    ),
    CommandDefinition(
        name="model",
        aliases=("models",),
        min_args=0,
        max_args=None,
        summary="List or manage saved models for the current provider",
        usage=".models [list|ls|l|fetch|set <number>|add <name> [provider_model]|del <number>]",
        category="data_entry",
        scope_key="gateway.data_entry.model",
        arguments=(
            CommandArgument(
                "selector",
                required=False,
                variadic=True,
                help_text="list, fetch, set, add, or del",
            ),
        ),
    ),
    CommandDefinition(
        name="single",
        min_args=0,
        max_args=1,
        summary="Toggle single-entry mode for the active session log",
        usage=".single [on|off]",
        category="data_entry",
        scope_key="gateway.data_entry.single",
        arguments=(CommandArgument("mode", required=False, help_text="on or off"),),
    ),
    CommandDefinition(
        name="helpall",
        aliases=("ha",),
        summary="Show the complete command manual",
        usage=".helpall",
        scope_key="gateway.helpall",
    ),
    CommandDefinition(
        name="convert",
        min_args=2,
        max_args=None,
        summary="Convert a gatherer to a different type and migrate its data",
        usage=".convert <name> <new_type> [--level <n>] [--single]",
        category="data_entry",
        scope_key="gateway.data_entry.convert",
        arguments=(
            CommandArgument(
                "name", required=True, help_text="Gatherer name (prefix OK)"
            ),
            CommandArgument("new_type", required=True, help_text="Target type"),
            CommandArgument(
                "options",
                required=False,
                variadic=True,
                help_text="--level <n> --single",
            ),
        ),
    ),
    CommandDefinition(
        name="sum",
        min_args=0,
        max_args=None,
        summary="Sum of all values in a gatherer",
        usage=".sum <gatherer> [hour|day|week]",
        category="data_entry",
        scope_key="gateway.data_entry.sum",
        arguments=(
            CommandArgument(
                "gatherer",
                required=True,
                variadic=True,
                help_text="Gatherer name (prefix OK), optional period",
            ),
        ),
    ),
    CommandDefinition(
        name="avg",
        min_args=0,
        max_args=None,
        summary="Average of all values in a gatherer",
        usage=".avg <gatherer> [hour|day|week]",
        category="data_entry",
        scope_key="gateway.data_entry.avg",
        arguments=(
            CommandArgument(
                "gatherer",
                required=True,
                variadic=True,
                help_text="Gatherer name (prefix OK), optional period",
            ),
        ),
    ),
    CommandDefinition(
        name="min",
        min_args=0,
        max_args=None,
        summary="Minimum value in a gatherer",
        usage=".min <gatherer> [hour|day|week]",
        category="data_entry",
        scope_key="gateway.data_entry.min",
        arguments=(
            CommandArgument(
                "gatherer",
                required=True,
                variadic=True,
                help_text="Gatherer name (prefix OK), optional period",
            ),
        ),
    ),
    CommandDefinition(
        name="max",
        min_args=0,
        max_args=None,
        summary="Maximum value in a gatherer",
        usage=".max <gatherer> [hour|day|week]",
        category="data_entry",
        scope_key="gateway.data_entry.max",
        arguments=(
            CommandArgument(
                "gatherer",
                required=True,
                variadic=True,
                help_text="Gatherer name (prefix OK), optional period",
            ),
        ),
    ),
)


def command_definitions(
    *, category: str | None = None
) -> tuple[CommandDefinition, ...]:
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
    # If all candidates except one are disambiguation-exempt, resolve to the non-exempt one.
    if len(deduped) > 1:
        non_exempt_names = {
            name for name in deduped if name not in DISAMBIGUATION_EXEMPT
        }
        if len(non_exempt_names) == 1:
            spec_name = next(iter(non_exempt_names))
            spec, alias = deduped[spec_name]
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
        candidates_list = sorted(deduped.keys())
        # Remove exempt commands from the ambiguity set — they always resolve on their own.
        non_exempt = [n for n in candidates_list if n not in DISAMBIGUATION_EXEMPT]
        if len(non_exempt) <= 1:
            return None
        return non_exempt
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


def _generated_help_lines_for_definition(spec: CommandDefinition) -> list[str]:
    lines = [f"Usage: {spec.usage}"]
    if spec.aliases:
        label = "Alias" if len(spec.aliases) == 1 else "Aliases"
        lines.append(f"{label}: " + ", ".join(f".{alias}" for alias in spec.aliases))
    if spec.summary:
        lines.extend(["", str(spec.summary or "").strip().rstrip(".") + "."])
    if spec.arguments:
        lines.extend(["", "Arguments:"])
        for argument in spec.arguments:
            name = str(argument.name or "").strip() or "arg"
            requirement = "required" if argument.required else "optional"
            if argument.variadic:
                requirement += ", variadic"
            help_text = str(argument.help_text or "").strip()
            line = f"  {name} — {requirement}"
            if help_text:
                line += f"; {help_text}"
            lines.append(line)
    return lines


def find_help_command(
    command_name: str,
) -> tuple[str, list[str]] | list[str] | None:
    """Resolve a help target from a primary name, alias, or unique prefix.

    Returns:
        (primary_name, lines) — exactly one command matched
        list[str]             — multiple commands matched (ambiguous)
        None                  — no command matched
    """
    key = str(command_name or "").strip().lower()
    if not key:
        return None

    spec_by_name = {spec.name: spec for spec in BUILTIN_COMMAND_DEFINITIONS}
    if key in spec_by_name:
        spec = spec_by_name[key]
        return key, list(
            COMMAND_HELP_PAGES.get(key) or _generated_help_lines_for_definition(spec)
        )

    for spec in BUILTIN_COMMAND_DEFINITIONS:
        if key in spec.aliases:
            return spec.name, list(
                COMMAND_HELP_PAGES.get(spec.name)
                or _generated_help_lines_for_definition(spec)
            )

    candidates: dict[str, CommandDefinition] = {}
    for spec in BUILTIN_COMMAND_DEFINITIONS:
        if spec.name.startswith(key):
            candidates.setdefault(spec.name, spec)
        for alias in spec.aliases:
            if alias.startswith(key):
                candidates.setdefault(spec.name, spec)

    if not candidates:
        return None
    if len(candidates) == 1:
        primary_name, spec = next(iter(candidates.items()))
        return primary_name, list(
            COMMAND_HELP_PAGES.get(primary_name)
            or _generated_help_lines_for_definition(spec)
        )

    names = sorted(candidates)
    non_exempt = [name for name in names if name not in DISAMBIGUATION_EXEMPT]
    if len(non_exempt) == 1:
        primary_name = non_exempt[0]
        spec = candidates[primary_name]
        return primary_name, list(
            COMMAND_HELP_PAGES.get(primary_name)
            or _generated_help_lines_for_definition(spec)
        )
    return non_exempt


COMMAND_HELP_PAGES: dict[str, list[str]] = {
    "help": [
        "Usage: .help [command|section]",
        "",
        ".help              — context-aware help (or gateway overview if no gather is active)",
        ".help <command>    — detailed guide for a specific command",
        ".help <section>    — list commands in a section (gather, stats, tasks)",
        ".helpall (.ha)     — the complete manual",
        "",
        "Commands can be shortened as long as they are unambiguous.",
        "  .sta → .start    .ca → .cancel    .cr → .create",
        "  .s → ambiguous (start/stopall/set/single/sum) — type more",
        "  .m → ambiguous (min/max) — type more",
        "",
        "Name completion works too: .start pus → finds 'pushups' if unique.",
        "Ambiguous names: .start run → Ambiguous: morning run, evening run.",
    ],
    "helpall": [
        "Usage: .helpall",
        "Alias: .ha",
        "",
        "Prints the complete manual for every command.",
        "Exempt from disambiguation — .ha always resolves to .helpall.",
    ],
    "create": [
        "Usage: .create <name> <type> [schedule]",
        "",
        "Creates a new gatherer. Name can be multiple words.",
        "",
        "Types:",
        "  text, text_ai       — free text, open until .done",
        "  string              — one message = one capture, saves immediately",
        "  bullet, bullets     — one bullet per message, .done to save",
        "  int, integer        — one whole number, saves immediately",
        "  float               — one decimal number, saves immediately",
        "  boolean, bool       — yes/no, saves immediately",
        "  session_log         — multi-reading log with adjustable levels",
        "",
        "Schedule (optional):",
        "  every <n> <unit>    — e.g. every 1 day, every 4 hours",
        "  daily@HH:MM         — fires at a fixed time each day",
        "",
        "Examples:",
        "  .create pushups int",
        "  .create heart rate session every 1 day",
        "  .create walk boolean daily@09:00",
        "  .create mood int every 4 hours",
    ],
    "start": [
        "Usage: .start <name>",
        "Alias: .resume",
        "",
        "Starts or resumes a gatherer. Prefix matching: .start pus finds 'pushups'.",
        "If multiple gatherers match, you are asked to be more specific.",
        "",
        "Both the command and the name can be shortened:",
        "  .sta pus → .start pushups",
        "",
        "If the gatherer has scheduled runs queued, the next one is activated.",
        "Otherwise a new ad-hoc run is started.",
    ],
    "done": [
        "Usage: .done",
        "Aliases: .finish, .end, .submit",
        "",
        "Saves the active gather and closes it.",
        "For session logs: saves all levels and readings entered so far.",
        "For text gathers: saves everything typed since .start.",
        "",
        "If AI is enabled (.ai on), text is processed before saving.",
        "If persist mode is active, the gather restarts automatically.",
    ],
    "cancel": [
        "Usage: .cancel",
        "Aliases: .abort, .stop, .exit, .close",
        "",
        "Cancels the active gather without saving anything.",
        "Persist chains end. Scheduled future runs are unaffected.",
        "",
        "Use .undo to remove only the last fragment (not the whole gather).",
        "Use .stopall to also dismiss all queued scheduled runs.",
    ],
    "stopall": [
        "Usage: .stopall [name]",
        "Aliases: .dismiss, .skip, .clear",
        "",
        "Cancels the current gather, dismisses all scheduled future prompts,",
        "and pauses the gatherer (new prompts will not queue).",
        "",
        "With a name: targets that specific gatherer even if it is not active.",
        "Re-enable from the web settings page.",
        "",
        "Use this to silence a gatherer for a while without deleting it.",
    ],
    "undo": [
        "Usage: .undo",
        "Aliases: .erase, .remove",
        "",
        "Inside an active gather: removes the most recent fragment.",
        "No active gather: removes the most recently completed entry entirely.",
        "",
        "For session logs: removes the last number entered (reading or level).",
        "For single-mode session logs: since each entry auto-saves, .undo",
        "removes the last saved entry.",
    ],
    "single": [
        "Usage: .single on | .single off",
        "",
        "Switches a session log gather between two input modes.",
        "",
        "Standard mode (default):",
        "  1. Send a number → sets the level",
        "  2. Send more numbers → readings at that level",
        "  3. .set <value> to change level mid-session",
        "  4. .done to save everything",
        "",
        "Single mode (.single on):",
        "  Each number → one reading, saved immediately",
        "  No level-setting step — defaults to level 0",
        "  .set <value> changes the level for future readings",
        "  Works naturally with persist: each entry = one number",
        "",
        "Set as default on a definition with .convert <name> session_log --single",
        "or from the web gatherer settings.",
    ],
    "set": [
        "Usage: .set <value>",
        "",
        "Only available inside a session log gather.",
        "Sets the current level. Subsequent readings attach to this level.",
        "",
        "In standard mode: changes level mid-session.",
        "In single mode: sets the level for all future single readings.",
        "",
        "Level can be any number:",
        "  .set 170    .set 80    .set 2.5",
    ],
    "convert": [
        "Usage: .convert <name> <new_type> [options]",
        "",
        "Converts a gatherer's type and migrates existing entries.",
        "",
        "Supported migrations:",
        "  integer/float → session_log",
        "    Each saved value becomes a reading at the default level.",
        "    Options: --level <n>  (default level, default 0)",
        "             --single     (enable single mode on definition)",
        "",
        "  session_log → integer/float",
        "    Each session's readings are averaged into one value.",
        "",
        "  boolean → integer/float/session_log",
        "    True → 1, False → 0",
        "",
        "Two ways to migrate integer → session_log:",
        "",
        "Way 1 — Single mode (simple daily counters):",
        "  .convert pushups session_log --single",
        "  Each historical count → reading at level 0.",
        "  New entries: send one number, saves immediately.",
        "  Best for: step counts, rep counts, simple daily numbers.",
        "",
        "Way 2 — Grouped mode (multi-set workouts):",
        "  .convert pushups session_log --level 0",
        "  Each historical count → reading at level 0.",
        "  New entries: send level first, then multiple readings.",
        "  Best for: sets at different weights, multi-level logging.",
        "",
        "Examples:",
        "  .convert pushups session_log --single",
        "  .convert heart session_log --level 0",
        "  .convert heart integer",
    ],
    "delete": [
        "Usage: .delete <name>",
        "Aliases: .destroy, .purge",
        "",
        "Deletes a gatherer and ALL its captured history. Cannot be undone.",
        "Name supports prefix matching.",
        "",
        "To pause (keep data): use .stopall instead.",
    ],
    "ai": [
        "Usage: .ai | .ai on | .ai off",
        "",
        ".ai      — preview AI output for the current gather (without saving)",
        ".ai on   — enable AI processing on .done",
        ".ai off  — disable AI processing",
        "",
        "AI is not available for: integer, float, boolean, session_log.",
    ],
    "prompt": [
        "Usage: .prompt | .prompt <text> | .prompt ai",
        "",
        ".prompt         — show the current prompt",
        ".prompt <text>  — set a custom prompt to guide AI",
        ".prompt ai      — let AI suggest an improved prompt",
        "",
        "Leave blank for natural AI behaviour.",
    ],
    "list": [
        "Usage: .list",
        "Aliases: .ls, .gatherers",
        "",
        "Lists all active gatherers with their type and schedule.",
    ],
    "sum": [
        "Usage: .sum <gatherer> [hour|day|week]",
        "",
        "Returns the total of all recorded values.",
        "Period restricts to the current calendar hour, day, or week (not rolling).",
        "",
        "  .sum pushups week",
        "  → pushups sum: 217  (total of 7 values, this week)",
        "",
        "  .sum weight day",
        "  → weight sum: 4.2  (total of 3 values, today)",
        "",
        "Works for: int, float, session log.",
        "For session logs: totals all individual readings across all groups.",
        "Gatherer name supports prefix matching.",
    ],
    "avg": [
        "Usage: .avg <gatherer> [hour|day|week]",
        "",
        "Returns the mean of all recorded values.",
        "Period restricts to the current calendar hour, day, or week (not rolling).",
        "",
        "  .avg pushups week",
        "  → pushups avg: 31  (mean of 7 values, this week)",
        "",
        "  .avg weight",
        "  → weight avg: 74.2  (mean of 42 values)",
        "",
        "Works for: int, float, session log.",
        "For session logs: averages all individual readings across all groups.",
        "Gatherer name supports prefix matching.",
    ],
    "min": [
        "Usage: .min <gatherer> [hour|day|week]",
        "",
        "Returns the lowest recorded value.",
        "Period restricts to the current calendar hour, day, or week (not rolling).",
        "",
        "  .min pushups day",
        "  → pushups min: 30  (lowest of 3 values, today)",
        "",
        "  .min weight",
        "  → weight min: 71.4  (lowest of 42 values)",
        "",
        "Works for: int, float, session log.",
        "For session logs: considers all individual readings across all groups.",
        "Gatherer name supports prefix matching.",
    ],
    "max": [
        "Usage: .max <gatherer> [hour|day|week]",
        "",
        "Returns the highest recorded value.",
        "Period restricts to the current calendar hour, day, or week (not rolling).",
        "",
        "  .max pushups week",
        "  → pushups max: 42  (highest of 7 values, this week)",
        "",
        "  .max weight",
        "  → weight max: 77.1  (highest of 42 values)",
        "",
        "Works for: int, float, session log.",
        "For session logs: considers all individual readings across all groups.",
        "Gatherer name supports prefix matching.",
    ],
    "contacts": [
        "Usage: .contacts",
        "",
        "Lists all contacts in your address book.",
    ],
    "feedback": [
        "Usage: .feedback",
        "Aliases: .f, .fb, .report",
        "",
        "Starts context-aware feedback mode for the current conversation or gather.",
        "Your next messages are collected as feedback until you save or cancel.",
        "",
        "Use .save to submit the feedback draft.",
        "Use .cancel to discard it.",
    ],
    "whoami": [
        "Usage: .whoami",
        "",
        "Shows the currently logged-in account details.",
        "Useful for confirming which account you are connected to.",
    ],
    "run": [
        "Usage: .run",
        "Alias: .go",
        "",
        "Submits the active adaptor-backed gather immediately.",
        "Most useful for OpenCode queue gathers, where input accumulates until you run it.",
    ],
    "output": [
        "Usage: .output [short|xshort|normal|all] [flags]",
        "",
        "Controls XMPP verbosity for the active OpenCode-linked gather.",
        "",
        "Presets:",
        "  .output          — same as .output short (assistant output only)",
        "  .output short    — output only",
        "  .output xshort   — output only, truncated to 3 lines",
        "  .output normal   — reasoning/toolchain summaries, short tool previews",
        "  .output all      — full current output including stream deltas",
        "",
        "Flags:",
        "  thinking=off   tools=off   toolchain=off   stream=on   truncate=3",
        "",
        "Only available while an OpenCode-linked gather is active.",
    ],
    "pending": [
        "Usage: .pending",
        "Aliases: .next, .inbox",
        "",
        "Shows queued outputs from other gathers without switching away from the current one.",
        "Useful when multiple gathers are running and one has accumulated background output.",
    ],
    "approve": [
        "Usage: .approve [once|always]",
        "Alias: .allow",
        "",
        "Approves the active OpenCode permission request.",
        "Use 'always' to approve and remember the decision when supported.",
    ],
    "reject": [
        "Usage: .reject",
        "Alias: .deny",
        "",
        "Rejects the active OpenCode permission request.",
    ],
    "tasks": [
        "Usage: .tasks [subcommand]",
        "Alias: .lt (lists open tasks)",
        "",
        "Subcommands:",
        "  .tasks list [status] [limit]      list tasks (default: open, limit 10)",
        "  .tasks add <project> :: <title>   create task in project",
        "  .tasks show #<ref>                show task details",
        "  .tasks complete #<ref>            mark task complete",
        "  .tasks undo #<ref>                remove task",
        "",
        "Statuses: open, done, cancelled",
        "",
        "Examples:",
        "  .lt",
        "  .tasks list done 5",
        "  .tasks add work :: finish report",
        "  .tasks complete #42",
    ],
    "show": [
        "Usage: .show",
        "Aliases: .draft, .sofar, .written",
        "",
        "Shows the full content captured so far in the active gather.",
        "Useful when recent input might have contained commands or when you want to review before saving.",
    ],
    "tag": [
        "Usage: .tag <name>",
        "",
        "Submits a previously tagged data record into the active OpenCode live gather.",
        "Use .tags to see which tagged records are available.",
    ],
    "tags": [
        "Usage: .tags",
        "",
        "Lists saved tagged data records that can be injected with .tag <name>.",
    ],
    "provider": [
        "Usage: .providers [list|set <number>]",
        "Alias: .provider",
        "",
        "Lists configured AI providers or switches the current default provider.",
        "",
        "Examples:",
        "  .providers",
        "  .providers set 2",
    ],
    "model": [
        "Usage: .models [list|ls|l|fetch|set <number>|add <name> [provider_model]|del <number>]",
        "Alias: .model",
        "",
        "Lists saved models for the current provider, lets you save aliases, and switches the provider's current model.",
        "",
        "Examples:",
        "  .models",
        "  .model fetch",
        "  .model add gpt-oss-20b",
        "  .model add fast gpt-oss-20b",
        "  .model set 2",
        "  .model del 3",
    ],
    "session_log": [
        "Session log — a multi-reading gatherer with adjustable levels.",
        "",
        "Standard mode:",
        "  1. .start <name>",
        "  2. Send a number → sets the level",
        "  3. Send more numbers → readings at that level",
        "  4. .set <value> to change levels",
        "  5. .done to save",
        "",
        "Single mode (one number per entry):",
        "  1. .start <name>",
        "  2. .single on  (or set as default with .convert --single)",
        "  3. Send a number → saved immediately at level 0",
        "",
        "Graphing:",
        "  All readings appear as individual data points in the graphs page.",
        "  Use Daily average, Line, Rolling average for trends.",
        "",
        "Converting from integer:",
        "  .convert <name> session_log --single   (simple counters)",
        "  .convert <name> session_log --level 0  (multi-set sessions)",
        "",
        "See also: .help convert, .help single, .help set",
    ],
}


def help_lines_for_command(command_name: str) -> list[str] | None:
    """Return detailed help lines for a specific command, or None if not found."""
    resolved = find_help_command(command_name)
    if resolved is None or isinstance(resolved, list):
        return None
    _primary_name, lines = resolved
    return list(lines)


# ── Help sections ─────────────────────────────────────────────────────────────
# Searchable by prefix: .h g / .h ga / .h gath → "gather" section.

HELP_SECTIONS: dict[str, list[str]] = {
    "gather": [
        "Gather:",
        "  .create <name> <type> [schedule] — create a gatherer",
        "  .start <name> — start or resume a gather",
        "  .done — finish the active gather",
        "  .cancel — cancel the active gather",
        "  .stopall [name] — cancel, dismiss queue, and pause",
        "  .delete <name> — delete a gatherer and its history",
        "  .list / .lg / .gather — list gatherers",
        "  .l — list captured objects in the active gather",
        "  .show — show the current composed text in the active gather",
        "  .run — submit the active adaptor-backed gather now",
        "  .output [mode] — control OpenCode XMPP verbosity for this gather",
        "  .pending — view queued output from other gathers",
        "  .approve [once|always] — approve the current OpenCode permission request",
        "  .reject — reject the current OpenCode permission request",
        "  .feedback — enter context-aware feedback mode",
        "  .tag <name> — send a tagged data record into the active OpenCode live gather",
        "  .tags — list saved tagged data records",
        "  .undo — remove the last fragment or latest saved entry",
        "  .ai [on|off] — preview or toggle AI for the active gather",
        "  .prompt [text|ai] — view or set the active prompt",
        "  .providers [id|name] — list or set the current AI provider",
        "  .models — list saved models for the current provider",
        "  .model [fetch|set|add|del] — manage saved models for the current provider",
        "  .single [on|off] — toggle single-entry mode (session log only)",
        "  .set <value> — set level (session log only)",
        "  .convert <name> <type> [options] — convert gatherer type",
    ],
    "stats": [
        "Stats:",
        "  .sum <gatherer> [hour|day|week] — total of all values",
        "  .avg <gatherer> [hour|day|week] — mean of all values",
        "  .min <gatherer> [hour|day|week] — lowest value",
        "  .max <gatherer> [hour|day|week] — highest value",
        "Output: pushups sum: 217  (total of 7 values, this week)",
        "Period restricts to current calendar hour/day/week (not rolling).",
        "Works for int, float, and session log gatherers.",
    ],
    "tasks": [
        "Tasks:",
        "  .lt — shortcut for open task list",
        "  .tasks list [status] [limit] — list tasks",
        "  .tasks add <project> :: <title> — create task in project",
        "  .tasks show #<ref> — show task details",
        "  .tasks complete #<ref> — mark task complete",
        "  .tasks undo #<ref> — remove task",
    ],
}


def find_help_section(prefix: str) -> tuple[str, list[str]] | list[str] | None:
    """Find a help section by name prefix.

    Returns:
        (name, lines) — exactly one section matched
        list[str]     — multiple sections matched (ambiguous)
        None          — no match
    """
    key = str(prefix or "").strip().lower()
    if not key:
        return None
    matches = [
        (name, lines) for name, lines in HELP_SECTIONS.items() if name.startswith(key)
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        return [name for name, _ in matches]
    return None


def help_lines_from_definitions() -> list[str]:
    lines = [
        "Commands:",
        "  .contacts — list contacts",
        "  .whoami — show current user",
        "  .help [command|section] — help (section: gather, stats, tasks)",
        "  .helpall (.ha) — complete manual",
    ]
    for section_lines in HELP_SECTIONS.values():
        lines.extend(section_lines)
    lines.append("Commands and names can both be shortened when unambiguous.")
    return lines


def all_help_lines() -> list[str]:
    """Return the complete manual — every command's detailed help."""
    lines = ["=== Gather Gateway Manual ===", ""]
    for spec in BUILTIN_COMMAND_DEFINITIONS:
        resolved = find_help_command(spec.name)
        if resolved is None or isinstance(resolved, list):
            continue
        _cmd_name, cmd_lines = resolved
        lines.extend(cmd_lines)
        lines.append("")
    lines.append("--- Session log guide ---")
    lines.extend(COMMAND_HELP_PAGES.get("session_log", []))
    return lines
