from __future__ import annotations

import json
import time
import uuid
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from asgiref.sync import async_to_sync
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core import signing
from django.core.paginator import Paginator
from django.db.models import Count, OuterRef, Q, Subquery
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.views import View

from core.gateway import data_entry as data_entry_gateway
from core.health.manticore import get_health_store_backend
from core.integrations.garmin import (
    GARMIN_INCREMENTAL_HISTORY_DAYS,
    ensure_default_garmin_definitions,
    expand_garmin_definition_history,
    loaded_history_days_for_definition,
)
from core.models import (
    DataEntryDefinition,
    DataEntryEntry,
    DataEntryEntryTag,
    DataEntryGroup,
    DataEntryRun,
    GarminIntegration,
    GarminSyncRecord,
    OpenCodeServer,
    OpenCodeSessionLink,
)


def _format_adherence(seconds) -> str | None:
    if seconds is None:
        return None
    s = int(seconds)
    abs_s = abs(s)
    if abs_s < 60:
        return "on time"
    if abs_s < 3600:
        label = f"{abs_s // 60}m"
    else:
        h, m = divmod(abs_s, 3600)
        m //= 60
        label = f"{h}h {m}m" if m else f"{h}h"
    return f"{label} early" if s < 0 else f"{label} late"


GATHER_GRAPH_WS_TOKEN_SALT = "gather-graphs-ws-v1"
GATHER_ASSET_VERSION = "20260417a"
DEFAULT_GATHER_GROUP_NAME = "Default"
DEFAULT_GATHER_GROUP_SLUG = "default"
GRAPH_RANGE_OPTIONS = (
    ("24h", "24 hours"),
    ("7d", "7 days"),
    ("30d", "30 days"),
    ("90d", "90 days"),
    ("365d", "365 days"),
)
GRAPH_POINT_LIMITS = {
    "24h": 288,
    "7d": 336,
    "30d": 360,
    "90d": 540,
    "365d": 720,
}
GRAPH_QUERY_SCAN_LIMIT = 1440


def _normalize_gather_group_name(value: str) -> str:
    return " ".join(str(value or "").strip().split()).lower()


def _ensure_default_gather_group(user):
    group = (
        DataEntryGroup.objects.filter(
            user=user,
            normalized_name=DEFAULT_GATHER_GROUP_SLUG,
        )
        .order_by("id")
        .first()
    )
    if group is not None:
        return group
    return DataEntryGroup.objects.create(
        user=user,
        name=DEFAULT_GATHER_GROUP_NAME,
        normalized_name=DEFAULT_GATHER_GROUP_SLUG,
    )


def _normalize_legacy_gather_state(user):
    default_group = _ensure_default_gather_group(user)
    legacy_queryset = DataEntryDefinition.objects.filter(user=user, group__isnull=True)
    if legacy_queryset.exists():
        legacy_queryset.update(
            group=default_group,
            updated_at=timezone.now(),
        )
    return default_group


def _all_gather_groups_for_user(user, *, normalize_legacy: bool = True):
    if normalize_legacy:
        _normalize_legacy_gather_state(user)
    return list(
        DataEntryGroup.objects.filter(user=user)
        .select_related("opencode_session", "opencode_session__server")
        .annotate(definition_count=Count("definitions", distinct=True))
        .order_by("name", "id")
    )


def _normalize_data_tag_name(value: str) -> str:
    return " ".join(str(value or "").strip().split()).lower()


def _clean_entry_text(value: str) -> str:
    return str(value or "").strip()


def _session_log_payload_from_text(entry, original_text: str) -> dict:
    lines = [
        line.strip() for line in str(original_text or "").splitlines() if line.strip()
    ]
    if not lines:
        raise ValueError("Session log data cannot be empty.")

    try:
        numbers = [float(line) for line in lines]
    except ValueError as exc:
        raise ValueError("Session log values must be numeric.") from exc

    existing_payload = dict(getattr(entry, "structured_payload", {}) or {})
    existing_groups = list(existing_payload.get("groups") or [])
    existing_reading_count = sum(
        len(list(group.get("readings") or [])) for group in existing_groups
    )

    if existing_groups and existing_reading_count == len(numbers):
        offset = 0
        groups = []
        for group in existing_groups:
            readings = list(group.get("readings") or [])
            count = len(readings)
            if count <= 0:
                continue
            groups.append(
                {
                    "level": float(group.get("level") or 0.0),
                    "readings": numbers[offset : offset + count],
                }
            )
            offset += count
        if groups:
            return {
                "groups": groups,
                "total_readings": existing_reading_count,
            }

    if len(numbers) == 1:
        default_level = 0.0
        if len(existing_groups) == 1:
            default_level = float(existing_groups[0].get("level") or 0.0)
        return {
            "groups": [{"level": default_level, "readings": [numbers[0]]}],
            "total_readings": 1,
        }

    readings = numbers[1:]
    if not readings:
        raise ValueError(
            "Session logs need at least one reading after the level, or a single reading in single mode."
        )
    return {
        "groups": [{"level": numbers[0], "readings": readings}],
        "total_readings": len(readings),
    }


def _updated_payload_for_entry(
    entry, *, original_text: str, transformed_text: str
) -> dict:
    entry_type = str(entry.definition.entry_type or "").strip()
    if entry_type in {
        DataEntryDefinition.EntryType.INTEGER,
        DataEntryDefinition.EntryType.FLOAT,
    }:
        is_numeric, _value = data_entry_gateway._validate_numeric(
            entry_type, original_text
        )
        if not is_numeric:
            raise ValueError(
                f"Expected a {entry.definition.get_entry_type_display().lower()} value."
            )
    elif entry_type == DataEntryDefinition.EntryType.BOOLEAN:
        if data_entry_gateway._parse_bool(original_text) is None:
            raise ValueError(data_entry_gateway.boolean_value_error_feedback())
    elif entry_type == DataEntryDefinition.EntryType.SESSION_LOG:
        return _session_log_payload_from_text(entry, original_text)
    return data_entry_gateway._build_structured_payload(
        entry.run,
        original_text,
        transformed_text,
    )


def _entries_for_group(
    user,
    group,
    *,
    query: str = "",
    definition_id: str = "",
    page_number: int = 1,
    per_page: int = 25,
):
    queryset = (
        DataEntryEntry.objects.filter(user=user, definition__group=group)
        .select_related("definition", "run")
        .prefetch_related("tags")
        .order_by("-created_at")
    )
    raw_definition_id = str(definition_id or "").strip()
    if raw_definition_id:
        queryset = queryset.filter(definition_id=raw_definition_id)
    term = str(query or "").strip()
    if term:
        normalized = _normalize_data_tag_name(term)
        queryset = queryset.filter(
            Q(definition__name__icontains=term)
            | Q(tags__name__icontains=term)
            | Q(tags__normalized_name__icontains=normalized)
        ).distinct()
    paginator = Paginator(queryset, per_page)
    page_obj = paginator.get_page(_safe_page_number(page_number))
    rows = list(page_obj.object_list)
    for row in rows:
        row.has_ai_output = bool(
            str(getattr(row, "transformed_text", "") or "").strip()
            and str(getattr(row, "transformed_text", "") or "").strip()
            != str(getattr(row, "original_text", "") or "").strip()
        )
        row.can_edit_ai = bool(
            data_entry_gateway.entry_type_supports_ai(
                str(getattr(row.definition, "entry_type", "") or "")
            )
        )
        row.tag_rows = list(row.tags.all())
        row.parsed_summary_rows = _parsed_summary_rows_for_entry(row)
        row.original_heading = "Raw" if row.parsed_summary_rows else "Original"
    return rows, page_obj


def _versioned_gather_asset(path: str) -> str:
    return f"{static(path)}?v={GATHER_ASSET_VERSION}"


GRAPH_TYPE_DEFINITIONS = (
    {
        "key": "line",
        "label": "Line",
        "icon": "fa-chart-line",
        "chart_js_type": "line",
        "transform": "raw",
        "fill": False,
        "description": "Raw values over time",
    },
    {
        "key": "area",
        "label": "Area",
        "icon": "fa-wave-square",
        "chart_js_type": "line",
        "transform": "raw",
        "fill": True,
        "description": "Raw values with area fill",
    },
    {
        "key": "cumulative",
        "label": "Cumulative",
        "icon": "fa-arrow-trend-up",
        "chart_js_type": "line",
        "transform": "cumulative",
        "fill": False,
        "description": "Running total over time",
    },
    {
        "key": "daily_bars",
        "label": "Daily bars",
        "icon": "fa-chart-column",
        "chart_js_type": "bar",
        "transform": "daily",
        "fill": False,
        "description": "Totals bucketed by day",
    },
    {
        "key": "hourly_bars",
        "label": "Hourly bars",
        "icon": "fa-clock",
        "chart_js_type": "bar",
        "transform": "hourly",
        "fill": False,
        "description": "Totals bucketed by hour of day",
    },
    {
        "key": "weekly_bars",
        "label": "Weekly bars",
        "icon": "fa-calendar-week",
        "chart_js_type": "bar",
        "transform": "weekly",
        "fill": False,
        "description": "Totals bucketed by week",
    },
    {
        "key": "daily_average",
        "label": "Daily average",
        "icon": "fa-chart-simple",
        "chart_js_type": "line",
        "transform": "daily_average",
        "fill": False,
        "description": "Average value for each day",
    },
    {
        "key": "daily_max",
        "label": "Daily max",
        "icon": "fa-arrow-up-right-dots",
        "chart_js_type": "line",
        "transform": "daily_max",
        "fill": False,
        "description": "Highest value recorded each day",
    },
    {
        "key": "weekday_bars",
        "label": "Weekday bars",
        "icon": "fa-calendar-day",
        "chart_js_type": "bar",
        "transform": "weekday",
        "fill": False,
        "description": "Totals bucketed by weekday",
    },
    {
        "key": "rolling_average",
        "label": "Rolling average",
        "icon": "fa-wave-square",
        "chart_js_type": "line",
        "transform": "rolling_average",
        "fill": False,
        "description": "Smooth the last 7 captures",
    },
    {
        "key": "monthly_bars",
        "label": "Monthly bars",
        "icon": "fa-calendar-days",
        "chart_js_type": "bar",
        "transform": "monthly",
        "fill": False,
        "description": "Totals bucketed by month",
    },
)


def _gather_graph_ws_token(user) -> str:
    return signing.dumps(
        {
            "u": int(user.id),
            "exp": int(time.time()) + 60 * 60,
        },
        salt=GATHER_GRAPH_WS_TOKEN_SALT,
    )


