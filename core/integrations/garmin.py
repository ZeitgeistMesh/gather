from __future__ import annotations

import json
import logging
import uuid
from hashlib import sha1
from datetime import UTC, date, datetime, timedelta
from typing import Any

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)
from django.db import transaction
from django.db.models import Max, Min
from django.utils import timezone

from core.health.manticore import get_health_store_backend

_garmin_definitions_cache: set[str] = set()
from core.models import (
    DataEntryDefinition,
    DataEntryEntry,
    DataEntryGroup,
    DataEntryRun,
    GarminIntegration,
    GarminSyncRecord,
)

logger = logging.getLogger(__name__)

GARMIN_BOOTSTRAP_MIN_HISTORY_DAYS = 35
GARMIN_INCREMENTAL_HISTORY_DAYS = 7
GARMIN_ACTIVITY_PAGE_SIZE = 100
GARMIN_SYNC_SERVICE = "xmpp"
GARMIN_WEIGHT_HISTORY_DAYS = 730

# Kline source means the rawest Planck-like measurement we have before later OHLC
# upsampling. We store these untouched in this pass so future rollups stay honest.
GARMIN_SERIES_KIND_KLINE_SOURCE = "kline_source"

GARMIN_ENTITY_SPECS = (
    {
        "entity_key": "activities",
        "label": "Activities",
        "description": "Raw Garmin activity payloads stored one activity per entry.",
        "entry_type": DataEntryDefinition.EntryType.STRING,
        "sync_kind": "event",
        "capsules": ("Raw",),
        "graph_schema": {
            "default_field": "distance_m",
            "fields": (
                {
                    "key": "distance_m",
                    "label": "Distance",
                    "path": "summary.distance_m",
                    "scale": 0.001,
                    "unit": "km",
                },
                {
                    "key": "duration_s",
                    "label": "Duration",
                    "path": "summary.duration_s",
                    "scale": 0.0166666667,
                    "unit": "min",
                },
            ),
        },
    },
    {
        "entity_key": "daily_summary",
        "label": "Daily Summary",
        "description": "Raw Garmin daily summary payloads stored one day per entry.",
        "entry_type": DataEntryDefinition.EntryType.STRING,
        "sync_kind": "daily",
        "capsules": ("Raw",),
        "graph_schema": {
            "default_field": "total_steps",
            "fields": (
                {"key": "total_steps", "label": "Steps", "path": "summary.total_steps"},
                {
                    "key": "total_kilocalories",
                    "label": "Calories",
                    "path": "summary.total_kilocalories",
                },
                {
                    "key": "total_distance_m",
                    "label": "Distance",
                    "path": "summary.total_distance_m",
                    "scale": 0.001,
                    "unit": "km",
                },
            ),
        },
    },
    {
        "entity_key": "steps",
        "label": "Steps",
        "description": "Raw Garmin step buckets stored one bucket per entry.",
        "entry_type": DataEntryDefinition.EntryType.STRING,
        "sync_kind": GARMIN_SERIES_KIND_KLINE_SOURCE,
        "capsules": ("Raw",),
        "granularity": "15m",
        "graph_schema": {
            "default_field": "steps",
            "fields": ({"key": "steps", "label": "Steps", "path": "summary.steps"},),
        },
    },
    {
        "entity_key": "stress",
        "label": "Stress",
        "description": "Raw Garmin stress samples stored one sample per entry.",
        "entry_type": DataEntryDefinition.EntryType.STRING,
        "sync_kind": GARMIN_SERIES_KIND_KLINE_SOURCE,
        "capsules": ("Raw",),
        "granularity": "3m",
        "graph_schema": {
            "default_field": "stress",
            "fields": ({"key": "stress", "label": "Stress", "path": "summary.stress"},),
        },
    },
    {
        "entity_key": "body_battery",
        "label": "Body Battery",
        "description": "Raw Garmin Body Battery samples stored one sample per entry.",
        "entry_type": DataEntryDefinition.EntryType.STRING,
        "sync_kind": GARMIN_SERIES_KIND_KLINE_SOURCE,
        "capsules": ("Raw",),
        "graph_schema": {
            "default_field": "body_battery",
            "fields": (
                {
                    "key": "body_battery",
                    "label": "Body Battery",
                    "path": "summary.body_battery",
                },
            ),
        },
    },
    {
        "entity_key": "heart_rate",
        "label": "Heart Rate",
        "description": "Raw Garmin heart-rate samples stored one sample per entry.",
        "entry_type": DataEntryDefinition.EntryType.STRING,
        "sync_kind": GARMIN_SERIES_KIND_KLINE_SOURCE,
        "capsules": ("Raw",),
        "granularity": "2m",
        "graph_schema": {
            "default_field": "heart_rate",
            "fields": (
                {
                    "key": "heart_rate",
                    "label": "Heart Rate",
                    "path": "summary.heart_rate",
                },
            ),
        },
    },
    {
        "entity_key": "respiration",
        "label": "Respiration",
        "description": "Raw Garmin respiration samples stored one sample per entry.",
        "entry_type": DataEntryDefinition.EntryType.STRING,
        "sync_kind": GARMIN_SERIES_KIND_KLINE_SOURCE,
        "capsules": ("Raw",),
        "granularity": "2m",
        "graph_schema": {
            "default_field": "respiration",
            "fields": (
                {
                    "key": "respiration",
                    "label": "Respiration",
                    "path": "summary.respiration",
                },
            ),
        },
    },
    {
        "entity_key": "hrv_night_summary",
        "label": "HRV Night Summary",
        "description": "Raw Garmin nightly HRV summary payloads stored one day per entry.",
        "entry_type": DataEntryDefinition.EntryType.STRING,
        "sync_kind": "daily",
        "capsules": ("Raw",),
        "graph_schema": {
            "default_field": "last_night_avg",
            "fields": (
                {
                    "key": "last_night_avg",
                    "label": "Last Night Avg",
                    "path": "summary.last_night_avg",
                },
                {
                    "key": "last_night_5min_high",
                    "label": "5m High",
                    "path": "summary.last_night_5min_high",
                },
                {
                    "key": "weekly_avg",
                    "label": "Weekly Avg",
                    "path": "summary.weekly_avg",
                },
            ),
        },
    },
    {
        "entity_key": "hrv_night_readings",
        "label": "HRV Night Readings",
        "description": "Raw Garmin overnight HRV readings stored one sample per entry.",
        "entry_type": DataEntryDefinition.EntryType.STRING,
        "sync_kind": GARMIN_SERIES_KIND_KLINE_SOURCE,
        "capsules": ("Raw",),
        "granularity": "5m",
        "graph_schema": {
            "default_field": "hrv",
            "fields": ({"key": "hrv", "label": "HRV", "path": "summary.hrv"},),
        },
    },
    {
        "entity_key": "sleep_sessions",
        "label": "Sleep Sessions",
        "description": "Raw Garmin sleep session payloads stored one session per entry.",
        "entry_type": DataEntryDefinition.EntryType.STRING,
        "sync_kind": "session",
        "capsules": ("Raw",),
        "graph_schema": {
            "default_field": "sleep_score",
            "fields": (
                {
                    "key": "sleep_score",
                    "label": "Sleep Score",
                    "path": "summary.sleep_score",
                },
                {
                    "key": "sleep_time_seconds",
                    "label": "Sleep Duration",
                    "path": "summary.sleep_time_seconds",
                    "scale": 0.0002777778,
                    "unit": "h",
                },
                {
                    "key": "avg_sleep_stress",
                    "label": "Avg Sleep Stress",
                    "path": "summary.avg_sleep_stress",
                },
            ),
        },
    },
    {
        "entity_key": "hydration_daily",
        "label": "Hydration Daily",
        "description": "Raw Garmin hydration day payloads stored one day per entry.",
        "entry_type": DataEntryDefinition.EntryType.STRING,
        "sync_kind": "daily",
        "capsules": ("Raw",),
        "graph_schema": {
            "default_field": "value_ml",
            "fields": (
                {
                    "key": "value_ml",
                    "label": "Logged",
                    "path": "summary.value_ml",
                    "unit": "mL",
                },
                {
                    "key": "goal_ml",
                    "label": "Goal",
                    "path": "summary.goal_ml",
                    "unit": "mL",
                },
                {
                    "key": "sweat_loss_ml",
                    "label": "Sweat Loss",
                    "path": "summary.sweat_loss_ml",
                    "unit": "mL",
                },
            ),
        },
    },
    {
        "entity_key": "weight_measurements",
        "label": "Weight Measurements",
        "description": "Raw Garmin weight measurements stored one sample per entry.",
        "entry_type": DataEntryDefinition.EntryType.STRING,
        "sync_kind": "event",
        "capsules": ("Raw",),
        "graph_schema": {
            "default_field": "weight",
            "fields": (
                {
                    "key": "weight",
                    "label": "Weight",
                    "path": "summary.weight",
                    "scale": 0.001,
                    "unit": "kg",
                },
                {"key": "bmi", "label": "BMI", "path": "summary.bmi"},
                {
                    "key": "body_fat",
                    "label": "Body Fat",
                    "path": "summary.body_fat",
                    "unit": "%",
                },
                {
                    "key": "body_water",
                    "label": "Body Water",
                    "path": "raw.bodyWater",
                    "unit": "%",
                },
                {
                    "key": "bone_mass",
                    "label": "Bone Mass",
                    "path": "raw.boneMass",
                    "scale": 0.001,
                    "unit": "kg",
                },
                {
                    "key": "muscle_mass",
                    "label": "Muscle Mass",
                    "path": "raw.muscleMass",
                    "scale": 0.001,
                    "unit": "kg",
                },
                {
                    "key": "weight_delta",
                    "label": "Weight Delta",
                    "path": "raw.weightDelta",
                    "scale": 0.001,
                    "unit": "kg",
                },
            ),
        },
    },
)


