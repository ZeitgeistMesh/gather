# Gather

Gather is a multi-transport communication workspace that unifies Signal, WhatsApp, Instagram, and XMPP into one operator interface with AI-assisted analysis, drafting, and mitigation workflows.

> Start with `INSTALL.md` first. This README focuses on capabilities and operation modes.

Deployment note:

- Gather is normally served behind an external host nginx.
- Keep one consolidated `/ws/` proxy block to the ASGI socket for websocket features.
- The websocket endpoints already use signed Gather tokens, so the `/ws/` block should not add a second host-level `auth_request` layer.

## What Gather Does

- Unifies chats from multiple protocols in one interface.
- Keeps conversation history in a shared model (`Person`, `PersonIdentifier`, `ChatSession`, `Message`).
- Supports manual, queue-driven, and AI-assisted outbound messaging.
- Supports canonical task creation from chat commands, web UI, and MCP tooling.
- Bridges messages across transports (including XMPP) with attachment handling.
- Tracks delivery/read metadata and typing state events.
- Can dual-write canonical behavioral events to Manticore for time-series analysis.
- Includes `gia_analysis` for rolling behavioral metric aggregation into Manticore.
- Includes `prune_behavioral_orm_data` to keep Django event shadow tables bounded once Manticore is primary.
- Garmin health graph points are isolated by per-link source namespace and stored in Manticore for bounded chart reads.
- Provides AI workspace analytics, mitigation plans, and insight visualizations.
- Exposes fine-grained capability policy controls for gateway commands, task intake, and command execution.
- Separates XMPP encryption controls into plaintext rejection, component-chat encryption, and relayed-contact encryption.
- Supports gatherer OCR from XMPP-uploaded photos so non-image gatherers can store extracted text without persisting the original image in Django ORM.

## Operation Modes

## 1) Service Management Mode

Entry points:

- `/services/signal/`
- `/services/whatsapp/`
- `/services/instagram/`
- `/settings/admin/services/garmin/`

Capabilities:

- Account linking/unlinking.
- Garmin account auth with mobile SSO token storage for Gather-backed imports.
- Contact and chat discovery views.
- Message list inspection (service-native views).
- Runtime state visibility (connection/linking behavior through logs + UI state).

## 2) Manual Compose Mode

Entry points:

- `/compose/page/`
- `/compose/widget/`
- `/compose/workspace/`

Capabilities:

- Per-person/per-service chat thread view.
- Outbound send with runtime handoff for relevant services.
- Thread refresh/history sync path.
- Real-time updates via compose websocket path (with fallback behavior).
- Inline metadata for delivery/read timing.
- Latency and block-gap indicators for conversational cadence.

Compose operational behaviors:

- Manual sends are persisted to history and propagated to runtime transports.
- Runtime command-result polling handles queued sends where needed.
- Attachments are normalized through shared transport media prep logic.
- Blob URLs are fallback paths; source/shared media URLs are preferred when available.

## 3) AI Workspace Mode

Entry point:

- `/ai/workspace/`

Capabilities:

- Person-centric workspace widgets and timelines.
- Draft generation, summary generation, quick insights.
- Insight detail pages and graph visualizations.
- Mitigation planning (rules, games, corrections, fundamentals, automation settings).
- Engage flows (preview + send).

## 4) Queue / Approval Mode

Entry points:

- `/queue/<type>/`
- API:
  - `/api/v1/queue/message/accept/<message_id>/`
  - `/api/v1/queue/message/reject/<message_id>/`

Capabilities:

- Hold suggested outbound actions.
- Human acceptance/rejection gates.
- Queue-first messaging flows for controlled operations.

## 5) OSINT Mode

Entry points:

- `/search/<type>/`
- `/osint/workspace/`

Capabilities:

- Search pages and widgets for scoped entity views.
- Workspace tab widgets and cross-context lookup UX.
- Foundation for auto-search workflows and graph/widget integration.