def _numeric_definitions_for_user(user):
    for integration in GarminIntegration.objects.filter(user=user):
        ensure_default_garmin_definitions(integration)
    definitions = DataEntryDefinition.objects.filter(user=user).order_by("name")
    return [row for row in definitions if _definition_is_graphable(row)]


def _graph_schema_for_definition(definition) -> dict:
    return dict((getattr(definition, "settings", {}) or {}).get("graph_schema") or {})


def _definition_is_graphable(definition) -> bool:
    if definition.entry_type in {
        DataEntryDefinition.EntryType.INTEGER,
        DataEntryDefinition.EntryType.FLOAT,
        DataEntryDefinition.EntryType.SESSION_LOG,
    }:
        return True
    return bool(_graph_schema_for_definition(definition).get("fields"))


def _extract_path(payload: dict, dotted_path: str):
    current = payload
    for bit in str(dotted_path or "").split("."):
        key = str(bit or "").strip()
        if not key:
            continue
        if not isinstance(current, dict) or key not in current:
            return None
        current = current.get(key)
    return current


def _graph_fields_for_definition(definition) -> list[dict]:
    schema = _graph_schema_for_definition(definition)
    rows = []
    for row in schema.get("fields") or []:
        item = dict(row or {})
        if str(item.get("key") or "").strip() and str(item.get("path") or "").strip():
            rows.append(item)
    return rows


def _graph_field_for_definition(definition, requested_key: str = "") -> dict:
    fields = _graph_fields_for_definition(definition)
    if not fields:
        return {}
    requested = str(requested_key or "").strip()
    if requested:
        match = next((row for row in fields if row.get("key") == requested), None)
        if match is not None:
            return match
    default_key = str(
        _graph_schema_for_definition(definition).get("default_field") or ""
    )
    if default_key:
        match = next((row for row in fields if row.get("key") == default_key), None)
        if match is not None:
            return match
    return fields[0]


def _scaled_graph_value(raw_value, field: dict):
    if raw_value is None:
        return None
    try:
        numeric = float(raw_value)
    except (TypeError, ValueError):
        return raw_value
    scale = field.get("scale")
    if scale is None:
        return numeric
    try:
        return numeric * float(scale)
    except (TypeError, ValueError):
        return numeric


def _display_scalar(value) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return f"{value:.2f}".rstrip("0").rstrip(".")
    return str(value)


def _format_graph_value(raw_value, field: dict) -> str:
    value = _scaled_graph_value(raw_value, field)
    if value is None:
        return ""
    text = _display_scalar(value)
    unit = str(field.get("unit") or "").strip()
    return f"{text} {unit}".strip()


def _parsed_summary_rows_for_entry(row) -> list[dict]:
    payload = dict(row.structured_payload or {})
    if str(payload.get("source") or "") != "garmin":
        return []
    summary = dict(payload.get("summary") or {})
    raw = dict(payload.get("raw") or {})
    rows = []
    activity_name = summary.get("activity_name")
    activity_type = summary.get("activity_type")
    if activity_name:
        rows.append({"label": "Activity", "value": str(activity_name)})
    if activity_type:
        rows.append(
            {"label": "Type", "value": str(activity_type).replace("_", " ").title()}
        )
    if payload.get("source_date"):
        rows.append({"label": "Garmin Date", "value": str(payload.get("source_date"))})
    if payload.get("measured_at"):
        rows.append(
            {
                "label": "Measured At",
                "value": str(payload.get("measured_at")).replace("T", " "),
            }
        )
    for field in _graph_fields_for_definition(row.definition):
        raw_value = _extract_path(payload, str(field.get("path") or ""))
        if raw_value is None:
            continue
        rows.append(
            {
                "label": str(field.get("label") or field.get("key") or "Value"),
                "value": _format_graph_value(raw_value, field),
            }
        )
    source_type = raw.get("sourceType")
    if source_type:
        rows.append({"label": "Source Type", "value": str(source_type)})
    seen = set()
    unique_rows = []
    for item in rows:
        key = (item.get("label"), item.get("value"))
        if key in seen or not str(item.get("value") or "").strip():
            continue
        seen.add(key)
        unique_rows.append(item)
    return unique_rows


def _graph_point_timestamp(row, payload: dict):
    raw_ts = payload.get("measured_at") or (row.stats or {}).get("measured_at") or ""
    if raw_ts:
        try:
            stamp = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
            if timezone.is_naive(stamp):
                return timezone.make_aware(stamp, timezone.get_current_timezone())
            return stamp
        except ValueError:
            pass
    return row.created_at


def _graph_value_for_entry(row, *, field_key: str = ""):
    definition = row.definition
    payload = dict(row.structured_payload or {})
    if definition.entry_type == DataEntryDefinition.EntryType.SESSION_LOG:
        return None
    if definition.entry_type in {
        DataEntryDefinition.EntryType.INTEGER,
        DataEntryDefinition.EntryType.FLOAT,
    }:
        return payload.get("value")
    field = _graph_field_for_definition(definition, field_key)
    if not field:
        return None
    return _scaled_graph_value(
        _extract_path(payload, str(field.get("path") or "")),
        field,
    )


def _coerce_time_range(range_key: str, from_iso: str = "", to_iso: str = ""):
    now = timezone.now()
    normalized = str(range_key or "90d").strip().lower()
    if normalized == "custom" and from_iso and to_iso:
        try:
            start = datetime.fromisoformat(str(from_iso).replace("Z", "+00:00"))
            end = datetime.fromisoformat(str(to_iso).replace("Z", "+00:00"))
        except ValueError:
            return "90d", now - timedelta(days=90), now
        if timezone.is_naive(start):
            start = timezone.make_aware(start, timezone.get_current_timezone())
        if timezone.is_naive(end):
            end = timezone.make_aware(end, timezone.get_current_timezone())
        if start >= end:
            return "90d", now - timedelta(days=90), now
        return "custom", start, end

    presets = {
        "24h": now - timedelta(hours=24),
        "7d": now - timedelta(days=7),
        "30d": now - timedelta(days=30),
        "90d": now - timedelta(days=90),
        "365d": now - timedelta(days=365),
        "all": None,
    }
    if normalized not in presets:
        normalized = "90d"
    start = presets[normalized]
    return normalized, start, now


def _bounded_graph_range(range_key: str, from_iso: str = "", to_iso: str = ""):
    normalized, start, end = _coerce_time_range(range_key, from_iso, to_iso)
    return normalized, start, end, ""


def _range_label(range_key: str) -> str:
    return {
        "24h": "Last 24 hours",
        "7d": "Last 7 days",
        "30d": "Last 30 days",
        "90d": "Last 90 days",
        "365d": "Last 365 days",
        "all": "All time",
        "custom": "Custom range",
    }.get(range_key, "Last 90 days")


def _supported_chart_range_key(range_key: str) -> str:
    normalized = str(range_key or "").strip().lower()
    allowed = {value for value, _label in GRAPH_RANGE_OPTIONS}
    if normalized in allowed:
        return normalized
    if normalized in {"all", "custom"}:
        return "365d"
    return "90d"


def _request_chart_params(request):
    getter = request.GET if request.method == "GET" else request.POST
    return {
        "definition": str(getter.get("definition") or "").strip(),
        "chart": str(getter.get("chart") or "line").strip().lower(),
        "range": _supported_chart_range_key(getter.get("range") or "90d"),
        "from_iso": str(getter.get("from") or "").strip(),
        "to_iso": str(getter.get("to") or "").strip(),
        "field": str(getter.get("field") or "").strip(),
    }


def _format_chart_edge_label(stamp):
    if stamp is None:
        return ""
    local_value = timezone.localtime(stamp)
    return local_value.strftime("%Y-%m-%d %H:%M")


def _point_limit_for_range(range_key: str) -> int:
    return int(GRAPH_POINT_LIMITS.get(str(range_key or "").strip().lower(), 360))


def _scan_limit_for_range(range_key: str) -> int:
    point_limit = _point_limit_for_range(range_key)
    return min(max(point_limit * 3, 240), GRAPH_QUERY_SCAN_LIMIT)


def _latest_garmin_sample_at(definition):
    integration = getattr(
        getattr(definition, "group", None), "garmin_integration", None
    )
    if integration is None:
        return None
    field = _graph_field_for_definition(definition)
    field_key = str(field.get("key") or "").strip()
    if not field_key:
        return None
    latest_ms = get_health_store_backend().latest_measured_at(
        user_id=int(definition.user_id),
        source_namespace=str(integration.source_namespace or "").strip(),
        definition_id=str(definition.id),
        field_key=field_key,
    )
    if latest_ms <= 0:
        _backfill_garmin_manticore_points(
            definition,
            field_key=field_key,
            scan_limit=_scan_limit_for_range("30d"),
        )
        latest_ms = get_health_store_backend().latest_measured_at(
            user_id=int(definition.user_id),
            source_namespace=str(integration.source_namespace or "").strip(),
            definition_id=str(definition.id),
            field_key=field_key,
        )
    if latest_ms <= 0:
        return None
    return datetime.fromtimestamp(latest_ms / 1000.0, tz=UTC)


def _backfill_garmin_manticore_points(
    definition,
    *,
    field_key: str,
    scan_limit: int,
) -> None:
    integration = getattr(
        getattr(definition, "group", None), "garmin_integration", None
    )
    if integration is None:
        return
    graph_field = _graph_field_for_definition(definition, field_key)
    resolved_field_key = str(graph_field.get("key") or "").strip()
    if not resolved_field_key:
        return
    backend = get_health_store_backend()
    rows = list(
        GarminSyncRecord.objects.filter(
            definition=definition,
            entry__isnull=False,
            measured_at__isnull=False,
        )
        .select_related("entry")
        .order_by("-measured_at", "-id")[:scan_limit]
    )
    rows.reverse()
    for sync_row in rows:
        entry = sync_row.entry
        value = _graph_value_for_entry(entry, field_key=resolved_field_key)
        if value is None:
            continue
        try:
            numeric_value = float(value)
        except (TypeError, ValueError):
            continue
        measured_at = sync_row.measured_at
        if measured_at is None:
            continue
        source_date = sync_row.source_date
        source_date_ts = 0
        if source_date is not None:
            source_date_ts = int(
                datetime(
                    source_date.year,
                    source_date.month,
                    source_date.day,
                    tzinfo=UTC,
                ).timestamp()
                * 1000
            )
        backend.upsert_point(
            user_id=int(definition.user_id),
            source_namespace=str(integration.source_namespace or "").strip(),
            integration_id=str(integration.id),
            group_id=str(integration.group_id or ""),
            definition_id=str(definition.id),
            entity_key=str((definition.settings or {}).get("entity_key") or ""),
            field_key=resolved_field_key,
            external_key=str(sync_row.external_key or "").strip(),
            entry_id=str(entry.id),
            measured_at=int(measured_at.timestamp() * 1000),
            source_date_ts=source_date_ts,
            value_float=numeric_value,
            unit=str(graph_field.get("unit") or "").strip(),
            granularity=str(
                (definition.settings or {}).get("granularity") or ""
            ).strip(),
        )