def _entity_spec_map() -> dict[str, dict[str, Any]]:
    return {str(spec["entity_key"]): dict(spec) for spec in GARMIN_ENTITY_SPECS}


def _normalize_name(value: str) -> str:
    return " ".join(str(value or "").strip().split()).lower()


def _clean_text(value: str) -> str:
    return " ".join(str(value or "").strip().split())


def _garmin_group_name(display_name: str) -> str:
    return f"Garmin {display_name}"


def _garmin_definition_name(display_name: str, label: str) -> str:
    return f"Garmin {display_name} {label}"


def _default_metric_settings() -> dict[str, bool]:
    return {str(spec["entity_key"]): True for spec in GARMIN_ENTITY_SPECS}


def _loaded_history_days_from_window(
    start_date: date | None,
    end_date: date | None,
) -> int:
    if start_date is None or end_date is None:
        return 0
    return max((end_date - start_date).days + 1, 0)


def _tokenstore_from_integration(integration: GarminIntegration) -> str:
    payload = dict(getattr(integration, "session_payload", {}) or {})
    return str(payload.get("tokenstore") or "").strip()


def _serialize_token_payload(client: Garmin, *, account_email: str) -> dict:
    tokenstore = str(client.client.dumps() or "").strip()
    payload = {
        "tokenstore": tokenstore,
        "account_email": _clean_text(account_email),
        "display_name": _clean_text(client.display_name or client.full_name or ""),
        "full_name": _clean_text(client.full_name or ""),
        "unit_system": str(client.unit_system or "").strip(),
    }
    try:
        payload["token_meta"] = json.loads(tokenstore)
    except Exception:
        payload["token_meta"] = {}
    return payload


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


def _scale_graph_value(raw_value, field: dict[str, Any]):
    if raw_value is None:
        return None
    try:
        numeric = float(raw_value)
    except (TypeError, ValueError):
        return None
    scale = field.get("scale")
    if scale is None:
        return numeric
    try:
        return numeric * float(scale)
    except (TypeError, ValueError):
        return numeric


def _source_date_ts(value: date | None) -> int:
    if value is None:
        return 0
    return int(
        datetime(value.year, value.month, value.day, tzinfo=UTC).timestamp() * 1000
    )


def _load_client_from_tokenstore(
    tokenstore: str,
    *,
    account_email: str = "",
) -> Garmin:
    client = Garmin(email=account_email or None)
    client.client.loads(tokenstore)
    if client.client.di_refresh_token and client.client._token_expires_soon():
        client.client._refresh_session()
    profile = client.client.connectapi("/userprofile-service/socialProfile")
    if isinstance(profile, dict):
        client.display_name = profile.get("displayName", account_email)
        client.full_name = profile.get("fullName", "")
    settings = client.client.connectapi(client.garmin_connect_user_settings_url)
    if isinstance(settings, dict):
        client.unit_system = (settings.get("userData") or {}).get("measurementSystem")
    return client


def _load_client_for_integration(integration: GarminIntegration) -> Garmin:
    validated = validate_garmin_integration(integration)
    return _load_client_from_tokenstore(
        _tokenstore_from_integration(validated),
        account_email=validated.account_email,
    )


def _definition_settings(spec: dict[str, Any], integration: GarminIntegration) -> dict:
    settings = {
        "source": "garmin",
        "integration_id": str(integration.id),
        "entity_key": str(spec["entity_key"]),
        "entity_label": str(spec["label"]),
        "display_capsules": list(spec.get("capsules") or []),
        "sync_kind": str(spec.get("sync_kind") or ""),
        "storage_mode": "raw",
    }
    granularity = str(spec.get("granularity") or "").strip()
    if granularity:
        settings["granularity"] = granularity
    if settings["sync_kind"] == GARMIN_SERIES_KIND_KLINE_SOURCE:
        settings["internal_series_kind"] = GARMIN_SERIES_KIND_KLINE_SOURCE
    graph_schema = dict(spec.get("graph_schema") or {})
    if graph_schema:
        settings["graph_schema"] = graph_schema
    return settings


def ensure_garmin_group(integration: GarminIntegration) -> DataEntryGroup:
    if integration.group_id:
        return integration.group

    group_name = _garmin_group_name(integration.display_name)
    group = (
        DataEntryGroup.objects.filter(
            user=integration.user,
            normalized_name=_normalize_name(group_name),
        )
        .order_by("id")
        .first()
    )
    if group is None:
        group = DataEntryGroup.objects.create(
            user=integration.user,
            name=group_name,
            normalized_name=_normalize_name(group_name),
            description=(
                f"Garmin Connect data imported for the {integration.display_name} account."
            ),
        )
    integration.group = group
    integration.save(update_fields=["group", "updated_at"])
    return group


def ensure_default_garmin_definitions(
    integration: GarminIntegration,
) -> list[DataEntryDefinition]:
    group = ensure_garmin_group(integration)
    definition_rows = []
    for spec in GARMIN_ENTITY_SPECS:
        definition_name = _garmin_definition_name(
            integration.display_name,
            str(spec["label"]),
        )
        normalized_name = _normalize_name(definition_name)
        defaults = {
            "group": group,
            "name": definition_name,
            "description": str(spec["description"]),
            "entry_type": str(spec["entry_type"]),
            "schedule_expression": "",
            "default_ai_enabled": False,
            "settings": _definition_settings(spec, integration),
            "active": True,
        }
        row, created = DataEntryDefinition.objects.get_or_create(
            user=integration.user,
            normalized_name=normalized_name,
            defaults=defaults,
        )
        if not created:
            needs_save = False
            if row.group_id != group.id:
                row.group = group
                needs_save = True
            if row.name != definition_name:
                row.name = definition_name
                needs_save = True
            if row.description != str(spec["description"]):
                row.description = str(spec["description"])
                needs_save = True
            if row.entry_type != str(spec["entry_type"]):
                row.entry_type = str(spec["entry_type"])
                needs_save = True
            if not row.active:
                row.active = True
                needs_save = True
            new_settings = defaults["settings"]
            current_settings = dict(getattr(row, "settings", {}) or {})
            if current_settings.get("entity_key") != new_settings.get("entity_key"):
                current_settings.update(new_settings)
                row.settings = current_settings
                needs_save = True
            if needs_save:
                row.save(
                    update_fields=[
                        "group",
                        "name",
                        "description",
                        "entry_type",
                        "active",
                        "settings",
                        "updated_at",
                    ]
                )
        definition_rows.append(row)
    return definition_rows