## 6) Cross-Protocol Bridge Mode

Core behavior:

- Inbound and outbound events are routed through UR runtime.
- XMPP bridge supports text, attachments, typing, and chat-state paths.
- Signal and WhatsApp media relay paths are normalized via shared transport/media logic.

## Settings Model

- `Security > Encryption`: transport-level XMPP/OMEMO controls, observed client state, and discovered key trust management.
- `Security > Permissions`: fine-grained capability policy by scope, service, and channel pattern.
- `Modules > Commands`: command profiles, bindings, and delivery behavior.
- `Modules > Task Automation`: task extraction defaults, channel overrides, and provider approval routing.
- `Modules > Business Plans`: generated document inbox and editor.

Key design points:

- Prefer shared media preparation over per-service duplicated logic.
- Preserve attachment semantics (image/video/audio/document) by MIME and filename inference.
- Avoid leaking internal `/compose/media/blob/...` links as transport relay text for attachment-only events.

## Runtime Architecture

Core components:

- `core/modules/router.py`: Unified Router runtime orchestration.
- `core/clients/transport.py`: Shared send/typing/attachment prep/runtime-command layer.
- `core/clients/signal.py`, `core/clients/signalapi.py`: Signal event + REST transport handling.
- `core/clients/whatsapp.py`: Neonize-backed runtime transport.
- `core/clients/xmpp.py`: XMPP component bridge and media upload relay.
- `rust/manticore-mcp-worker`: optional ultra-light MCP frontend for direct Manticore status/query/maintenance.
- `core/views/compose.py`: Manual compose UX, polling/ws, send pipeline, media blob endpoint.
- `core/tasks/engine.py`: Canonical task creation/completion helpers used by chat commands and UI.
- `core/views/workspace.py`: AI workspace operations and insight surfaces.
- `core/views/osint.py`: Search/workspace OSINT interactions.

Services in compose stack:

- `app` (single ASGI web runtime for HTTP and websockets)
- `ur` (runtime router)
- `scheduling`
- `redis`
- `signal-cli-rest-api` when `SIGNAL_ENABLED=true`
- one-shot startup services (`migration`, `collectstatic`)

Deployment note:

- Gather is normally served behind an external host nginx. Keep one consolidated
  `/ws/` proxy block to the ASGI socket for all websocket features.

## Interface Setup (Inside the App)

After environment setup from `INSTALL.md`:

1. Sign in as an admin user.
2. Open service pages and link required accounts.
3. Create/verify `Person` entries and `PersonIdentifier` mappings.
4. Open manual compose and test per-service send/receive.
5. Open AI workspace for analysis/mitigation workflows.
6. Verify queue workflows if approval mode is used.
7. Verify task creation from `/tasks/`, `.tasks add <project> :: <title>`, or scoped `.task add <title>`.

Recommended functional smoke test:

- Signal -> web compose history
- WhatsApp -> web compose history
- XMPP -> service relay and back
- attachment send in both directions where bridge is enabled

## Important Operational Notes

- After runtime code changes, restart runtime services before validation.
- Full environment recycle convention: `make stop && make run`.
- Set `SIGNAL_ENABLED=false` in `stack.env` to keep the Signal REST runtime and router client from starting.
- If single-service restart fails due to dependency state, use full recycle.
- Local repository checks are available via `make pre-commit`; use `make pre-commit-glibc` when you want libc-based `env`/`genv` selection.

## Security & Reliability Notes

- Keep upload endpoints on modern TLS (`TLSv1.2` + `TLSv1.3`) with valid chain.
- Keep logs high-signal in production; use debug-gated diagnostics temporarily.
- Preserve symmetry across transports where protocol capabilities permit.

## Documentation Map

- `INSTALL.md`: installation, env, startup, restart, troubleshooting.
- `LLM_CODING_STANDARDS.md`: coding-agent standards and repository practices.
- This `README.md`: capability map, operation modes, architecture, interface workflow.