def _downsample_points(points: list[dict], max_points: int) -> tuple[list[dict], bool]:
    if len(points) <= max_points:
        return points, False
    if max_points <= 2:
        return [points[0], points[-1]], True
    step = (len(points) - 1) / float(max_points - 1)
    picked = []
    seen = set()
    for index in range(max_points):
        candidate_index = int(round(index * step))
        candidate_index = min(max(candidate_index, 0), len(points) - 1)
        if candidate_index in seen:
            continue
        seen.add(candidate_index)
        picked.append(points[candidate_index])
    if picked[-1] is not points[-1]:
        picked[-1] = points[-1]
    return picked, True


def _serialize_graph_point(row, *, timestamp, value):
    return {
        "ts": timestamp,
        "value": value,
        "entry_id": str(row.id),
    }


def _garmin_points_for_definition(
    definition,
    *,
    range_key: str,
    start,
    end,
    field_key: str,
):
    point_limit = _point_limit_for_range(range_key)
    scan_limit = _scan_limit_for_range(range_key)
    integration = getattr(
        getattr(definition, "group", None), "garmin_integration", None
    )
    if integration is None:
        return start, end, [], False
    resolved_field_key = str(
        field_key or _graph_field_for_definition(definition).get("key") or ""
    ).strip()
    if not resolved_field_key:
        return start, end, [], False
    if start is None or end is None:
        return start, end, [], False
    backend = get_health_store_backend()
    rows = backend.fetch_points(
        user_id=int(definition.user_id),
        source_namespace=str(integration.source_namespace or "").strip(),
        definition_id=str(definition.id),
        field_key=resolved_field_key,
        start_ts=int(start.timestamp() * 1000),
        end_ts=int(end.timestamp() * 1000),
        limit=scan_limit,
    )
    if not rows:
        _backfill_garmin_manticore_points(
            definition,
            field_key=resolved_field_key,
            scan_limit=scan_limit,
        )
        rows = backend.fetch_points(
            user_id=int(definition.user_id),
            source_namespace=str(integration.source_namespace or "").strip(),
            definition_id=str(definition.id),
            field_key=resolved_field_key,
            start_ts=int(start.timestamp() * 1000),
            end_ts=int(end.timestamp() * 1000),
            limit=scan_limit,
        )
    points = []
    for row in rows:
        measured_at_ms = int(row.get("measured_at") or 0)
        if measured_at_ms <= 0:
            continue
        try:
            numeric_value = float(row.get("value_float"))
        except (TypeError, ValueError):
            continue
        points.append(
            {
                "ts": datetime.fromtimestamp(measured_at_ms / 1000.0, tz=UTC),
                "value": numeric_value,
                "entry_id": f"manticore:{measured_at_ms}:{resolved_field_key}",
            }
        )

    points, sampled = _downsample_points(points, point_limit)
    return start, end, points, sampled or len(rows) >= scan_limit


def _safe_page_number(value: str | int | None) -> int:
    try:
        page = int(value)
    except (TypeError, ValueError):
        return 1
    return page if page > 0 else 1


def _url_with_query(path: str, params: dict[str, object]) -> str:
    from urllib.parse import urlencode

    query = urlencode(
        [(key, value) for key, value in params.items() if value not in {None, ""}]
    )
    if not query:
        return path
    return f"{path}?{query}"


def _build_simple_pagination(
    page_obj, *, base_url: str, query_state: dict[str, object]
) -> dict:
    if page_obj.paginator.num_pages <= 1:
        return {"enabled": False}
    pagination = {
        "enabled": True,
        "count": page_obj.paginator.count,
        "current": page_obj.number,
        "total": page_obj.paginator.num_pages,
        "has_previous": page_obj.has_previous(),
        "has_next": page_obj.has_next(),
        "previous_url": None,
        "next_url": None,
        "pages": [],
    }
    if page_obj.has_previous():
        pagination["previous_url"] = _url_with_query(
            base_url,
            {**query_state, "page": _safe_page_number(page_obj.previous_page_number())},
        )
    if page_obj.has_next():
        pagination["next_url"] = _url_with_query(
            base_url,
            {**query_state, "page": _safe_page_number(page_obj.next_page_number())},
        )
    for entry in page_obj.paginator.get_elided_page_range(page_obj.number):
        if entry == "…":
            pagination["pages"].append({"ellipsis": True})
            continue
        pagination["pages"].append(
            {
                "ellipsis": False,
                "number": entry,
                "current": entry == page_obj.number,
                "url": _url_with_query(
                    base_url,
                    {**query_state, "page": _safe_page_number(entry)},
                ),
            }
        )
    return pagination


def _numeric_points_for_definition(
    definition,
    *,
    range_key: str,
    from_iso: str = "",
    to_iso: str = "",
    field_key: str = "",
):
    normalized_range, start, end = _coerce_time_range(range_key, from_iso, to_iso)
    if str((definition.settings or {}).get("source") or "") == "garmin":
        start, end, points, sampled = _garmin_points_for_definition(
            definition,
            range_key=normalized_range,
            start=start,
            end=end,
            field_key=field_key,
        )
        return normalized_range, start, end, points, sampled

    scan_limit = _scan_limit_for_range(normalized_range)
    queryset = DataEntryEntry.objects.filter(
        user=definition.user,
        definition=definition,
    ).order_by("-created_at", "-id")[:scan_limit]
    queryset = list(queryset)
    queryset.reverse()

    all_points = []
    for row in queryset:
        if start is not None and row.created_at < start:
            continue
        if end is not None and row.created_at > end:
            continue
        payload = dict(row.structured_payload or {})
        # Session log: emit one point per reading (all readings within the session)
        if definition.entry_type == DataEntryDefinition.EntryType.SESSION_LOG:
            for group in payload.get("groups") or []:
                for reading in group.get("readings") or []:
                    try:
                        all_points.append(
                            {
                                "ts": row.created_at,
                                "value": float(reading),
                                "entry_id": str(row.id),
                            }
                        )
                    except (TypeError, ValueError):
                        continue
            continue
        if _graph_schema_for_definition(definition):
            value = _graph_value_for_entry(row, field_key=field_key)
            if value is None:
                continue
            try:
                numeric_value = float(value)
            except (TypeError, ValueError):
                continue
            timestamp = _graph_point_timestamp(row, payload)
            all_points.append(
                {
                    "ts": timestamp,
                    "value": numeric_value,
                    "entry_id": str(row.id),
                }
            )
            continue
        value = payload.get("value")
        values = payload.get("values") or []
        if value is not None:
            try:
                numeric_value = float(value)
            except (TypeError, ValueError):
                continue
            all_points.append(
                {
                    "ts": row.created_at,
                    "value": numeric_value,
                    "entry_id": str(row.id),
                }
            )
            continue
        for item in values:
            timestamp = row.created_at
            raw_ts = (item or {}).get("captured_at") or ""
            if raw_ts:
                try:
                    timestamp = datetime.fromisoformat(
                        str(raw_ts).replace("Z", "+00:00")
                    )
                    if timezone.is_naive(timestamp):
                        timestamp = timezone.make_aware(
                            timestamp,
                            timezone.get_current_timezone(),
                        )
                except ValueError:
                    timestamp = row.created_at
            try:
                numeric_value = float((item or {}).get("value"))
            except (TypeError, ValueError):
                continue
            all_points.append(
                {
                    "ts": timestamp,
                    "value": numeric_value,
                    "entry_id": str(row.id),
                }
            )
    all_points.sort(key=lambda item: (item["ts"], item["entry_id"]))

    def _within_range(item):
        if start is not None and item["ts"] < start:
            return False
        if end is not None and item["ts"] > end:
            return False
        return True

    points = [item for item in all_points if _within_range(item)]
    points, sampled = _downsample_points(
        points, _point_limit_for_range(normalized_range)
    )
    return (
        normalized_range,
        start,
        end,
        points,
        sampled or len(all_points) >= scan_limit,
    )


def _monthly_totals(points):
    buckets: dict[str, float] = defaultdict(float)
    for point in points:
        stamp = point["ts"]
        bucket_key = stamp.strftime("%Y-%m")
        buckets[bucket_key] += float(point["value"])
    labels = []
    values = []
    for key in sorted(buckets):
        labels.append(datetime.strptime(key, "%Y-%m").strftime("%b %Y"))
        values.append(round(buckets[key], 4))
    return labels, values


def _daily_totals(points):
    buckets: dict[str, float] = defaultdict(float)
    for point in points:
        stamp = point["ts"]
        bucket_key = stamp.strftime("%Y-%m-%d")
        buckets[bucket_key] += float(point["value"])
    labels = []
    values = []
    for key in sorted(buckets):
        labels.append(datetime.strptime(key, "%Y-%m-%d").strftime("%b %d"))
        values.append(round(buckets[key], 4))
    return labels, values


def _weekly_totals(points):
    buckets: dict[str, float] = defaultdict(float)
    for point in points:
        stamp = point["ts"]
        iso_year, iso_week, _ = stamp.isocalendar()
        bucket_key = f"{iso_year}-W{iso_week:02d}"
        buckets[bucket_key] += float(point["value"])
    labels = []
    values = []
    for key in sorted(buckets):
        year_str, week_str = key.split("-W", 1)
        labels.append(f"W{week_str} {year_str}")
        values.append(round(buckets[key], 4))
    return labels, values


def _hourly_totals(points):
    buckets: dict[int, float] = defaultdict(float)
    for point in points:
        stamp = point["ts"]
        buckets[int(stamp.hour)] += float(point["value"])
    labels = []
    values = []
    for hour in range(24):
        labels.append(f"{hour:02d}:00")
        values.append(round(buckets.get(hour, 0.0), 4))
    return labels, values


def _weekday_totals(points):
    buckets: dict[int, float] = defaultdict(float)
    labels_order = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    for point in points:
        buckets[int(point["ts"].weekday())] += float(point["value"])
    labels = []
    values = []
    for index, label in enumerate(labels_order):
        labels.append(label)
        values.append(round(buckets.get(index, 0.0), 4))
    return labels, values