def _sync_manticore_health_points(
    integration: GarminIntegration,
    definition: DataEntryDefinition,
    spec: dict[str, Any],
    sample: dict[str, Any],
    structured_payload: dict[str, Any],
    entry: DataEntryEntry,
) -> None:
    graph_schema = dict(spec.get("graph_schema") or {})
    field_rows = [dict(row or {}) for row in graph_schema.get("fields") or []]
    if not field_rows:
        return
    measured_at = sample.get("measured_at")
    if not isinstance(measured_at, datetime):
        return
    backend = get_health_store_backend()
    measured_at_ms = int(measured_at.timestamp() * 1000)
    source_date_ts = _source_date_ts(sample.get("source_date"))
    for field in field_rows:
        field_key = str(field.get("key") or "").strip()
        field_path = str(field.get("path") or "").strip()
        if not field_key or not field_path:
            continue
        numeric_value = _scale_graph_value(
            _extract_path(structured_payload, field_path),
            field,
        )
        if numeric_value is None:
            continue
        backend.upsert_point(
            user_id=int(integration.user_id),
            source_namespace=str(integration.source_namespace or "").strip(),
            integration_id=str(integration.id),
            group_id=str(integration.group_id or ""),
            definition_id=str(definition.id),
            entity_key=str(spec["entity_key"]),
            field_key=field_key,
            external_key=str(sample.get("external_key") or "").strip(),
            entry_id=str(entry.id),
            measured_at=measured_at_ms,
            source_date_ts=source_date_ts,
            value_float=float(numeric_value),
            unit=str(field.get("unit") or "").strip(),
            granularity=str(spec.get("granularity") or "").strip(),
        )


def purge_garmin_integration_data(
    integration: GarminIntegration,
    *,
    rotate_namespace: bool = True,
) -> dict[str, Any]:
    old_namespace = str(integration.source_namespace or "").strip()
    sync_rows = list(
        GarminSyncRecord.objects.filter(integration=integration).select_related(
            "entry__run"
        )
    )
    entry_ids = [row.entry_id for row in sync_rows if row.entry_id]
    run_ids = [
        row.entry.run_id
        for row in sync_rows
        if row.entry_id and row.entry and row.entry.run_id
    ]
    if entry_ids:
        DataEntryEntry.objects.filter(id__in=entry_ids).delete()
    if run_ids:
        DataEntryRun.objects.filter(id__in=run_ids).delete()
    GarminSyncRecord.objects.filter(integration=integration).delete()
    if old_namespace:
        try:
            get_health_store_backend().purge_namespace(
                user_id=int(integration.user_id),
                source_namespace=old_namespace,
            )
        except Exception as exc:
            logger.warning(
                "Garmin health purge failed integration=%s namespace=%s: %s",
                integration.id,
                old_namespace,
                exc,
            )
    if rotate_namespace:
        integration.source_namespace = uuid.uuid4().hex
        integration.save(update_fields=["source_namespace", "updated_at"])
    return {"old_namespace": old_namespace, "deleted_entries": len(entry_ids)}


def cleanup_garmin_definitions(
    integration: GarminIntegration,
    *,
    available_entity_keys: set[str] | None = None,
) -> dict[str, Any]:
    group = ensure_garmin_group(integration)
    current_entity_keys = set(_entity_spec_map())
    deleted_definition_names = []
    for row in DataEntryDefinition.objects.filter(
        group=group, settings__source="garmin"
    ):
        entity_key = str((row.settings or {}).get("entity_key") or "").strip()
        keep_current = bool(entity_key and entity_key in current_entity_keys)
        if available_entity_keys is not None and entity_key:
            keep_current = keep_current and entity_key in available_entity_keys
        if keep_current or row.entries.exists():
            continue
        deleted_definition_names.append(str(row.name or "").strip())
        row.delete()
    if available_entity_keys is not None:
        integration.metric_settings = {
            key: key in available_entity_keys for key in current_entity_keys
        }
        integration.save(update_fields=["metric_settings", "updated_at"])
    return {"deleted_definition_names": deleted_definition_names}


def refresh_garmin_loaded_history_window(
    integration: GarminIntegration,
) -> GarminIntegration:
    bounds = GarminSyncRecord.objects.filter(integration=integration).aggregate(
        min_source_date=Min("source_date"),
        max_source_date=Max("source_date"),
    )
    start_date = bounds.get("min_source_date")
    end_date = bounds.get("max_source_date")
    integration.loaded_history_start_date = start_date
    integration.loaded_history_end_date = end_date
    integration.loaded_history_days = max(
        _loaded_history_days_from_window(start_date, end_date),
        GARMIN_INCREMENTAL_HISTORY_DAYS if start_date is not None else 0,
    )
    integration.save(
        update_fields=[
            "loaded_history_start_date",
            "loaded_history_end_date",
            "loaded_history_days",
            "updated_at",
        ]
    )
    return integration


def loaded_history_days_for_definition(definition: DataEntryDefinition) -> int:
    bounds = GarminSyncRecord.objects.filter(definition=definition).aggregate(
        min_source_date=Min("source_date"),
        max_source_date=Max("source_date"),
    )
    return _loaded_history_days_from_window(
        bounds.get("min_source_date"),
        bounds.get("max_source_date"),
    )


@transaction.atomic
def provision_garmin_integration(
    user,
    display_name: str,
    *,
    account_email: str = "",
) -> GarminIntegration:
    cleaned_name = _clean_text(display_name)
    normalized_name = _normalize_name(cleaned_name)
    if not normalized_name:
        raise ValueError("Garmin account name is required.")
    if GarminIntegration.objects.filter(
        user=user,
        normalized_name=normalized_name,
    ).exists():
        raise ValueError("That Garmin account name is already in use.")

    integration = GarminIntegration.objects.create(
        user=user,
        display_name=cleaned_name,
        normalized_name=normalized_name,
        account_email=_clean_text(account_email),
        metric_settings=_default_metric_settings(),
    )
    ensure_default_garmin_definitions(integration)
    return integration


@transaction.atomic
def disconnect_garmin_integration(
    integration: GarminIntegration,
) -> GarminIntegration:
    purge_garmin_integration_data(integration, rotate_namespace=True)
    integration.enabled = False
    integration.status = GarminIntegration.Status.DISCONNECTED
    integration.session_payload = {}
    integration.session_acquired_at = None
    integration.session_validated_at = None
    integration.session_expires_at = None
    integration.last_sync_error = ""
    integration.loaded_history_days = GARMIN_INCREMENTAL_HISTORY_DAYS
    integration.loaded_history_start_date = None
    integration.loaded_history_end_date = None
    integration.save(
        update_fields=[
            "enabled",
            "status",
            "session_payload",
            "session_acquired_at",
            "session_validated_at",
            "session_expires_at",
            "last_sync_error",
            "loaded_history_days",
            "loaded_history_start_date",
            "loaded_history_end_date",
            "updated_at",
        ]
    )
    ensure_default_garmin_definitions(integration)
    return integration


