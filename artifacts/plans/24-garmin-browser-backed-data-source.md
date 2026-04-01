# Plan: Garmin Browser-Backed Data Source

## Objective
Add Garmin Connect ingestion to Gather as a browser-mediated data source that imports health and activity data into the existing `DataEntry` and graphing pipeline without treating Garmin as a chat transport.

## Why This Shape Fits Gather

- Gather already has a first-class data capture pipeline:
  - definitions and groups in [core/models.py](/code/xf/gather/core/models.py#L2257)
  - persistence in [core/models.py](/code/xf/gather/core/models.py#L2535)
  - graph consumers in [core/views/data_entry.py](/code/xf/gather/core/views/data_entry.py#L1608)
- Gather already has a scheduler process we can extend in [core/management/commands/scheduling.py](/code/xf/gather/core/management/commands/scheduling.py#L1).
- Gather already has generic sync and health logging surfaces:
  - [core/models.py](/code/xf/gather/core/models.py#L3010)
  - [core/models.py](/code/xf/gather/core/models.py#L450)
- Garmin should not reuse chat `SERVICE_CHOICES`; it is a provider-backed import source, not a messaging runtime.

## Current Constraints

### External
- `garth` was deprecated on March 27, 2026 after Garmin changed auth.
- Recent Garmin community reports indicate Cloudflare TLS fingerprinting now blocks non-browser clients.
- Playwright/browser-context approaches appear to be the surviving workaround.

### Internal
- `gather` has no obvious existing generic encrypted-field storage helper for third-party session material.
- `DataEntry` currently expects user-entered or scheduled capture flows, so Garmin import must create entries programmatically and idempotently.
- The scheduler currently drives only `data_entry.process_scheduler_tick(service="xmpp")`, so Garmin polling needs either a sibling job or an extension point.

## Deliverable Shape

Phase 0 output should be a working spike that can:
- open a real Chromium session
- let a user authenticate to Garmin Connect
- fetch a minimum set of daily metrics
- hand normalized JSON back to Gather

Phase 1+ output should be:
- a per-user Garmin integration config
- a manual “Sync now” button
- scheduled incremental sync
- imported metric series visible in existing Gather graphs

## Recommended Files and Responsibilities

### New model and sync metadata
- [core/models.py](/code/xf/gather/core/models.py)
- new migration under [core/migrations](/code/xf/gather/core/migrations)

### Garmin integration runtime
- new module: `core/integrations/garmin.py`
- optional bridge client module: `core/integrations/garmin_bridge.py`
- optional normalization module: `core/integrations/garmin_normalize.py`

### Settings and UI
- [core/views/data_entry.py](/code/xf/gather/core/views/data_entry.py)
- [app/urls.py](/code/xf/gather/app/urls.py)
- new templates under `core/templates/partials/gatherers/` or a dedicated Garmin partial
- [core/settings_navigation.py](/code/xf/gather/core/settings_navigation.py) only if we add a distinct subpage

### Scheduler and commands
- [core/management/commands/scheduling.py](/code/xf/gather/core/management/commands/scheduling.py)
- new management commands:
  - `garmin_sync`
  - `garmin_auth_bridge` or similar if run as an internal helper

### Tests
- new tests alongside:
  - [core/tests/test_data_entry_gateway.py](/code/xf/gather/core/tests/test_data_entry_gateway.py)
  - [core/tests/test_data_entry_settings_page.py](/code/xf/gather/core/tests/test_data_entry_settings_page.py)
- new focused modules:
  - `core/tests/test_garmin_integration.py`
  - `core/tests/test_garmin_importer.py`
  - `core/tests/test_garmin_settings_page.py`

## Schema Plan

### 1. Add `GarminIntegration`

Recommended fields:
- `user`
- `enabled`
- `status`
  - `disconnected`
  - `connecting`
  - `connected`
  - `reauth_required`
  - `sync_failed`
- `bridge_mode`
  - default: `playwright`
- `display_name`
- `session_payload`
- `session_acquired_at`
- `session_validated_at`
- `session_expires_at`
- `last_sync_started_at`
- `last_sync_succeeded_at`
- `last_sync_cursor`
- `last_sync_error`
- `backfill_days`
- `metric_settings`
- `created_at`
- `updated_at`

Notes:
- `metric_settings` should be JSON and control which metrics are imported.
- `last_sync_cursor` can hold the last successful day or other bridge-specific incremental marker.
- `session_payload` should be encrypted at rest before production rollout.

### 2. Add a data-import dedupe model or deterministic key strategy

Two acceptable implementations:

Option A:
- New model `GarminImportCursor` or `GarminImportedRecord`
- fields:
  - `integration`
  - `record_type`
  - `provider_key`
  - `logical_date`
  - `entry`
  - `payload_hash`

Option B:
- Store provider ids and dedupe keys inside `DataEntryEntry.stats` or `structured_payload`
- use deterministic lookup before insert

Recommendation:
- Start with Option B for speed if the lookup path stays simple.
- Move to Option A if activity import gets more complex.

### 3. Stable `DataEntryDefinition` rows

Create or upsert a default Garmin group and definition set:

- `garmin_steps`
- `garmin_calories`
- `garmin_resting_hr`
- `garmin_body_battery`
- `garmin_sleep_score`
- `garmin_sleep_duration_minutes`
- `garmin_hrv`
- `garmin_weight`
- `garmin_body_fat`
- `garmin_activity_summary`

Suggested group:
- `Garmin`

Suggested definition mapping:
- numeric metrics use `FLOAT` or `INTEGER`
- activities use `SESSION_LOG` or `STRING`

Recommendation:
- use numeric definitions for time-series metrics
- use `STRING` initially for `garmin_activity_summary` with structured payload carrying the useful fields

## Runtime Plan

### Phase 0: Browser Bridge Spike

Goal:
- prove that Gather can fetch Garmin data through a real browser session

Checklist:
- create `core/integrations/garmin_bridge.py`
- implement a narrow interface:
  - `begin_auth_session(user_id) -> auth_handle`
  - `complete_auth_session(auth_handle) -> session_payload`
  - `validate_session(session_payload) -> bool`
  - `fetch_daily_metrics(session_payload, start_date, end_date) -> dict`
  - `fetch_recent_activities(session_payload, start_date, end_date) -> list`
- decide whether the bridge runs:
  - in-process via Playwright Python, or
  - out-of-process via Node/Playwright helper

Recommendation:
- spike out-of-process first if it gets us to proof-of-life faster
- converge on the simplest deployable path after the spike

Exit criteria:
- browser login works with a real test account
- a saved session can be validated later
- at least steps, resting HR, sleep, and one activity can be fetched

### Phase 1: Gather-side persistence and settings

Checklist:
- add `GarminIntegration` model + migration
- add helper:
  - `get_or_create_default_garmin_group(user)`
  - `ensure_default_garmin_definitions(user)`
- add settings UI in [core/views/data_entry.py](/code/xf/gather/core/views/data_entry.py)
- add routes in [app/urls.py](/code/xf/gather/app/urls.py)
- add view actions:
  - `garmin_connect_start`
  - `garmin_connect_complete`
  - `garmin_sync_now`
  - `garmin_disconnect`
  - `garmin_update_settings`

UI requirements:
- current connection state
- last successful sync
- last error
- reauth required badge
- metric toggles
- backfill days
- manual sync button

Recommendation:
- place Garmin controls on the main Gather settings page first rather than creating a separate nav node

### Phase 2: Importer

Create importer functions:
- `normalize_daily_metrics(raw_payload) -> list[NormalizedMetric]`
- `normalize_activities(raw_payload) -> list[NormalizedActivity]`
- `import_metric_rows(integration, rows) -> ImportSummary`
- `import_activity_rows(integration, rows) -> ImportSummary`

Normalized metric shape:
- `metric`
- `logical_date`
- `value`
- `unit`
- `provider_key`
- `raw_meta`

Normalized activity shape:
- `provider_key`
- `logical_date`
- `activity_type`
- `title`
- `duration_seconds`
- `distance_meters`
- `average_hr`
- `calories`
- `raw_meta`

Persistence rules:
- one daily metric row per user + metric + logical date
- one activity row per provider activity id
- imported rows should create `DataEntryEntry` directly
- do not fabricate `DataEntryRun` unless the reporting UX strictly requires it

Recommendation:
- write directly to `DataEntryEntry` first
- keep `stats={"source":"garmin","imported":true,"dedupe_key":"..."}` on each row

### Phase 3: Sync orchestration

Create a top-level sync function:
- `sync_garmin_integration(integration, *, full_backfill=False, now=None) -> dict`

Checklist:
- validate session
- if invalid:
  - mark integration `reauth_required`
  - log `ExternalSyncEvent` failure
  - record degraded `AdapterHealthEvent`
- if valid:
  - derive start/end date
  - fetch daily metrics
  - fetch activities
  - import normalized rows
  - update cursors and timestamps
  - record `ExternalSyncEvent` success
  - record healthy `AdapterHealthEvent` if transitioning from failure

### Phase 4: Scheduler integration

Extend [core/management/commands/scheduling.py](/code/xf/gather/core/management/commands/scheduling.py#L1) with a second scheduled job or a shared dispatch job.

Recommended additions:
- job `garmin_job(interval_seconds)`
- configurable interval default:
  - every 6 hours for background sync

Sync selection rules:
- `enabled=True`
- `status in ("connected", "sync_failed")`
- `reauth_required` should not auto-run
- use per-user throttling to avoid hammering Garmin

Recommendation:
- keep Garmin scheduling separate from `data_entry.process_scheduler_tick`
- do not overload the existing XMPP-oriented data-entry scheduler summary

### Phase 5: Graph and data UX

Checklist:
- ensure default Garmin numeric definitions appear in graph selection
- add a Garmin summary card to the Gather settings page or graphs launcher
- show “last value” and “freshness” for key metrics
- optionally add quick-launch chart buttons:
  - steps
  - sleep score
  - resting HR
  - weight

No custom graph system is needed for v1.

## Concrete Implementation Checklist

### Milestone A: Proof of life
- [ ] choose bridge runtime: Python Playwright or external helper
- [ ] implement auth/session spike
- [ ] validate target endpoints with a real account
- [ ] document session lifetime and failure modes

### Milestone B: Schema and settings
- [ ] add `GarminIntegration` model
- [ ] add migration
- [ ] add default Garmin gather group/definitions helper
- [ ] add settings UI and routes
- [ ] add “Sync now” action

### Milestone C: Import pipeline
- [ ] build normalizers
- [ ] build idempotent importer
- [ ] import numeric daily metrics
- [ ] import activity summaries
- [ ] verify rows appear in existing graphs

### Milestone D: Scheduling and health
- [ ] add scheduled Garmin sync job
- [ ] write `ExternalSyncEvent` rows
- [ ] write `AdapterHealthEvent` rows
- [ ] add log redaction for session payloads and cookies

### Milestone E: Hardening
- [ ] implement encrypted storage for session payload
- [ ] add rate limiting and backoff
- [ ] add reconnect UX
- [ ] add admin diagnostics for last bridge error

## Testing Checklist

### Unit
- [ ] Garmin config validation
- [ ] metric normalization
- [ ] activity normalization
- [ ] importer idempotency
- [ ] cursor calculation
- [ ] error classification into `reauth_required` vs transient failure

### View and settings
- [ ] settings page renders Garmin controls
- [ ] connect/disconnect actions work
- [ ] metric toggle updates persist
- [ ] sync-now action returns success and error states correctly

### Integration
- [ ] manual sync imports rows
- [ ] second sync does not duplicate rows
- [ ] expired session moves integration to `reauth_required`
- [ ] graphs show imported numeric definitions

## Open Design Decisions

### 1. Bridge runtime
Decision needed:
- Python Playwright inside app environment
- separate helper process

Recommendation:
- separate helper process for the initial spike

### 2. Secret/session encryption
Decision needed:
- add encrypted model field pattern
- or keep bridge-owned session state outside Django DB and store only a pointer

Recommendation:
- for the first spike, let the bridge own the raw session file and store only a handle/path reference in Django
- before production, replace raw path exposure with a proper encrypted indirection

### 3. Activity modeling
Decision needed:
- activity summaries as `STRING`
- or custom richer row model

Recommendation:
- `STRING` plus structured payload first
- custom model only if activity UX needs separate querying beyond graphs

## Risks

### High
- Garmin may further change browser or anti-bot behavior and break the bridge.

### Medium
- session state may expire often enough to force frequent reconnects
- Playwright/Chromium increases ops complexity

### Low
- Gather-side import and graphs are low risk once stable data fetch exists

## Acceptance Criteria

- A user can connect Garmin through a browser-mediated flow.
- Gather can import at least four daily numeric metrics and recent activity summaries.
- Imported numeric metrics appear in existing Gather graph widgets without bespoke chart code.
- Sync is idempotent across reruns.
- Expired sessions are reported clearly as reconnect-required.