def _daily_stat(points, *, mode: str):
    buckets: dict[str, list[float]] = defaultdict(list)
    for point in points:
        stamp = point["ts"]
        bucket_key = stamp.strftime("%Y-%m-%d")
        buckets[bucket_key].append(float(point["value"]))
    labels = []
    values = []
    for key in sorted(buckets):
        sample = buckets[key]
        labels.append(datetime.strptime(key, "%Y-%m-%d").strftime("%b %d"))
        if mode == "max":
            values.append(round(max(sample), 4))
        else:
            values.append(round(sum(sample) / len(sample), 4))
    return labels, values


def _cumulative_series(points):
    running_total = 0.0
    labels = []
    values = []
    for point in points:
        running_total += float(point["value"])
        labels.append(point["ts"].isoformat())
        values.append(round(running_total, 4))
    return labels, values


def _rolling_average_series(points, *, window_size: int = 7):
    labels = []
    values = []
    sample: list[float] = []
    for point in points:
        sample.append(float(point["value"]))
        if len(sample) > window_size:
            sample = sample[-window_size:]
        labels.append(point["ts"].isoformat())
        values.append(round(sum(sample) / len(sample), 4))
    return labels, values


def _series(points):
    return {
        "labels": [point["ts"].isoformat() for point in points],
        "values": [point["value"] for point in points],
    }


def _graph_type_definition(graph_type: str):
    normalized = str(graph_type or "line").strip().lower()
    return next(
        (row for row in GRAPH_TYPE_DEFINITIONS if row["key"] == normalized),
        GRAPH_TYPE_DEFINITIONS[0],
    )


def _graph_payload_for_type(points, *, graph_type: str):
    spec = _graph_type_definition(graph_type)
    transform = spec["transform"]
    if transform == "monthly":
        labels, values = _monthly_totals(points)
    elif transform == "daily":
        labels, values = _daily_totals(points)
    elif transform == "hourly":
        labels, values = _hourly_totals(points)
    elif transform == "weekly":
        labels, values = _weekly_totals(points)
    elif transform == "weekday":
        labels, values = _weekday_totals(points)
    elif transform == "daily_average":
        labels, values = _daily_stat(points, mode="average")
    elif transform == "daily_max":
        labels, values = _daily_stat(points, mode="max")
    elif transform == "cumulative":
        labels, values = _cumulative_series(points)
    elif transform == "rolling_average":
        labels, values = _rolling_average_series(points)
    else:
        series = _series(points)
        labels, values = series["labels"], series["values"]
    return spec, labels, values