@transaction.atomic
def authenticate_garmin_integration(
    integration: GarminIntegration,
    *,
    account_email: str,
    password: str,
    mfa_code: str = "",
) -> GarminIntegration:
    resolved_email = _clean_text(account_email)
    resolved_password = str(password or "")
    resolved_mfa_code = str(mfa_code or "").strip()
    if not resolved_email:
        raise ValueError("Garmin email is required.")
    if not resolved_password:
        raise ValueError("Garmin password is required.")

    integration.enabled = True
    integration.status = GarminIntegration.Status.CONNECTING
    integration.account_email = resolved_email
    integration.bridge_mode = "mobile_sso"
    integration.last_sync_error = ""
    integration.save(
        update_fields=[
            "enabled",
            "status",
            "account_email",
            "bridge_mode",
            "last_sync_error",
            "updated_at",
        ]
    )

    prompt_mfa = (lambda: resolved_mfa_code) if resolved_mfa_code else None
    client = Garmin(
        email=resolved_email,
        password=resolved_password,
        prompt_mfa=prompt_mfa,
    )

    try:
        client.login()
    except GarminConnectAuthenticationError as exc:
        message_text = str(exc or "Authentication failed.").strip()
        if "mfa required" in message_text.lower() and not resolved_mfa_code:
            message_text = (
                "Garmin asked for MFA. Enter the current verification code and try "
                "connect again."
            )
        integration.status = GarminIntegration.Status.REAUTH_REQUIRED
        integration.last_sync_error = message_text
        integration.save(update_fields=["status", "last_sync_error", "updated_at"])
        raise ValueError(message_text) from exc
    except GarminConnectTooManyRequestsError as exc:
        message_text = str(exc or "Too many Garmin login attempts.").strip()
        integration.status = GarminIntegration.Status.SYNC_FAILED
        integration.last_sync_error = message_text
        integration.save(update_fields=["status", "last_sync_error", "updated_at"])
        raise ValueError(message_text) from exc
    except GarminConnectConnectionError as exc:
        message_text = str(exc or "Garmin connection failed.").strip()
        integration.status = GarminIntegration.Status.SYNC_FAILED
        integration.last_sync_error = message_text
        integration.save(update_fields=["status", "last_sync_error", "updated_at"])
        raise ValueError(message_text) from exc

    payload = _serialize_token_payload(client, account_email=resolved_email)
    integration.account_email = resolved_email
    integration.session_payload = payload
    integration.session_acquired_at = timezone.now()
    integration.session_validated_at = timezone.now()
    integration.status = GarminIntegration.Status.CONNECTED
    integration.last_sync_error = ""
    integration.save(
        update_fields=[
            "account_email",
            "session_payload",
            "session_acquired_at",
            "session_validated_at",
            "status",
            "last_sync_error",
            "updated_at",
        ]
    )
    ensure_default_garmin_definitions(integration)
    return integration


@transaction.atomic
def validate_garmin_integration(
    integration: GarminIntegration,
) -> GarminIntegration:
    tokenstore = _tokenstore_from_integration(integration)
    if not tokenstore:
        integration.status = GarminIntegration.Status.REAUTH_REQUIRED
        integration.last_sync_error = (
            "No Garmin session is saved. Connect the account again."
        )
        integration.save(update_fields=["status", "last_sync_error", "updated_at"])
        raise ValueError(integration.last_sync_error)

    try:
        client = _load_client_from_tokenstore(
            tokenstore,
            account_email=integration.account_email,
        )
    except GarminConnectAuthenticationError as exc:
        message_text = str(exc or "Garmin session needs reauthentication.").strip()
        integration.status = GarminIntegration.Status.REAUTH_REQUIRED
        integration.last_sync_error = message_text
        integration.save(update_fields=["status", "last_sync_error", "updated_at"])
        raise ValueError(message_text) from exc
    except Exception as exc:
        message_text = str(exc or "Garmin session validation failed.").strip()
        logger.warning("Garmin validation failed for %s: %s", integration.id, exc)
        integration.status = GarminIntegration.Status.SYNC_FAILED
        integration.last_sync_error = message_text
        integration.save(update_fields=["status", "last_sync_error", "updated_at"])
        raise ValueError(message_text) from exc

    payload = _serialize_token_payload(
        client,
        account_email=integration.account_email,
    )
    integration.session_payload = payload
    integration.session_validated_at = timezone.now()
    integration.status = GarminIntegration.Status.CONNECTED
    integration.last_sync_error = ""
    integration.save(
        update_fields=[
            "session_payload",
            "session_validated_at",
            "status",
            "last_sync_error",
            "updated_at",
        ]
    )
    return integration


def _definition_map_for_integration(
    integration: GarminIntegration,
) -> dict[str, DataEntryDefinition]:
    rows = ensure_default_garmin_definitions(integration)
    output = {}
    for row in rows:
        entity_key = str((row.settings or {}).get("entity_key") or "").strip()
        if entity_key:
            output[entity_key] = row
    return output


def _parse_date(value: str | date | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        if " " in text:
            text = text.split(" ", 1)[0]
        return date.fromisoformat(text)
    except Exception:
        return None


def _parse_garmin_datetime(value: Any) -> datetime | None:
    if value in {None, ""}:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value
    if isinstance(value, (int, float)):
        if value <= 0:
            return None
        return datetime.fromtimestamp(float(value) / 1000.0, tz=UTC)
    text = str(value).strip()
    if not text:
        return None
    for parser in (
        lambda v: datetime.fromisoformat(v.replace("Z", "+00:00")),
        lambda v: datetime.strptime(v, "%Y-%m-%d %H:%M:%S"),
        lambda v: datetime.strptime(v, "%Y-%m-%dT%H:%M:%S.%f"),
        lambda v: datetime.strptime(v, "%Y-%m-%dT%H:%M:%S"),
    ):
        try:
            parsed = parser(text)
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=UTC)
            return parsed
        except Exception:
            continue
    return None


def _pretty_json(payload: Any) -> str:
    return json.dumps(payload, indent=2, sort_keys=False, default=str)


def _sync_source_meta(sample: dict[str, Any], payload_hash: str) -> dict[str, Any]:
    meta = {
        "external_key": str(sample.get("external_key") or "").strip(),
        "payload_hash": payload_hash,
    }
    measured_at = sample.get("measured_at")
    if isinstance(measured_at, datetime):
        meta["measured_at"] = measured_at.isoformat()
    source_date = sample.get("source_date")
    if isinstance(source_date, date):
        meta["source_date"] = source_date.isoformat()
    if sample.get("summary") is not None:
        meta["summary"] = sample.get("summary")
    return meta


def _structured_raw_payload(
    integration: GarminIntegration,
    spec: dict[str, Any],
    sample: dict[str, Any],
) -> dict[str, Any]:
    payload = {
        "source": "garmin",
        "storage_mode": "raw",
        "integration_id": str(integration.id),
        "integration_name": integration.display_name,
        "entity_key": str(spec["entity_key"]),
        "entity_label": str(spec["label"]),
        "display_capsules": list(spec.get("capsules") or []),
        "sync_kind": str(spec.get("sync_kind") or ""),
        "external_key": str(sample.get("external_key") or "").strip(),
        "raw": sample.get("raw") or {},
    }
    if sample.get("summary") is not None:
        payload["summary"] = sample.get("summary")
    measured_at = sample.get("measured_at")
    if isinstance(measured_at, datetime):
        payload["measured_at"] = measured_at.isoformat()
    source_date = sample.get("source_date")
    if isinstance(source_date, date):
        payload["source_date"] = source_date.isoformat()
    if str(spec.get("sync_kind") or "") == GARMIN_SERIES_KIND_KLINE_SOURCE:
        payload["klines"] = {
            "series_kind": GARMIN_SERIES_KIND_KLINE_SOURCE,
            "planck_measurement": True,
            "upsample_later": True,
            "granularity": str(spec.get("granularity") or "").strip(),
        }
    return payload