class DataEntrySettingsPage(LoginRequiredMixin, View):
    template_name = "pages/data-entry-settings.html"
    partial_template_name = "partials/gatherers/page-shell.html"

    SCHEDULE_UNIT_CHOICES = (
        ("hours", "Hours · 4h"),
        ("days", "Days · 1d"),
        ("weeks", "Weeks · 1w"),
        ("months", "Months · 1mo"),
        ("years", "Years · 1y"),
        ("minutes", "Minutes · 30m"),
        ("seconds", "Seconds · 30s"),
    )

    CUSTOM_SCHEDULE_SUGGESTIONS = (
        {
            "label": "Manual only",
            "hint": "Start it yourself",
            "value": "",
            "unit": "hours",
            "icon": "fa-hand",
        },
        {
            "label": "Every 30 minutes",
            "hint": "Quick check-ins",
            "value": "30",
            "unit": "minutes",
            "icon": "fa-stopwatch",
        },
        {
            "label": "Every 4 hours",
            "hint": "Morning, midday, evening",
            "value": "4",
            "unit": "hours",
            "icon": "fa-mug-hot",
        },
        {
            "label": "Every day",
            "hint": "Daily rhythm",
            "value": "1",
            "unit": "days",
            "icon": "fa-sun",
        },
        {
            "label": "Every week",
            "hint": "Weekly review",
            "value": "1",
            "unit": "weeks",
            "icon": "fa-calendar-week",
        },
        {
            "label": "Every month",
            "hint": "Longer trends",
            "value": "1",
            "unit": "months",
            "icon": "fa-calendar-days",
        },
    )

    ENTRY_TYPE_HELP = (
        {
            "label": "Manual Text",
            "details": "Free text. Stays open until you finish with .done.",
        },
        {
            "label": "Manual Text (AI)",
            "details": "Free text with AI enabled on submit by default.",
        },
        {
            "label": "String",
            "details": "One text message per capture. Saves immediately after each message.",
        },
        {
            "label": "Bullet Points",
            "details": "One bullet point per message. Stays open until you finish with .done.",
        },
        {
            "label": "Bullet Points (AI)",
            "details": "Bullet points with AI enabled on submit by default. Bullet count is preserved.",
        },
        {
            "label": "Integer",
            "details": "Whole numbers only. Saves immediately after one valid value. AI is not available.",
        },
        {
            "label": "Float",
            "details": "Decimal numbers. Saves immediately after one valid value. AI is not available.",
        },
        {
            "label": "Boolean",
            "details": "Yes/no question. Saves immediately after a recognized boolean response. Accepts y, yes, true, done, ya, ye, on, 1 and n, no, false, off, 0. AI is not available.",
        },
        {
            "label": "Image",
            "details": "Reserved for image capture flow. Not fully built yet.",
        },
        {
            "label": "Video",
            "details": "Reserved for video capture flow. Not fully built yet.",
        },
        {
            "label": "Audio",
            "details": "Reserved for audio capture flow. Not fully built yet.",
        },
    )

    @classmethod
    def _split_schedule(
        cls, schedule_expression: str
    ) -> tuple[str, str, str, str, str]:
        value = str(schedule_expression or "").strip()
        daily_time = data_entry_gateway.parse_daily_time_expression(value)
        if daily_time is not None:
            return (
                "daily_time",
                "",
                "hours",
                f"{daily_time.hour:02d}",
                f"{daily_time.minute:02d}",
            )
        if not value:
            return "custom", "", "hours", "", ""
        interval_value, interval_unit = (
            data_entry_gateway.split_interval_schedule_expression(value)
        )
        if interval_value and interval_unit:
            return "custom", interval_value, interval_unit, "", ""
        return "custom", "", "hours", "", ""

    @classmethod
    def _resolve_schedule_expression(cls, request) -> str:
        direct = str(request.POST.get("schedule_expression") or "").strip()
        if direct:
            return direct

        mode = str(request.POST.get("schedule_mode") or "daily_time").strip()
        if mode == "daily_time":
            return data_entry_gateway.format_daily_time_expression(
                request.POST.get("schedule_hour"),
                request.POST.get("schedule_minute"),
            )
        return data_entry_gateway.format_interval_expression(
            request.POST.get("schedule_interval_value"),
            request.POST.get("schedule_interval_unit"),
        )

    @staticmethod
    def _resolve_window_hour(value):
        """Parse a schedule window hour value (0–23) or return None if blank/invalid."""
        text = str(value or "").strip()
        if not text:
            return None
        try:
            hour = int(text)
        except (ValueError, TypeError):
            return None
        if 0 <= hour <= 23:
            return hour
        return None

    @classmethod
    def _resolve_persist_configuration(cls, request, *, fallback_amount: int = 1):
        persist_enabled = bool(request.POST.get("persist_enabled") or "")
        if persist_enabled:
            persist_amount = data_entry_gateway.normalize_persist_amount(
                request.POST.get("persist_amount"),
                default=None,
            )
            if persist_amount is None:
                return (
                    False,
                    fallback_amount,
                    "Persist amount must be a whole number 0 or greater.",
                )
            return True, int(persist_amount), ""
        persist_amount = data_entry_gateway.normalize_persist_amount(
            request.POST.get("persist_amount"),
            default=fallback_amount,
        )
        if persist_amount is None:
            persist_amount = fallback_amount
        return False, int(persist_amount), ""

    @classmethod
    def build_context_for_user(cls, user, *, group=None):
        default_group = _normalize_legacy_gather_state(user)
        current_group = group or default_group
        garmin_integration = GarminIntegration.objects.filter(
            group=current_group
        ).first()
        if garmin_integration is not None:
            from core.integrations.garmin import _garmin_definitions_cache

            cache_key = f"garmin_defs_done_{garmin_integration.pk}"
            if cache_key not in _garmin_definitions_cache:
                ensure_default_garmin_definitions(garmin_integration)
                _garmin_definitions_cache.add(cache_key)
        latest_run_queryset = DataEntryRun.objects.filter(
            definition_id=OuterRef("pk")
        ).order_by("-scheduled_for", "-started_at", "-created_at")
        definitions = list(
            DataEntryDefinition.objects.filter(user=user, group=current_group)
            .select_related(
                "group",
                "group__opencode_session",
                "group__opencode_session__server",
                "opencode_session",
                "opencode_session__server",
            )
            .annotate(
                entry_count=Count("entries", distinct=True),
                run_count=Count("runs", distinct=True),
                queued_count=Count(
                    "runs",
                    filter=Q(runs__status=DataEntryRun.Status.SCHEDULED),
                    distinct=True,
                ),
                latest_run_scheduled_for=Subquery(
                    latest_run_queryset.values("scheduled_for")[:1]
                ),
                latest_run_started_at=Subquery(
                    latest_run_queryset.values("started_at")[:1]
                ),
                latest_run_created_at=Subquery(
                    latest_run_queryset.values("created_at")[:1]
                ),
            )
            .order_by("schedule_expression", "sort_order", "name")
        )
        gather_groups = _all_gather_groups_for_user(user, normalize_legacy=False)
        opencode_sessions = list(
            OpenCodeSessionLink.objects.filter(user=user, active=True)
            .select_related("server")
            .order_by("server__name", "name")
        )
        opencode_server_count = OpenCodeServer.objects.filter(
            user=user, active=True
        ).count()
        queued_counts_by_definition_id = {}
        for row in definitions:
            row.schedule_display = data_entry_gateway.describe_schedule_expression(
                row.schedule_expression
            )
            row.next_due_at = data_entry_gateway.next_due_at_for_definition(row)
            row.entry_count = int(getattr(row, "entry_count", 0) or 0)
            row.run_count = int(getattr(row, "run_count", 0) or 0)
            row.queued_count = int(getattr(row, "queued_count", 0) or 0)
            queued_counts_by_definition_id[row.id] = row.queued_count
            (
                row.schedule_mode,
                row.schedule_interval_value,
                row.schedule_interval_unit,
                row.schedule_hour_value,
                row.schedule_minute_value,
            ) = cls._split_schedule(row.schedule_expression)
            row.persist_enabled = data_entry_gateway.definition_persist_enabled(row)
            row.persist_amount = data_entry_gateway.definition_persist_amount(row)
            row.ocr_supported = data_entry_gateway.entry_type_supports_ocr(
                row.entry_type
            )
            row.ocr_enabled = data_entry_gateway.definition_ocr_enabled(row)
            row.opencode = data_entry_gateway.definition_opencode_config(row)
            row.opencode_supported = (
                data_entry_gateway.entry_type_supports_opencode_attachment_ingest(
                    row.entry_type
                )
            )
            row.opencode_enabled = bool(row.opencode)
            row.opencode_mode = str(
                (row.opencode or {}).get("mode") or data_entry_gateway.ADAPTER_MODE_LIVE
            )
            row.opencode_source = str((row.opencode or {}).get("source") or "")
            row.display_capsules = list(
                (row.settings or {}).get("display_capsules") or []
            )
        # Mark which definitions share a schedule so the template can show reorder buttons.
        from collections import Counter

        schedule_counts = Counter(
            d.schedule_expression for d in definitions if d.schedule_expression
        )
        for row in definitions:
            row.has_schedule_siblings = bool(
                row.schedule_expression and schedule_counts[row.schedule_expression] > 1
            )
        recent_runs = list(
            DataEntryRun.objects.filter(user=user)
            .filter(definition__group=current_group)
            .select_related("definition", "entry")
            .order_by("-updated_at")[:20]
        )
        for run in recent_runs:
            run.schedule_differs = (
                run.scheduled_for is not None
                and abs((run.started_at - run.scheduled_for).total_seconds()) > 60
            )
            adherence_seconds = None
            try:
                adherence_seconds = run.entry.stats.get("adherence_seconds")
            except Exception:
                pass
            if adherence_seconds is None and run.scheduled_for and run.completed_at:
                adherence_seconds = round(
                    (run.completed_at - run.scheduled_for).total_seconds()
                )
            run.adherence_display = _format_adherence(adherence_seconds)
        active_run = (
            DataEntryRun.objects.filter(
                user=user,
                definition__group=current_group,
                status__in=data_entry_gateway.ACTIVE_RUN_STATUSES,
            )
            .select_related("definition")
            .order_by("-updated_at")
            .first()
        )
        if active_run is not None:
            active_run.definition.queued_count = queued_counts_by_definition_id.get(
                active_run.definition_id,
                0,
            )
        from core.models import UserGatewayProfile

        gateway_profile, _ = UserGatewayProfile.objects.get_or_create(user=user)
        return {
            "definitions": definitions,
            "current_group": current_group,
            "current_group_is_default": (
                str(current_group.normalized_name or "").strip().lower()
                == DEFAULT_GATHER_GROUP_SLUG
            ),
            "group_count": len(gather_groups),
            "recent_runs": recent_runs,
            "active_run": active_run,
            "schedule_examples": ("15m", "2h", "1d", "hourly", "daily"),
            "schedule_units": cls.SCHEDULE_UNIT_CHOICES,
            "schedule_suggestions": cls.CUSTOM_SCHEDULE_SUGGESTIONS,
            "entry_type_choices": DataEntryDefinition.EntryType.choices,
            "gather_groups": gather_groups,
            "opencode_sessions": opencode_sessions,
            "opencode_server_count": opencode_server_count,
            "prompt_help_text": data_entry_gateway.PROMPT_HELP_TEXT,
            "adapter_mode_choices": data_entry_gateway.ADAPTER_MODE_CHOICES,
            "entry_type_help": cls.ENTRY_TYPE_HELP,
            "gateway_profile": gateway_profile,
            "current_group_is_garmin": garmin_integration is not None,
            "current_group_source_label": "Garmin Connect"
            if garmin_integration
            else "",
            "now": timezone.now(),
        }

    def _group_for_request(self, request, *, group_id=None):
        if group_id:
            return get_object_or_404(DataEntryGroup, id=group_id, user=request.user)
        group_id = str(request.POST.get("current_group_id") or "").strip()
        if not group_id:
            return _ensure_default_gather_group(request.user)
        return get_object_or_404(DataEntryGroup, id=group_id, user=request.user)

    def _redirect_for_group(self, group):
        if group is None:
            return redirect("data_entry_settings")
        return redirect("data_entry_group_settings", group_id=group.id)

    def _context(self, request, *, group=None):
        resolved_group = group or self._group_for_request(request)
        context = self.build_context_for_user(request.user, group=resolved_group)
        context["page_url"] = reverse(
            "data_entry_group_settings", kwargs={"group_id": resolved_group.id}
        )
        context["group_picker_url"] = reverse("data_entry_group_index")
        return context

    def _root_get(self, request):
        groups = _all_gather_groups_for_user(request.user)
        default_group = next(
            (
                row
                for row in groups
                if str(row.normalized_name or "").strip().lower()
                == DEFAULT_GATHER_GROUP_SLUG
            ),
            None,
        ) or _ensure_default_gather_group(request.user)
        if len(groups) == 1 and int(groups[0].id) == int(default_group.id):
            return redirect("data_entry_group_settings", group_id=default_group.id)
        return render(
            request,
            "pages/data-entry-groups.html",
            {
                "gather_groups": groups,
                "default_group_id": int(default_group.id),
                "modules_agents_url": reverse("modules_agents_settings"),
            },
        )

    def get(self, request, *args, **kwargs):
        group_id = str(kwargs.get("group_id") or "").strip()
        if not group_id:
            return self._root_get(request)
        group = get_object_or_404(DataEntryGroup, id=group_id, user=request.user)
        template_name = (
            self.partial_template_name
            if getattr(request, "htmx", False)
            else self.template_name
        )
        return render(request, template_name, self._context(request, group=group))

    def _notify_response(self, request, responses, *, level=messages.INFO):
        message_text = "\n".join(str(line) for line in responses if str(line).strip())
        level_name = messages.DEFAULT_TAGS.get(level, "info")
        response = render(
            request,
            "partials/toast-stack.html",
            {
                "toast_messages": [
                    {
                        "message": message_text,
                        "tags": level_name,
                    }
                ],
                "oob": True,
            },
        )
        response["HX-Trigger"] = json.dumps({"gatherersChanged": True})
        return response

    def _emit_result(self, request, result, *, level=messages.INFO, notify_xmpp=False):
        if notify_xmpp:
            async_to_sync(data_entry_gateway.notify_xmpp_user)(
                request.user,
                result.responses,
            )
        if getattr(request, "htmx", False):
            return self._notify_response(request, result.responses, level=level)
        for line in result.responses:
            messages.add_message(request, level, line)
        group = self._group_for_request(request)
        return self._redirect_for_group(group)

    def post(self, request, *args, **kwargs):
        action = str(request.POST.get("action") or "").strip()
        current_group = self._group_for_request(
            request,
            group_id=str(kwargs.get("group_id") or "").strip() or None,
        )
        schedule_mode = str(request.POST.get("schedule_mode") or "daily_time").strip()
        daily_time_selected = schedule_mode == "daily_time"
        interval_value_entered = str(
            request.POST.get("schedule_interval_value") or ""
        ).strip()

        if action == "group_create":
            name = " ".join(str(request.POST.get("name") or "").strip().split())
            normalized_name = _normalize_gather_group_name(name)
            if not normalized_name:
                messages.error(request, "Group name is required.")
                return redirect("data_entry_group_index")
            group, created = DataEntryGroup.objects.get_or_create(
                user=request.user,
                normalized_name=normalized_name,
                defaults={
                    "name": name,
                },
            )
            if created:
                messages.success(request, f"Created gather group '{group.name}'.")
            else:
                messages.info(request, f"Using existing gather group '{group.name}'.")
            return redirect("data_entry_group_index")

        if action == "definition_create":
            schedule_expression = self._resolve_schedule_expression(request)
            persist_enabled, persist_amount, persist_error = (
                self._resolve_persist_configuration(
                    request,
                    fallback_amount=1,
                )
            )
            if daily_time_selected and not schedule_expression:
                if getattr(request, "htmx", False):
                    return self._notify_response(
                        request,
                        ["Enter a valid daily time."],
                        level=messages.ERROR,
                    )
                messages.error(request, "Enter a valid daily time.")
                return self._redirect_for_group(current_group)
            if (
                (not daily_time_selected)
                and interval_value_entered
                and not schedule_expression
            ):
                if getattr(request, "htmx", False):
                    return self._notify_response(
                        request,
                        ["Enter a valid custom interval."],
                        level=messages.ERROR,
                    )
                messages.error(request, "Enter a valid custom interval.")
                return self._redirect_for_group(current_group)
            if persist_error:
                if getattr(request, "htmx", False):
                    return self._notify_response(
                        request,
                        [persist_error],
                        level=messages.ERROR,
                    )
                messages.error(request, persist_error)
                return self._redirect_for_group(current_group)
            result = async_to_sync(data_entry_gateway.create_definition)(
                request.user,
                name=str(request.POST.get("name") or "").strip(),
                entry_type=str(request.POST.get("entry_type") or "").strip(),
                group=current_group,
                schedule_expression=schedule_expression,
                description=str(request.POST.get("description") or "").strip(),
                default_prompt=str(request.POST.get("default_prompt") or "").strip(),
                default_ai_enabled=bool(request.POST.get("default_ai_enabled") or ""),
                persist_enabled=persist_enabled,
                persist_amount=persist_amount,
                ocr_enabled=bool(request.POST.get("ocr_enabled") or ""),
            )
            return self._emit_result(request, result)

        if action == "definition_toggle":
            definition = get_object_or_404(
                DataEntryDefinition,
                id=request.POST.get("definition_id"),
                user=request.user,
            )
            definition.active = not bool(definition.active)
            definition.save(update_fields=["active", "updated_at"])
            return self._emit_result(
                request,
                data_entry_gateway.DataEntryActionResult(
                    handled=True,
                    responses=[
                        f"{'Enabled' if definition.active else 'Disabled'} '{definition.name}'."
                    ],
                ),
            )

        if action == "definition_defaults":
            definition = get_object_or_404(
                DataEntryDefinition,
                id=request.POST.get("definition_id"),
                user=request.user,
            )
            group = current_group
            group_id = str(request.POST.get("group_id") or "").strip()
            if group_id:
                group = get_object_or_404(
                    DataEntryGroup,
                    id=group_id,
                    user=request.user,
                )
            opencode_session = None
            opencode_session_id = str(
                request.POST.get("opencode_session_link_id") or ""
            ).strip()
            if opencode_session_id:
                opencode_session = get_object_or_404(
                    OpenCodeSessionLink,
                    id=opencode_session_id,
                    user=request.user,
                )
            schedule_expression = self._resolve_schedule_expression(request)
            persist_enabled, persist_amount, persist_error = (
                self._resolve_persist_configuration(
                    request,
                    fallback_amount=data_entry_gateway.definition_persist_amount(
                        definition
                    ),
                )
            )
            if daily_time_selected and not schedule_expression:
                if getattr(request, "htmx", False):
                    return self._notify_response(
                        request,
                        ["Enter a valid daily time."],
                        level=messages.ERROR,
                    )
                messages.error(request, "Enter a valid daily time.")
                return self._redirect_for_group(current_group)
            if (
                (not daily_time_selected)
                and interval_value_entered
                and not schedule_expression
            ):
                if getattr(request, "htmx", False):
                    return self._notify_response(
                        request,
                        ["Enter a valid custom interval."],
                        level=messages.ERROR,
                    )
                messages.error(request, "Enter a valid custom interval.")
                return self._redirect_for_group(current_group)
            if schedule_expression and (
                data_entry_gateway.parse_schedule_expression(schedule_expression)
                is None
            ):
                if getattr(request, "htmx", False):
                    return self._notify_response(
                        request,
                        [
                            "Unknown schedule. Try a daily time or a custom interval like every 4 hours."
                        ],
                        level=messages.ERROR,
                    )
                messages.error(
                    request,
                    "Unknown schedule. Try a daily time or a custom interval like every 4 hours.",
                )
                return self._redirect_for_group(current_group)
            if persist_error:
                if getattr(request, "htmx", False):
                    return self._notify_response(
                        request,
                        [persist_error],
                        level=messages.ERROR,
                    )
                messages.error(request, persist_error)
                return self._redirect_for_group(current_group)
            definition.schedule_expression = schedule_expression
            definition.default_ai_enabled = bool(
                request.POST.get("default_ai_enabled") or ""
            ) and data_entry_gateway.entry_type_supports_ai(definition.entry_type)
            definition.default_prompt = str(
                request.POST.get("default_prompt") or ""
            ).strip()
            definition.description = str(request.POST.get("description") or "").strip()
            definition.group = group
            definition.opencode_session = opencode_session
            definition.settings = data_entry_gateway.definition_settings_with_persist(
                definition.settings,
                persist_enabled=persist_enabled,
                persist_amount=persist_amount,
            )
            definition.settings = data_entry_gateway.definition_settings_with_ocr(
                definition.settings,
                enabled=(
                    bool(request.POST.get("ocr_enabled") or "")
                    and data_entry_gateway.entry_type_supports_ocr(
                        definition.entry_type
                    )
                ),
            )
            definition.settings = data_entry_gateway.definition_settings_with_opencode(
                definition.settings,
                enabled=(
                    definition.entry_type == DataEntryDefinition.EntryType.STRING
                    and bool(request.POST.get("opencode_enabled") or "")
                    and bool(opencode_session or (group and group.opencode_session_id))
                ),
                base_url="",
                session_id="",
                username="",
                password="",
                mode=str(request.POST.get("opencode_mode") or "").strip(),
            )
            definition.schedule_window_start = self._resolve_window_hour(
                request.POST.get("schedule_window_start")
            )
            definition.schedule_window_end = self._resolve_window_hour(
                request.POST.get("schedule_window_end")
            )
            definition.save(
                update_fields=[
                    "schedule_expression",
                    "default_ai_enabled",
                    "default_prompt",
                    "description",
                    "group",
                    "opencode_session",
                    "settings",
                    "schedule_window_start",
                    "schedule_window_end",
                    "updated_at",
                ]
            )
            return self._emit_result(
                request,
                data_entry_gateway.DataEntryActionResult(
                    handled=True,
                    responses=[f"Updated defaults for '{definition.name}'."],
                ),
            )

        if action == "definition_clear_context":
            definition = get_object_or_404(
                DataEntryDefinition,
                id=request.POST.get("definition_id"),
                user=request.user,
            )
            try:
                session_link, session_id = async_to_sync(
                    data_entry_gateway.clear_definition_opencode_context
                )(definition)
            except Exception as exc:
                if getattr(request, "htmx", False):
                    return self._notify_response(
                        request,
                        [f"Could not clear OpenCode context: {exc}"],
                        level=messages.ERROR,
                    )
                messages.error(request, f"Could not clear OpenCode context: {exc}")
                return self._redirect_for_group(current_group)
            link_name = str(getattr(session_link, "name", "") or "").strip()
            session_label = link_name or session_id
            return self._emit_result(
                request,
                data_entry_gateway.DataEntryActionResult(
                    handled=True,
                    responses=[
                        f"Cleared OpenCode context for '{definition.name}'.",
                        f"Now linked to fresh session '{session_label}'.",
                    ],
                ),
            )

        if action == "start_now":
            definition = get_object_or_404(
                DataEntryDefinition,
                id=request.POST.get("definition_id"),
                user=request.user,
            )
            result = async_to_sync(data_entry_gateway.start_run)(
                request.user,
                name=definition.name,
                service="xmpp",
                channel_identifier=data_entry_gateway.xmpp_jid_for_user(request.user),
                sender_identifier=data_entry_gateway.xmpp_jid_for_user(request.user),
            )
            level = messages.SUCCESS
            if any("already active" in str(line).lower() for line in result.responses):
                level = messages.WARNING
            return self._emit_result(request, result, level=level, notify_xmpp=True)

        if action == "dismiss_scheduled":
            definition = get_object_or_404(
                DataEntryDefinition,
                id=request.POST.get("definition_id"),
                user=request.user,
            )
            result = async_to_sync(data_entry_gateway.dismiss_scheduled_runs)(
                request.user,
                definition=definition,
            )
            return self._emit_result(request, result, notify_xmpp=True)

        if action == "definition_delete":
            definition = get_object_or_404(
                DataEntryDefinition,
                id=request.POST.get("definition_id"),
                user=request.user,
            )
            result = async_to_sync(data_entry_gateway.delete_definition)(
                request.user,
                name=definition.name,
            )
            return self._emit_result(
                request, result, level=messages.WARNING, notify_xmpp=True
            )

        if action == "definition_purge_records":
            definition = get_object_or_404(
                DataEntryDefinition,
                id=request.POST.get("definition_id"),
                user=request.user,
            )
            result = async_to_sync(data_entry_gateway.purge_definition_records)(
                request.user,
                name=definition.name,
            )
            return self._emit_result(request, result, level=messages.WARNING)

        if action == "stop_all":
            definition = get_object_or_404(
                DataEntryDefinition,
                id=request.POST.get("definition_id"),
                user=request.user,
            )
            result = async_to_sync(data_entry_gateway.stop_all_runs)(
                request.user,
                name=definition.name,
            )
            return self._emit_result(request, result, notify_xmpp=True)

        if action == "cancel_active":
            result = async_to_sync(data_entry_gateway.cancel_run)(request.user)
            return self._emit_result(request, result, notify_xmpp=True)

        if action == "run_active_adapter":
            result = async_to_sync(data_entry_gateway.run_active_adapter)(request.user)
            return self._emit_result(request, result, notify_xmpp=False)

        if action == "definition_reorder":
            definition = get_object_or_404(
                DataEntryDefinition,
                id=request.POST.get("definition_id"),
                user=request.user,
            )
            direction = str(request.POST.get("direction") or "").strip()
            siblings = list(
                DataEntryDefinition.objects.filter(
                    user=request.user,
                    schedule_expression=definition.schedule_expression,
                )
                .exclude(schedule_expression="")
                .order_by("sort_order", "name")
            )
            idx = next(
                (i for i, d in enumerate(siblings) if d.id == definition.id), None
            )
            if idx is not None and direction == "up" and idx > 0:
                swap = siblings[idx - 1]
                definition.sort_order, swap.sort_order = (
                    swap.sort_order,
                    definition.sort_order,
                )
                # Ensure distinct values if they're equal
                if definition.sort_order == swap.sort_order:
                    definition.sort_order = idx - 1
                    swap.sort_order = idx
                definition.save(update_fields=["sort_order", "updated_at"])
                swap.save(update_fields=["sort_order", "updated_at"])
            elif idx is not None and direction == "down" and idx < len(siblings) - 1:
                swap = siblings[idx + 1]
                definition.sort_order, swap.sort_order = (
                    swap.sort_order,
                    definition.sort_order,
                )
                if definition.sort_order == swap.sort_order:
                    definition.sort_order = idx + 1
                    swap.sort_order = idx
                definition.save(update_fields=["sort_order", "updated_at"])
                swap.save(update_fields=["sort_order", "updated_at"])
            return self._emit_result(
                request,
                data_entry_gateway.DataEntryActionResult(
                    handled=True,
                    responses=[f"Reordered '{definition.name}'."],
                ),
            )

        if action == "gateway_preferences":
            from core.models import UserGatewayProfile

            profile, _ = UserGatewayProfile.objects.get_or_create(user=request.user)
            profile.elitist_mode = request.POST.get("elitist_mode") == "1"
            profile.show_expert_tips = request.POST.get("show_expert_tips") == "1"
            profile.save(
                update_fields=["elitist_mode", "show_expert_tips", "updated_at"]
            )
            return self._emit_result(
                request,
                data_entry_gateway.DataEntryActionResult(
                    handled=True,
                    responses=["Gateway preferences saved."],
                ),
            )

        if action == "definition_convert":
            definition = get_object_or_404(
                DataEntryDefinition,
                id=request.POST.get("definition_id"),
                user=request.user,
            )
            new_type = str(request.POST.get("new_type") or "").strip()
            try:
                default_level = float(request.POST.get("default_level") or 0)
            except (TypeError, ValueError):
                default_level = 0.0
            single_mode = request.POST.get("single_mode") == "1"
            result = async_to_sync(data_entry_gateway.convert_definition_type)(
                request.user,
                name=definition.name,
                new_type=new_type,
                default_level=default_level,
                single_mode=single_mode,
            )
            return self._emit_result(request, result)

        if getattr(request, "htmx", False):
            return self._notify_response(
                request,
                ["Unknown action."],
                level=messages.ERROR,
            )
        messages.error(request, "Unknown action.")
        return self._redirect_for_group(current_group)