def _entry_stats(raw_text: str, sample: dict[str, Any]) -> dict[str, Any]:
    stats = {
        "storage_mode": "raw",
        "raw_bytes": len(raw_text.encode("utf-8")),
    }
    measured_at = sample.get("measured_at")
    if isinstance(measured_at, datetime):
        stats["measured_at"] = measured_at.isoformat()
    source_date = sample.get("source_date")
    if isinstance(source_date, date):
        stats["source_date"] = source_date.isoformat()
    return stats


def _run_settings(
    integration: GarminIntegration,
    spec: dict[str, Any],
    sample: dict[str, Any],
) -> dict[str, Any]:
    settings = {
        "source": "garmin",
        "integration_id": str(integration.id),
        "entity_key": str(spec["entity_key"]),
        "storage_mode": "raw",
        "external_key": str(sample.get("external_key") or "").strip(),
    }
    if str(spec.get("sync_kind") or "") == GARMIN_SERIES_KIND_KLINE_SOURCE:
        settings["internal_series_kind"] = GARMIN_SERIES_KIND_KLINE_SOURCE
    return settings


def _is_activity_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        for key in ("activities", "activityList", "activityDetails"):
            rows = payload.get(key)
            if isinstance(rows, list):
                return [row for row in rows if isinstance(row, dict)]
    return []


def _fetch_activity_history(
    client: Garmin, *, full_history: bool
) -> list[dict[str, Any]]:
    if not full_history:
        return _is_activity_list(client.get_activities(0, GARMIN_ACTIVITY_PAGE_SIZE))
    rows: list[dict[str, Any]] = []
    start = 0
    while True:
        page = _is_activity_list(
            client.get_activities(start, GARMIN_ACTIVITY_PAGE_SIZE)
        )
        if not page:
            break
        rows.extend(page)
        if len(page) < GARMIN_ACTIVITY_PAGE_SIZE:
            break
        start += len(page)
    return rows


def _bootstrap_start_date_from_activities(activities: list[dict[str, Any]]) -> date:
    floor = date.today() - timedelta(days=GARMIN_BOOTSTRAP_MIN_HISTORY_DAYS)
    oldest = None
    for row in activities:
        candidate = _parse_date(str(row.get("startTimeLocal") or ""))
        if candidate is None:
            continue
        if oldest is None or candidate < oldest:
            oldest = candidate
    if oldest is None:
        return floor
    return max(oldest, floor)


def _daily_range_for_sync(
    integration: GarminIntegration,
    activities: list[dict[str, Any]],
    *,
    history_days_target: int,
) -> tuple[date, date]:
    end_date = date.today()
    target_days = max(int(history_days_target or GARMIN_INCREMENTAL_HISTORY_DAYS), 1)
    if integration.last_sync_succeeded_at:
        return end_date - timedelta(days=target_days), end_date
    bootstrap_start = _bootstrap_start_date_from_activities(activities)
    floor = end_date - timedelta(days=target_days)
    return max(bootstrap_start, floor), end_date


def _daterange(start_date: date, end_date: date):
    current = start_date
    while current <= end_date:
        yield current
        current += timedelta(days=1)


def _has_daily_summary_data(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return False
    return bool(
        payload.get("includesWellnessData")
        or payload.get("includesActivityData")
        or payload.get("totalSteps")
        or payload.get("totalKilocalories")
        or payload.get("totalDistanceMeters")
    )


def _has_hydration_data(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return False
    return any(
        payload.get(key) is not None
        for key in ("goalInML", "valueInML", "sweatLossInML", "activityIntakeInML")
    )


def _iter_activity_samples(activities: list[dict[str, Any]]) -> list[dict[str, Any]]:
    output = []
    for row in activities:
        activity_id = row.get("activityId")
        if not activity_id:
            continue
        start_at = _parse_garmin_datetime(
            row.get("startTimeGMT") or row.get("startTimeLocal")
        )
        output.append(
            {
                "external_key": f"activity:{activity_id}",
                "measured_at": start_at,
                "source_date": _parse_date(str(row.get("startTimeLocal") or "")),
                "summary": {
                    "activity_name": row.get("activityName"),
                    "activity_type": (row.get("activityType") or {}).get("typeKey"),
                    "distance_m": row.get("distance"),
                    "duration_s": row.get("duration"),
                },
                "raw": row,
            }
        )
    return output


def _iter_daily_summary_samples(
    cdate: date, payload: dict[str, Any]
) -> list[dict[str, Any]]:
    if not _has_daily_summary_data(payload):
        return []
    return [
        {
            "external_key": cdate.isoformat(),
            "measured_at": _parse_garmin_datetime(
                payload.get("wellnessEndTimeGmt") or payload.get("calendarDate")
            ),
            "source_date": cdate,
            "summary": {
                "total_steps": payload.get("totalSteps"),
                "total_distance_m": payload.get("totalDistanceMeters"),
                "total_kilocalories": payload.get("totalKilocalories"),
            },
            "raw": payload,
        }
    ]


def _iter_step_samples(
    cdate: date, rows: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    output = []
    for row in rows or []:
        start_gmt = str(row.get("startGMT") or "").strip()
        if not start_gmt:
            continue
        output.append(
            {
                "external_key": start_gmt,
                "measured_at": _parse_garmin_datetime(start_gmt),
                "source_date": cdate,
                "summary": {
                    "steps": row.get("steps"),
                    "pushes": row.get("pushes"),
                    "activity_level": row.get("primaryActivityLevel"),
                },
                "raw": row,
            }
        )
    return output


def _iter_indexed_value_samples(
    *,
    cdate: date,
    rows: list[list[Any]] | None,
    value_label: str,
) -> list[dict[str, Any]]:
    output = []
    for row in rows or []:
        if len(row) < 2 or row[1] is None:
            continue
        measured_at = _parse_garmin_datetime(row[0])
        if measured_at is None:
            continue
        output.append(
            {
                "external_key": measured_at.isoformat(),
                "measured_at": measured_at,
                "source_date": cdate,
                "summary": {value_label: row[1]},
                "raw": {"timestamp": row[0], value_label: row[1]},
            }
        )
    return output


def _iter_body_battery_samples(
    cdate: date, payload: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    rows = []
    for daily_row in payload or []:
        rows.extend(
            _iter_indexed_value_samples(
                cdate=cdate,
                rows=daily_row.get("bodyBatteryValuesArray"),
                value_label="body_battery",
            )
        )
    return rows


def _iter_hrv_summary_samples(
    cdate: date, payload: dict[str, Any] | None
) -> list[dict[str, Any]]:
    summary = dict((payload or {}).get("hrvSummary") or {})
    if not summary:
        return []
    return [
        {
            "external_key": cdate.isoformat(),
            "measured_at": _parse_garmin_datetime(
                summary.get("createTimeStamp") or summary.get("calendarDate")
            ),
            "source_date": cdate,
            "summary": {
                "weekly_avg": summary.get("weeklyAvg"),
                "last_night_avg": summary.get("lastNightAvg"),
                "last_night_5min_high": summary.get("lastNight5MinHigh"),
                "status": summary.get("status"),
            },
            "raw": summary,
        }
    ]


def _iter_hrv_reading_samples(
    cdate: date, payload: dict[str, Any] | None
) -> list[dict[str, Any]]:
    output = []
    for row in (payload or {}).get("hrvReadings") or []:
        measured_at = _parse_garmin_datetime(
            row.get("readingTimeGMT") or row.get("readingTimeLocal")
        )
        if measured_at is None:
            continue
        output.append(
            {
                "external_key": measured_at.isoformat(),
                "measured_at": measured_at,
                "source_date": cdate,
                "summary": {"hrv": row.get("hrvValue")},
                "raw": row,
            }
        )
    return output


def _iter_sleep_session_samples(
    cdate: date, payload: dict[str, Any] | None
) -> list[dict[str, Any]]:
    sleep = dict((payload or {}).get("dailySleepDTO") or {})
    sleep_id = sleep.get("id")
    if not sleep or not sleep_id:
        return []
    return [
        {
            "external_key": f"sleep:{sleep_id}",
            "measured_at": _parse_garmin_datetime(
                sleep.get("sleepEndTimestampGMT") or sleep.get("calendarDate")
            ),
            "source_date": cdate,
            "summary": {
                "sleep_time_seconds": sleep.get("sleepTimeSeconds"),
                "sleep_score": (
                    (sleep.get("sleepScores") or {}).get("overall") or {}
                ).get("value"),
                "avg_sleep_stress": sleep.get("avgSleepStress"),
            },
            "raw": sleep,
        }
    ]


def _iter_hydration_daily_samples(
    cdate: date, payload: dict[str, Any] | None
) -> list[dict[str, Any]]:
    if not _has_hydration_data(payload):
        return []
    return [
        {
            "external_key": cdate.isoformat(),
            "measured_at": _parse_garmin_datetime(
                payload.get("lastEntryTimestampLocal") or payload.get("calendarDate")
            ),
            "source_date": cdate,
            "summary": {
                "value_ml": payload.get("valueInML"),
                "goal_ml": payload.get("goalInML"),
                "sweat_loss_ml": payload.get("sweatLossInML"),
            },
            "raw": payload,
        }
    ]


def _iter_weight_measurement_range_samples(
    payload: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    output = []
    for day_row in (payload or {}).get("dailyWeightSummaries") or []:
        source_date = _parse_date(day_row.get("summaryDate"))
        for row in day_row.get("allWeightMetrics") or []:
            measured_at = _parse_garmin_datetime(
                row.get("timestampGMT") or row.get("date") or row.get("calendarDate")
            )
            external_key = (
                row.get("samplePk") or row.get("timestampGMT") or row.get("date")
            )
            if measured_at is None or not external_key:
                continue
            output.append(
                {
                    "external_key": f"weight:{external_key}",
                    "measured_at": measured_at,
                    "source_date": source_date,
                    "summary": {
                        "weight": row.get("weight"),
                        "bmi": row.get("bmi"),
                        "body_fat": row.get("bodyFat"),
                    },
                    "raw": row,
                }
            )
    return output


def _safe_call(client: Garmin, method_name: str, *args):
    try:
        return getattr(client, method_name)(*args)
    except GarminConnectAuthenticationError:
        raise
    except Exception as exc:
        logger.warning(
            "Garmin endpoint failed client=%s method=%s args=%s: %s",
            getattr(client, "display_name", None) or getattr(client, "full_name", None),
            method_name,
            args,
            exc,
        )
        return None


def _upsert_raw_sample(
    integration: GarminIntegration,
    definition: DataEntryDefinition,
    spec: dict[str, Any],
    sample: dict[str, Any],
) -> str:
    structured_payload = _structured_raw_payload(integration, spec, sample)
    raw_text = _pretty_json(structured_payload.get("raw") or {})
    payload_hash = sha1(raw_text.encode("utf-8")).hexdigest()
    sync_record, created = GarminSyncRecord.objects.select_related(
        "entry__run"
    ).get_or_create(
        integration=integration,
        definition=definition,
        external_key=str(sample.get("external_key") or "").strip(),
        defaults={
            "entity_key": str(spec["entity_key"]),
            "measured_at": sample.get("measured_at"),
            "source_date": sample.get("source_date"),
            "source_meta": _sync_source_meta(sample, payload_hash),
        },
    )
    if (
        not created
        and sync_record.entry_id
        and str((sync_record.source_meta or {}).get("payload_hash") or "")
        == payload_hash
    ):
        _sync_manticore_health_points(
            integration,
            definition,
            spec,
            sample,
            structured_payload,
            sync_record.entry,
        )
        sync_record.measured_at = sample.get("measured_at")
        sync_record.source_date = sample.get("source_date")
        sync_record.source_meta = _sync_source_meta(sample, payload_hash)
        sync_record.save(
            update_fields=["measured_at", "source_date", "source_meta", "updated_at"]
        )
        return "unchanged"

    stats = _entry_stats(raw_text, sample)
    if sync_record.entry_id:
        entry = sync_record.entry
        entry.definition = definition
        entry.original_text = raw_text
        entry.transformed_text = raw_text
        entry.structured_payload = structured_payload
        entry.stats = stats
        entry.save(
            update_fields=[
                "definition",
                "original_text",
                "transformed_text",
                "structured_payload",
                "stats",
                "updated_at",
            ]
        )
        run = entry.run
        run.definition = definition
        run.status = DataEntryRun.Status.SUBMITTED
        run.ai_enabled = False
        run.channel_identifier = f"garmin:{integration.id}"
        run.sender_identifier = f"garmin:{integration.display_name}"
        run.completed_at = timezone.now()
        run.settings = _run_settings(integration, spec, sample)
        run.save(
            update_fields=[
                "definition",
                "status",
                "ai_enabled",
                "channel_identifier",
                "sender_identifier",
                "completed_at",
                "settings",
                "updated_at",
            ]
        )
    else:
        run = DataEntryRun.objects.create(
            user=integration.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
            ai_enabled=False,
            service=GARMIN_SYNC_SERVICE,
            channel_identifier=f"garmin:{integration.id}",
            sender_identifier=f"garmin:{integration.display_name}",
            completed_at=timezone.now(),
            settings=_run_settings(integration, spec, sample),
        )
        entry = DataEntryEntry.objects.create(
            user=integration.user,
            definition=definition,
            run=run,
            original_text=raw_text,
            transformed_text=raw_text,
            structured_payload=structured_payload,
            stats=stats,
        )
        sync_record.entry = entry

    sync_record.entity_key = str(spec["entity_key"])
    sync_record.measured_at = sample.get("measured_at")
    sync_record.source_date = sample.get("source_date")
    sync_record.source_meta = _sync_source_meta(sample, payload_hash)
    sync_record.save(
        update_fields=[
            "entry",
            "entity_key",
            "measured_at",
            "source_date",
            "source_meta",
            "updated_at",
        ]
    )
    _sync_manticore_health_points(
        integration,
        definition,
        spec,
        sample,
        structured_payload,
        entry,
    )
    return "created" if created else "updated"


def _apply_sync_status(
    result_bucket: dict[str, Any], entity_key: str, status: str
) -> None:
    result_bucket[status] += 1
    result_bucket["by_entity"][entity_key][status] += 1


def _sync_garmin_daily_window(
    *,
    client: Garmin,
    integration: GarminIntegration,
    definition_map: dict[str, DataEntryDefinition],
    spec_map: dict[str, dict[str, Any]],
    start_date: date,
    end_date: date,
    results: dict[str, Any],
    available_entity_keys: set[str],
) -> None:
    for current_date in _daterange(start_date, end_date):
        cdate = current_date.isoformat()
        day_payloads = {
            "daily_summary": _safe_call(client, "get_stats", cdate),
            "steps": _safe_call(client, "get_steps_data", cdate),
            "stress": _safe_call(client, "get_stress_data", cdate),
            "body_battery": _safe_call(client, "get_body_battery", cdate),
            "heart_rate": _safe_call(client, "get_heart_rates", cdate),
            "respiration": _safe_call(client, "get_respiration_data", cdate),
            "hrv": _safe_call(client, "get_hrv_data", cdate),
            "sleep_sessions": _safe_call(client, "get_sleep_data", cdate),
            "hydration_daily": _safe_call(client, "get_hydration_data", cdate),
        }
        sample_sets = {
            "daily_summary": _iter_daily_summary_samples(
                current_date, day_payloads["daily_summary"]
            ),
            "steps": _iter_step_samples(current_date, day_payloads["steps"]),
            "stress": _iter_indexed_value_samples(
                cdate=current_date,
                rows=(day_payloads["stress"] or {}).get("stressValuesArray"),
                value_label="stress",
            ),
            "body_battery": _iter_body_battery_samples(
                current_date, day_payloads["body_battery"]
            ),
            "heart_rate": _iter_indexed_value_samples(
                cdate=current_date,
                rows=(day_payloads["heart_rate"] or {}).get("heartRateValues"),
                value_label="heart_rate",
            ),
            "respiration": _iter_indexed_value_samples(
                cdate=current_date,
                rows=(day_payloads["respiration"] or {}).get("respirationValuesArray"),
                value_label="respiration",
            ),
            "hrv_night_summary": _iter_hrv_summary_samples(
                current_date, day_payloads["hrv"]
            ),
            "hrv_night_readings": _iter_hrv_reading_samples(
                current_date, day_payloads["hrv"]
            ),
            "sleep_sessions": _iter_sleep_session_samples(
                current_date, day_payloads["sleep_sessions"]
            ),
            "hydration_daily": _iter_hydration_daily_samples(
                current_date, day_payloads["hydration_daily"]
            ),
        }
        for entity_key, samples in sample_sets.items():
            definition = definition_map[entity_key]
            spec = spec_map[entity_key]
            for sample in samples:
                status = _upsert_raw_sample(integration, definition, spec, sample)
                available_entity_keys.add(entity_key)
                _apply_sync_status(results, entity_key, status)


def _sync_garmin_weight_window(
    *,
    client: Garmin,
    integration: GarminIntegration,
    definition_map: dict[str, DataEntryDefinition],
    spec_map: dict[str, dict[str, Any]],
    start_date: date,
    end_date: date,
    results: dict[str, Any],
    available_entity_keys: set[str],
) -> None:
    weight_payload = _safe_call(
        client,
        "get_weigh_ins",
        start_date.isoformat(),
        end_date.isoformat(),
    )
    for sample in _iter_weight_measurement_range_samples(weight_payload):
        status = _upsert_raw_sample(
            integration,
            definition_map["weight_measurements"],
            spec_map["weight_measurements"],
            sample,
        )
        available_entity_keys.add("weight_measurements")
        _apply_sync_status(results, "weight_measurements", status)


def _sync_garmin_entity_window(
    *,
    client: Garmin,
    integration: GarminIntegration,
    definition_map: dict[str, DataEntryDefinition],
    spec_map: dict[str, dict[str, Any]],
    entity_key: str,
    start_date: date,
    end_date: date,
    results: dict[str, Any],
) -> None:
    if entity_key == "weight_measurements":
        _sync_garmin_weight_window(
            client=client,
            integration=integration,
            definition_map=definition_map,
            spec_map=spec_map,
            start_date=start_date,
            end_date=end_date,
            results=results,
            available_entity_keys={entity_key},
        )
        return
    if entity_key == "activities":
        activities = _is_activity_list(
            client.get_activities(0, GARMIN_ACTIVITY_PAGE_SIZE)
        )
        spec = spec_map[entity_key]
        definition = definition_map[entity_key]
        for sample in _iter_activity_samples(activities):
            source_date = sample.get("source_date")
            if (
                source_date is None
                or source_date < start_date
                or source_date > end_date
            ):
                continue
            status = _upsert_raw_sample(integration, definition, spec, sample)
            _apply_sync_status(results, entity_key, status)
        return

    definition = definition_map[entity_key]
    spec = spec_map[entity_key]
    for current_date in _daterange(start_date, end_date):
        cdate = current_date.isoformat()
        if entity_key == "daily_summary":
            payload = _safe_call(client, "get_stats", cdate)
            samples = _iter_daily_summary_samples(current_date, payload)
        elif entity_key == "steps":
            payload = _safe_call(client, "get_steps_data", cdate)
            samples = _iter_step_samples(current_date, payload)
        elif entity_key == "stress":
            payload = _safe_call(client, "get_stress_data", cdate)
            samples = _iter_indexed_value_samples(
                cdate=current_date,
                rows=(payload or {}).get("stressValuesArray"),
                value_label="stress",
            )
        elif entity_key == "body_battery":
            payload = _safe_call(client, "get_body_battery", cdate)
            samples = _iter_body_battery_samples(current_date, payload)
        elif entity_key == "heart_rate":
            payload = _safe_call(client, "get_heart_rates", cdate)
            samples = _iter_indexed_value_samples(
                cdate=current_date,
                rows=(payload or {}).get("heartRateValues"),
                value_label="heart_rate",
            )
        elif entity_key == "respiration":
            payload = _safe_call(client, "get_respiration_data", cdate)
            samples = _iter_indexed_value_samples(
                cdate=current_date,
                rows=(payload or {}).get("respirationValuesArray"),
                value_label="respiration",
            )
        elif entity_key == "hrv_night_summary":
            payload = _safe_call(client, "get_hrv_data", cdate)
            samples = _iter_hrv_summary_samples(current_date, payload)
        elif entity_key == "hrv_night_readings":
            payload = _safe_call(client, "get_hrv_data", cdate)
            samples = _iter_hrv_reading_samples(current_date, payload)
        elif entity_key == "sleep_sessions":
            payload = _safe_call(client, "get_sleep_data", cdate)
            samples = _iter_sleep_session_samples(current_date, payload)
        elif entity_key == "hydration_daily":
            payload = _safe_call(client, "get_hydration_data", cdate)
            samples = _iter_hydration_daily_samples(current_date, payload)
        else:
            samples = []
        for sample in samples:
            status = _upsert_raw_sample(integration, definition, spec, sample)
            _apply_sync_status(results, entity_key, status)


def sync_garmin_integration_raw(integration: GarminIntegration) -> dict[str, Any]:
    return sync_garmin_integration_raw_with_target(
        integration,
        history_days_target=int(
            getattr(integration, "loaded_history_days", GARMIN_INCREMENTAL_HISTORY_DAYS)
            or GARMIN_INCREMENTAL_HISTORY_DAYS
        ),
    )


def sync_garmin_integration_raw_with_target(
    integration: GarminIntegration,
    *,
    history_days_target: int,
) -> dict[str, Any]:
    client = _load_client_for_integration(integration)
    definition_map = _definition_map_for_integration(integration)
    spec_map = _entity_spec_map()
    activity_definition = definition_map["activities"]
    target_days = max(int(history_days_target or GARMIN_INCREMENTAL_HISTORY_DAYS), 1)
    activities = _fetch_activity_history(
        client,
        full_history=not bool(integration.last_sync_succeeded_at),
    )
    start_date, end_date = _daily_range_for_sync(
        integration,
        activities,
        history_days_target=target_days,
    )
    results = {
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "by_entity": {
            key: {"created": 0, "updated": 0, "unchanged": 0} for key in spec_map
        },
        "date_range": [start_date.isoformat(), end_date.isoformat()],
    }
    available_entity_keys: set[str] = set()

    integration.last_sync_started_at = timezone.now()
    integration.status = GarminIntegration.Status.CONNECTING
    integration.last_sync_error = ""
    integration.save(
        update_fields=[
            "last_sync_started_at",
            "status",
            "last_sync_error",
            "updated_at",
        ]
    )

    try:
        for sample in _iter_activity_samples(activities):
            status = _upsert_raw_sample(
                integration,
                activity_definition,
                spec_map["activities"],
                sample,
            )
            available_entity_keys.add("activities")
            _apply_sync_status(results, "activities", status)

        _sync_garmin_daily_window(
            client=client,
            integration=integration,
            definition_map=definition_map,
            spec_map=spec_map,
            start_date=start_date,
            end_date=end_date,
            results=results,
            available_entity_keys=available_entity_keys,
        )

        _sync_garmin_weight_window(
            client=client,
            integration=integration,
            definition_map=definition_map,
            spec_map=spec_map,
            start_date=end_date - timedelta(days=GARMIN_WEIGHT_HISTORY_DAYS),
            end_date=end_date,
            results=results,
            available_entity_keys=available_entity_keys,
        )

        cleanup_result = cleanup_garmin_definitions(
            integration,
            available_entity_keys=available_entity_keys,
        )
        results["deleted_definitions"] = cleanup_result["deleted_definition_names"]

    except ValueError:
        raise
    except Exception as exc:
        integration.status = GarminIntegration.Status.SYNC_FAILED
        integration.last_sync_error = str(exc).strip() or "Garmin raw sync failed."
        integration.save(update_fields=["status", "last_sync_error", "updated_at"])
        raise ValueError(integration.last_sync_error) from exc

    integration.last_sync_succeeded_at = timezone.now()
    integration.last_sync_cursor = end_date.isoformat()
    integration.status = GarminIntegration.Status.CONNECTED
    integration.last_sync_error = ""
    integration.save(
        update_fields=[
            "last_sync_succeeded_at",
            "last_sync_cursor",
            "status",
            "last_sync_error",
            "updated_at",
        ]
    )
    refresh_garmin_loaded_history_window(integration)
    return results


def expand_garmin_integration_history(
    integration: GarminIntegration,
) -> tuple[int, dict[str, Any]]:
    current_days = max(
        int(getattr(integration, "loaded_history_days", 0) or 0),
        GARMIN_INCREMENTAL_HISTORY_DAYS,
    )
    oldest_loaded = getattr(integration, "loaded_history_start_date", None)
    newest_loaded = (
        getattr(integration, "loaded_history_end_date", None) or date.today()
    )
    if oldest_loaded is None:
        refresh_garmin_loaded_history_window(integration)
        oldest_loaded = getattr(integration, "loaded_history_start_date", None)
        newest_loaded = (
            getattr(integration, "loaded_history_end_date", None) or date.today()
        )
    if oldest_loaded is None:
        next_target_days = current_days + GARMIN_INCREMENTAL_HISTORY_DAYS
        result = sync_garmin_integration_raw_with_target(
            integration,
            history_days_target=next_target_days,
        )
        integration.refresh_from_db(fields=["loaded_history_days"])
        return int(integration.loaded_history_days or next_target_days), result

    next_start_date = oldest_loaded - timedelta(days=GARMIN_INCREMENTAL_HISTORY_DAYS)
    next_end_date = oldest_loaded - timedelta(days=1)
    client = _load_client_for_integration(integration)
    definition_map = _definition_map_for_integration(integration)
    spec_map = _entity_spec_map()
    results = {
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "by_entity": {
            key: {"created": 0, "updated": 0, "unchanged": 0} for key in spec_map
        },
        "date_range": [next_start_date.isoformat(), next_end_date.isoformat()],
        "deleted_definitions": [],
    }
    available_entity_keys = set(
        DataEntryDefinition.objects.filter(
            group=integration.group, settings__source="garmin"
        ).values_list("settings__entity_key", flat=True)
    )

    integration.last_sync_started_at = timezone.now()
    integration.status = GarminIntegration.Status.CONNECTING
    integration.last_sync_error = ""
    integration.save(
        update_fields=[
            "last_sync_started_at",
            "status",
            "last_sync_error",
            "updated_at",
        ]
    )

    try:
        _sync_garmin_daily_window(
            client=client,
            integration=integration,
            definition_map=definition_map,
            spec_map=spec_map,
            start_date=next_start_date,
            end_date=next_end_date,
            results=results,
            available_entity_keys=available_entity_keys,
        )
        _sync_garmin_weight_window(
            client=client,
            integration=integration,
            definition_map=definition_map,
            spec_map=spec_map,
            start_date=next_start_date,
            end_date=next_end_date,
            results=results,
            available_entity_keys=available_entity_keys,
        )
    except ValueError:
        raise
    except Exception as exc:
        integration.status = GarminIntegration.Status.SYNC_FAILED
        integration.last_sync_error = (
            str(exc).strip() or "Garmin staged history sync failed."
        )
        integration.save(update_fields=["status", "last_sync_error", "updated_at"])
        raise ValueError(integration.last_sync_error) from exc

    integration.last_sync_succeeded_at = timezone.now()
    integration.last_sync_cursor = next_end_date.isoformat()
    integration.status = GarminIntegration.Status.CONNECTED
    integration.last_sync_error = ""
    integration.save(
        update_fields=[
            "last_sync_succeeded_at",
            "last_sync_cursor",
            "status",
            "last_sync_error",
            "updated_at",
        ]
    )
    refresh_garmin_loaded_history_window(integration)
    integration.refresh_from_db(fields=["loaded_history_days"])
    return int(
        integration.loaded_history_days
        or (current_days + GARMIN_INCREMENTAL_HISTORY_DAYS)
    ), results


def expand_garmin_definition_history(
    integration: GarminIntegration,
    definition: DataEntryDefinition,
) -> tuple[int, dict[str, Any]]:
    entity_key = str((definition.settings or {}).get("entity_key") or "").strip()
    if not entity_key:
        raise ValueError("Garmin definition is missing an entity key.")
    bounds = GarminSyncRecord.objects.filter(definition=definition).aggregate(
        min_source_date=Min("source_date"),
        max_source_date=Max("source_date"),
    )
    oldest_loaded = bounds.get("min_source_date")
    newest_loaded = bounds.get("max_source_date") or date.today()
    if oldest_loaded is None:
        result = sync_garmin_integration_raw_with_target(
            integration,
            history_days_target=GARMIN_INCREMENTAL_HISTORY_DAYS,
        )
        return loaded_history_days_for_definition(definition), result

    next_start_date = oldest_loaded - timedelta(days=GARMIN_INCREMENTAL_HISTORY_DAYS)
    next_end_date = oldest_loaded - timedelta(days=1)
    client = _load_client_for_integration(integration)
    definition_map = _definition_map_for_integration(integration)
    spec_map = _entity_spec_map()
    results = {
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "by_entity": {
            key: {"created": 0, "updated": 0, "unchanged": 0} for key in spec_map
        },
        "date_range": [next_start_date.isoformat(), next_end_date.isoformat()],
        "deleted_definitions": [],
    }

    integration.last_sync_started_at = timezone.now()
    integration.status = GarminIntegration.Status.CONNECTING
    integration.last_sync_error = ""
    integration.save(
        update_fields=[
            "last_sync_started_at",
            "status",
            "last_sync_error",
            "updated_at",
        ]
    )
    try:
        _sync_garmin_entity_window(
            client=client,
            integration=integration,
            definition_map=definition_map,
            spec_map=spec_map,
            entity_key=entity_key,
            start_date=next_start_date,
            end_date=next_end_date,
            results=results,
        )
    except ValueError:
        raise
    except Exception as exc:
        integration.status = GarminIntegration.Status.SYNC_FAILED
        integration.last_sync_error = (
            str(exc).strip() or "Garmin staged graph load failed."
        )
        integration.save(update_fields=["status", "last_sync_error", "updated_at"])
        raise ValueError(integration.last_sync_error) from exc

    integration.last_sync_succeeded_at = timezone.now()
    integration.last_sync_cursor = newest_loaded.isoformat()
    integration.status = GarminIntegration.Status.CONNECTED
    integration.last_sync_error = ""
    integration.save(
        update_fields=[
            "last_sync_succeeded_at",
            "last_sync_cursor",
            "status",
            "last_sync_error",
            "updated_at",
        ]
    )
    refresh_garmin_loaded_history_window(integration)
    return loaded_history_days_for_definition(definition), results