class DataEntryDataPage(LoginRequiredMixin, View):
    template_name = "pages/data-entry-data.html"
    partial_template_name = "partials/gatherers/data-page-shell.html"

    def _context(self, request, *, group):
        query = str(request.GET.get("q") or "").strip()
        selected_definition_id = str(request.GET.get("definition") or "").strip()
        page_number = _safe_page_number(request.GET.get("page") or 1)
        entries, page_obj = _entries_for_group(
            request.user,
            group,
            query=query,
            definition_id=selected_definition_id,
            page_number=page_number,
        )
        definitions = list(
            DataEntryDefinition.objects.filter(user=request.user, group=group)
            .order_by("name")
            .values("id", "name")
        )
        page_url = reverse("data_entry_group_data", kwargs={"group_id": group.id})
        pagination = _build_simple_pagination(
            page_obj,
            base_url=page_url,
            query_state={
                "q": query,
                "definition": selected_definition_id,
            },
        )
        return {
            "current_group": group,
            "page_url": page_url,
            "settings_url": reverse(
                "data_entry_group_settings", kwargs={"group_id": group.id}
            ),
            "search_query": query,
            "definition_rows": definitions,
            "selected_definition_id": selected_definition_id,
            "entries": entries,
            "entries_pagination": pagination,
        }

    def get(self, request, *args, **kwargs):
        group = get_object_or_404(
            DataEntryGroup, id=kwargs.get("group_id"), user=request.user
        )
        template_name = (
            self.partial_template_name
            if getattr(request, "htmx", False)
            else self.template_name
        )
        return render(request, template_name, self._context(request, group=group))

    def _notify_response(
        self, request, message_text, *, level=messages.INFO, refresh=False
    ):
        level_name = messages.DEFAULT_TAGS.get(level, "info")
        response = render(
            request,
            "partials/toast-stack.html",
            {
                "toast_messages": [
                    {
                        "message": str(message_text or ""),
                        "tags": level_name,
                    }
                ],
                "oob": True,
            },
        )
        if refresh:
            response["HX-Trigger"] = json.dumps({"dataChanged": True})
        return response

    def _respond(
        self, request, group, message_text, *, level=messages.INFO, refresh=False
    ):
        if getattr(request, "htmx", False):
            return self._notify_response(
                request,
                message_text,
                level=level,
                refresh=refresh,
            )
        messages.add_message(request, level, message_text)
        return redirect("data_entry_group_data", group_id=group.id)

    def post(self, request, *args, **kwargs):
        group = get_object_or_404(
            DataEntryGroup, id=kwargs.get("group_id"), user=request.user
        )
        action = str(request.POST.get("action") or "").strip()
        if action == "tag_entry":
            entry = get_object_or_404(
                DataEntryEntry.objects.select_related("definition"),
                id=request.POST.get("entry_id"),
                user=request.user,
                definition__group=group,
            )
            name = " ".join(str(request.POST.get("tag_name") or "").strip().split())
            normalized = _normalize_data_tag_name(name)
            if not normalized:
                return self._respond(
                    request,
                    group,
                    "Tag name is required.",
                    level=messages.ERROR,
                )
            variant = str(
                request.POST.get("content_variant")
                or DataEntryEntryTag.ContentVariant.ORIGINAL
            ).strip()
            if variant not in {
                DataEntryEntryTag.ContentVariant.ORIGINAL,
                DataEntryEntryTag.ContentVariant.TRANSFORMED,
            }:
                variant = DataEntryEntryTag.ContentVariant.ORIGINAL
            if (
                variant == DataEntryEntryTag.ContentVariant.TRANSFORMED
                and not str(entry.transformed_text or "").strip()
            ):
                return self._respond(
                    request,
                    group,
                    "AI output is not available for that record.",
                    level=messages.ERROR,
                )
            DataEntryEntryTag.objects.update_or_create(
                user=request.user,
                normalized_name=normalized,
                defaults={
                    "entry": entry,
                    "name": name,
                    "content_variant": variant,
                },
            )
            return self._respond(
                request,
                group,
                f"Saved tag '{name}'.",
                refresh=True,
            )
        if action == "update_entry":
            entry = get_object_or_404(
                DataEntryEntry.objects.select_related("definition", "run"),
                id=request.POST.get("entry_id"),
                user=request.user,
                definition__group=group,
            )
            original_text = _clean_entry_text(request.POST.get("original_text"))
            if not original_text:
                return self._respond(
                    request,
                    group,
                    "Original data cannot be empty.",
                    level=messages.ERROR,
                )

            if data_entry_gateway.entry_type_supports_ai(entry.definition.entry_type):
                transformed_text = (
                    _clean_entry_text(request.POST.get("transformed_text"))
                    or original_text
                )
            else:
                transformed_text = original_text

            try:
                structured_payload = _updated_payload_for_entry(
                    entry,
                    original_text=original_text,
                    transformed_text=transformed_text,
                )
            except ValueError as exc:
                return self._respond(
                    request,
                    group,
                    str(exc),
                    level=messages.ERROR,
                )

            entry.original_text = original_text
            entry.transformed_text = transformed_text
            entry.structured_payload = structured_payload
            entry.save(
                update_fields=[
                    "original_text",
                    "transformed_text",
                    "structured_payload",
                    "updated_at",
                ]
            )
            return self._respond(
                request,
                group,
                "Updated gather data.",
                refresh=True,
            )
        if action == "delete_tag":
            tag = get_object_or_404(
                DataEntryEntryTag.objects.select_related("entry", "entry__definition"),
                id=request.POST.get("tag_id"),
                user=request.user,
                entry__definition__group=group,
            )
            tag_name = str(tag.name or "").strip()
            tag.delete()
            return self._respond(
                request,
                group,
                f"Removed tag '{tag_name}'.",
                refresh=True,
            )
        return self._respond(
            request,
            group,
            "Unknown action.",
            level=messages.ERROR,
        )


class GatherGraphsPage(LoginRequiredMixin, View):
    template_name = "pages/gather-graphs.html"

    def get(self, request):
        return render(
            request,
            self.template_name,
            {
                "launcher_widget_url": reverse("gather_graphs_launcher_widget"),
                "viewer_widget_url": reverse("gather_graphs_viewer_widget"),
                "setup_widget_url": reverse("gather_graphs_setup_widget"),
                "gather_asset_version": GATHER_ASSET_VERSION,
            },
        )


class GatherGraphsLauncherWidget(LoginRequiredMixin, View):
    def get(self, request):
        definitions = _numeric_definitions_for_user(request.user)
        default_definition = definitions[0] if definitions else None
        default_chart_url = ""
        default_definition_id = ""
        if default_definition is not None:
            default_definition_id = str(default_definition.id)
            default_chart_url = (
                f"{reverse('gather_graphs_chart_widget')}"
                f"?definition={default_definition.id}&chart=line&range=90d"
            )
        return render(
            request,
            "mixins/wm/widget.html",
            {
                "title": "Graphs",
                "unique": f"gather-graphs-launcher-{request.user.id}-{uuid.uuid4().hex[:8]}",
                "window_content": "partials/gather-graphs-launcher-widget.html",
                "widget_icon": "fa-solid fa-chart-line",
                "widget_options": 'gs-w="5" gs-h="7" gs-x="0" gs-y="0"',
                "definitions": definitions,
                "default_definition_id": default_definition_id,
                "default_chart_url": default_chart_url,
                "viewer_widget_url": reverse("gather_graphs_viewer_widget"),
                "setup_widget_url": reverse("gather_graphs_setup_widget"),
                "manage_widget_url": reverse("gather_graphs_manage_widget"),
                "create_widget_url": reverse("gather_graphs_create_widget"),
                "graphs_page_url": reverse("gather_graphs"),
                "graph_types": GRAPH_TYPE_DEFINITIONS,
                "widget_script_srcs": [
                    _versioned_gather_asset("js/gather-graphs-widgets.js")
                ],
                "range_options": GRAPH_RANGE_OPTIONS,
            },
        )


class GatherGraphsSetupWidget(LoginRequiredMixin, View):
    def get(self, request):
        context = {
            "manage_widget_url": reverse("gather_graphs_manage_widget"),
            "create_widget_url": reverse("gather_graphs_create_widget"),
        }
        if getattr(request, "htmx", False) or request.GET.get("fragment"):
            return render(request, "partials/gather-graphs-setup-widget.html", context)
        return render(
            request,
            "mixins/wm/widget.html",
            {
                "title": "Setup",
                "unique": f"gather-setup-{request.user.id}-{uuid.uuid4().hex[:8]}",
                "window_content": "partials/gather-graphs-setup-widget.html",
                "widget_icon": "fa-solid fa-sliders",
                "widget_options": 'gs-w="4" gs-h="5" gs-x="8" gs-y="5"',
                **context,
            },
        )


class GatherGraphsCreateWidget(LoginRequiredMixin, View):
    def get(self, request):
        context = DataEntrySettingsPage.build_context_for_user(request.user)
        if request.GET.get("spawn"):
            return render(
                request,
                "mixins/wm/widget.html",
                {
                    "title": "Add gatherer",
                    "unique": f"gather-create-{request.user.id}-{uuid.uuid4().hex[:8]}",
                    "window_content": "partials/gather-graphs-create-widget.html",
                    "widget_icon": "fa-solid fa-plus",
                    "widget_options": 'gs-w="6" gs-h="8" gs-x="0" gs-y="10"',
                    "entry_type_choices": context["entry_type_choices"],
                    "prompt_help_text": context["prompt_help_text"],
                    "schedule_suggestions": context["schedule_suggestions"],
                    "schedule_units": context["schedule_units"],
                    "widget_script_srcs": [
                        _versioned_gather_asset("js/gather-setup-widgets.js")
                    ],
                },
            )
        return render(
            request,
            "mixins/wm/widget.html",
            {
                "title": "Add gatherer",
                "unique": f"gather-create-{request.user.id}-{uuid.uuid4().hex[:8]}",
                "window_content": "partials/gather-graphs-create-widget.html",
                "widget_icon": "fa-solid fa-plus",
                "widget_options": 'gs-w="6" gs-h="8" gs-x="0" gs-y="10"',
                "entry_type_choices": context["entry_type_choices"],
                "prompt_help_text": context["prompt_help_text"],
                "schedule_suggestions": context["schedule_suggestions"],
                "schedule_units": context["schedule_units"],
                "widget_script_srcs": [
                    _versioned_gather_asset("js/gather-setup-widgets.js")
                ],
            },
        )


class GatherGraphsManageWidget(LoginRequiredMixin, View):
    def get(self, request):
        context = DataEntrySettingsPage.build_context_for_user(request.user)
        ctx = {
            "definitions": context["definitions"],
            "active_run": context["active_run"],
            "gather_page_url": reverse("data_entry_settings"),
        }
        if request.GET.get("spawn"):
            return render(
                request,
                "mixins/wm/widget.html",
                {
                    **ctx,
                    "title": "Manage gatherers",
                    "unique": f"gather-manage-{request.user.id}-{uuid.uuid4().hex[:8]}",
                    "window_content": "partials/gather-graphs-manage-widget.html",
                    "widget_icon": "fa-solid fa-list-check",
                    "widget_options": 'gs-w="6" gs-h="8" gs-x="6" gs-y="10"',
                },
            )
        if getattr(request, "htmx", False) or request.GET.get("fragment"):
            return render(request, "partials/gather-graphs-manage-widget.html", ctx)
        return render(
            request,
            "mixins/wm/widget.html",
            {
                **ctx,
                "title": "Manage gatherers",
                "unique": f"gather-manage-{request.user.id}-{uuid.uuid4().hex[:8]}",
                "window_content": "partials/gather-graphs-manage-widget.html",
                "widget_icon": "fa-solid fa-list-check",
                "widget_options": 'gs-w="6" gs-h="8" gs-x="6" gs-y="10"',
            },
        )


class GatherGraphsViewerWidget(LoginRequiredMixin, View):
    def get(self, request):
        range_key, start, end, range_notice = _bounded_graph_range(
            str(request.GET.get("range") or "90d"),
            str(request.GET.get("from") or ""),
            str(request.GET.get("to") or ""),
        )
        entries = list(
            DataEntryEntry.objects.filter(user=request.user)
            .select_related("definition")
            .order_by("-created_at")[:50]
        )
        if start is not None:
            entries = [row for row in entries if row.created_at >= start]
        if end is not None:
            entries = [row for row in entries if row.created_at <= end]
        viewer_rows = []
        for row in entries:
            display_value = _graph_value_for_entry(row)
            if display_value is None:
                payload = dict(row.structured_payload or {})
                values = payload.get("values") or []
                if values:
                    display_value = values[-1].get("value")
            if display_value is None:
                display_value = row.transformed_text or row.original_text
            if isinstance(display_value, float):
                display_value = f"{display_value:g}"
            viewer_rows.append(
                {
                    "definition_name": row.definition.name,
                    "display_value": display_value,
                    "created_at": row.created_at,
                }
            )
        return render(
            request,
            "mixins/wm/widget.html",
            {
                "title": "Live data",
                "unique": f"gather-data-viewer-{request.user.id}-{uuid.uuid4().hex[:8]}",
                "window_content": "partials/gather-graphs-viewer-widget.html",
                "widget_icon": "fa-solid fa-table",
                "widget_options": 'gs-w="8" gs-h="5" gs-x="4" gs-y="0"',
                "entries": viewer_rows,
                "range_key": range_key,
                "range_label": _range_label(range_key),
                "range_notice": range_notice,
                "gather_graph_ws_token": _gather_graph_ws_token(request.user),
                "widget_script_srcs": [
                    _versioned_gather_asset("js/gather-graphs-live.js")
                ],
            },
        )


class GatherGraphsChartWidget(LoginRequiredMixin, View):
    def _build_context(self, request):
        definitions = _numeric_definitions_for_user(request.user)
        selected_definition = None
        params = _request_chart_params(request)
        raw_definition = params["definition"]
        if raw_definition:
            selected_definition = next(
                (row for row in definitions if str(row.id) == raw_definition),
                None,
            )
        if selected_definition is None and definitions:
            selected_definition = definitions[0]

        graph_type = params["chart"]
        graph_spec = _graph_type_definition(graph_type)
        range_key = params["range"]
        from_iso = params["from_iso"]
        to_iso = params["to_iso"]
        field_key = params["field"]

        chart_payload = {
            "labels": [],
            "values": [],
            "title": "Choose a numeric gatherer",
            "graph_type": graph_spec["key"],
            "chart_kind": graph_spec["chart_js_type"],
            "fill": bool(graph_spec["fill"]),
            "definition_id": str(getattr(selected_definition, "id", "") or ""),
            "range_key": range_key,
            "from_iso": from_iso,
            "to_iso": to_iso,
            "field_key": field_key,
            "range_label": _range_label(range_key),
            "range_notice": "",
            "earliest_label": "",
            "latest_label": "",
            "sample_notice": "",
            "history_notice": str(getattr(request, "_garmin_history_notice", "") or ""),
        }
        graph_fields = []
        selected_graph_field = {}
        garmin_integration = None
        if selected_definition is not None:
            garmin_integration = getattr(
                getattr(selected_definition, "group", None),
                "garmin_integration",
                None,
            )
            graph_fields = _graph_fields_for_definition(selected_definition)
            selected_graph_field = _graph_field_for_definition(
                selected_definition,
                field_key,
            )
            normalized_range, start, end, range_notice = _bounded_graph_range(
                range_key,
                from_iso,
                to_iso,
            )
            normalized_range, start, end, points, sampled = (
                _numeric_points_for_definition(
                    selected_definition,
                    range_key=normalized_range,
                    from_iso=start.isoformat() if start is not None else "",
                    to_iso=end.isoformat() if end is not None else "",
                    field_key=str(selected_graph_field.get("key") or field_key),
                )
            )
            graph_spec, labels, values = _graph_payload_for_type(
                points,
                graph_type=graph_type,
            )
            selected_label = str(selected_graph_field.get("label") or "").strip()
            earliest_label = _format_chart_edge_label(points[0]["ts"]) if points else ""
            latest_label = _format_chart_edge_label(points[-1]["ts"]) if points else ""
            if (
                not points
                and str((selected_definition.settings or {}).get("source") or "")
                == "garmin"
            ):
                latest_available = _latest_garmin_sample_at(selected_definition)
                if latest_available is not None:
                    chart_payload["range_notice"] = (
                        f"No Garmin samples fall inside {_range_label(normalized_range).lower()}. "
                        f"Latest available sample: {_format_chart_edge_label(latest_available)}."
                    )
            chart_payload.update(
                {
                    "labels": labels,
                    "values": values,
                    "title": (
                        f"{selected_definition.name} - {selected_label}"
                        if selected_label
                        else selected_definition.name
                    ),
                    "graph_type": graph_spec["key"],
                    "chart_kind": graph_spec["chart_js_type"],
                    "fill": bool(graph_spec["fill"]),
                    "definition_id": str(selected_definition.id),
                    "range_key": normalized_range,
                    "from_iso": start.isoformat() if start is not None else "",
                    "to_iso": end.isoformat() if end is not None else "",
                    "point_count": len(points),
                    "field_key": str(selected_graph_field.get("key") or ""),
                    "range_label": _range_label(normalized_range),
                    "range_notice": chart_payload.get("range_notice") or range_notice,
                    "earliest_label": earliest_label,
                    "latest_label": latest_label,
                    "sample_notice": (
                        "Showing a sampled subset to keep the graph responsive."
                        if sampled
                        else ""
                    ),
                }
            )
        if garmin_integration is not None:
            loaded_history_days = (
                loaded_history_days_for_definition(selected_definition)
                if selected_definition is not None
                else 0
            )
            if loaded_history_days <= 0:
                loaded_history_days = int(
                    getattr(garmin_integration, "loaded_history_days", 0) or 0
                )
            chart_payload.update(
                {
                    "is_garmin": True,
                    "loaded_history_days": loaded_history_days,
                    "incremental_history_days": GARMIN_INCREMENTAL_HISTORY_DAYS,
                    "load_more_url": reverse("gather_graphs_chart_widget_load_more"),
                }
            )

        suffix = (
            selected_definition.normalized_name
            if selected_definition is not None
            else "empty"
        )
        chart_payload_script_id = f"gather-chart-payload-{uuid.uuid4().hex[:12]}"
        ctx = {
            "title": chart_payload["title"],
            "unique": f"gather-graph-{suffix}-{graph_spec['key']}-{uuid.uuid4().hex[:8]}",
            "window_content": "partials/gather-graphs-chart-widget.html",
            "widget_icon": f"fa-solid {graph_spec['icon']}",
            "widget_options": 'gs-w="6" gs-h="6" gs-x="0" gs-y="5"',
            "chart_payload": chart_payload,
            "chart_payload_script_id": chart_payload_script_id,
            "definitions": definitions,
            "selected_definition_id": chart_payload["definition_id"],
            "graph_fields": graph_fields,
            "selected_field_key": chart_payload["field_key"],
            "graph_types": GRAPH_TYPE_DEFINITIONS,
            "graph_type": graph_spec["key"],
            "range_options": GRAPH_RANGE_OPTIONS,
            "widget_script_srcs": [
                _versioned_gather_asset("js/chart.js"),
                _versioned_gather_asset("js/gather-graphs-widgets.js"),
            ],
            "widget_control_class": "gia-widget-control-no-scroll",
        }
        return ctx

    def get(self, request):
        ctx = self._build_context(request)
        if request.GET.get("fragment"):
            return render(request, "partials/gather-graphs-chart-widget.html", ctx)
        return render(request, "mixins/wm/widget.html", ctx)


class GatherGraphsChartWidgetLoadMore(LoginRequiredMixin, View):
    def post(self, request):
        params = _request_chart_params(request)
        definitions = _numeric_definitions_for_user(request.user)
        definition = next(
            (row for row in definitions if str(row.id) == params["definition"]),
            None,
        )
        if definition is None:
            messages.error(request, "Choose a gatherer before loading more history.")
            return GatherGraphsChartWidget().get(request)
        integration = getattr(
            getattr(definition, "group", None), "garmin_integration", None
        )
        if integration is None:
            messages.error(
                request, "Only Garmin-backed graphs support staged history loading."
            )
            return GatherGraphsChartWidget().get(request)
        current_loaded_days = loaded_history_days_for_definition(definition)
        next_target_days, result = expand_garmin_definition_history(
            integration,
            definition,
        )
        if (
            int(next_target_days or 0) <= int(current_loaded_days or 0)
            and int(result.get("created") or 0) == 0
            and int(result.get("updated") or 0) == 0
        ):
            request._garmin_history_notice = (
                "No older Garmin data was returned for this series."
            )
        messages.success(
            request,
            (
                f"Loaded Garmin history window expanded to {next_target_days} days. "
                f"Stored {result['created']} new rows and updated {result['updated']}."
            ),
        )
        ctx = GatherGraphsChartWidget()._build_context(request)
        return render(request, "partials/gather-graphs-chart-widget.html", ctx)
