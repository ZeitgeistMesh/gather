from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

from django.test import TestCase
from django.urls import reverse

from core.models import (
    BusinessPlanDocument,
    ChatSession,
    ChatTaskSource,
    CommandAction,
    CommandChannelBinding,
    CommandProfile,
    Message,
    MessageEvent,
    Person,
    PersonIdentifier,
    TaskProject,
    User,
    WorkspaceConversation,
)
from core.messaging import media_bridge
from core.views.compose import COMPOSE_ASSET_VERSION


class ComposeSendCapabilityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("compose-send", "send@example.com", "pw")
        self.client.force_login(self.user)

    def _enable_bp_for_signal_chat(self, identifier="+15551230000"):
        person = Person.objects.create(user=self.user, name="BP Person")
        person_identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=person,
            service="signal",
            identifier=identifier,
        )
        profile = CommandProfile.objects.create(
            user=self.user,
            slug="bp",
            name="Business Plan",
            enabled=True,
            trigger_token=".bp",
            reply_required=True,
            exact_match_only=True,
        )
        CommandChannelBinding.objects.create(
            profile=profile,
            direction="ingress",
            service="signal",
            channel_identifier=identifier,
            enabled=True,
        )
        for action_type, position in (
            ("extract_bp", 0),
            ("save_document", 1),
            ("post_result", 2),
        ):
            CommandAction.objects.create(
                profile=profile,
                action_type=action_type,
                enabled=True,
                position=position,
            )
        return person, person_identifier

    @patch("core.views.compose.transport.enqueue_runtime_command")
    @patch("core.views.compose.transport.send_message_raw", new_callable=AsyncMock)
    def test_unsupported_send_fails_fast_without_dispatch(
        self,
        mocked_send_message_raw,
        mocked_enqueue_runtime_command,
    ):
        response = self.client.post(
            reverse("compose_send"),
            {
                "service": "xmpp",
                "identifier": "person@example.com",
                "text": "hello",
                "failsafe_arm": "1",
                "failsafe_confirm": "1",
            },
        )

        self.assertEqual(200, response.status_code)
        payload = json.loads(response.headers["HX-Trigger"])["composeSendResult"]
        self.assertFalse(payload["ok"])
        self.assertEqual("warning", payload["level"])
        self.assertIn("Send not supported:", payload["message"])
        mocked_send_message_raw.assert_not_awaited()
        mocked_enqueue_runtime_command.assert_not_called()

    def test_compose_page_displays_send_disabled_reason_for_unsupported_service(self):
        response = self.client.get(
            reverse("compose_page"),
            {
                "service": "xmpp",
                "identifier": "person@example.com",
            },
        )

        self.assertEqual(200, response.status_code)
        content = response.content.decode("utf-8")
        self.assertIn("Send disabled:", content)
        self.assertIn("compose-send-btn", content)

    def test_compose_page_uses_humanized_browser_title(self):
        response = self.client.get(
            reverse("compose_page"),
            {
                "service": "signal",
                "identifier": "+15551230000",
            },
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(
            response, "<title>Compose Page · Gather</title>", html=False
        )

    def test_compose_page_uses_external_compose_assets(self):
        response = self.client.get(
            reverse("compose_page"),
            {
                "service": "signal",
                "identifier": "+15551230000",
            },
        )

        self.assertEqual(200, response.status_code)
        content = response.content.decode("utf-8")
        self.assertIn(
            f"/static/css/compose-panel.css?v={COMPOSE_ASSET_VERSION}",
            content,
        )
        self.assertIn(
            f"/static/js/compose-panel-core.js?v={COMPOSE_ASSET_VERSION}",
            content,
        )
        self.assertIn(
            f"/static/js/compose-panel-thread.js?v={COMPOSE_ASSET_VERSION}",
            content,
        )
        self.assertIn(
            f"/static/js/compose-panel-send.js?v={COMPOSE_ASSET_VERSION}",
            content,
        )
        self.assertIn(
            f"/static/js/compose-panel.js?v={COMPOSE_ASSET_VERSION}",
            content,
        )
        self.assertNotIn("const initialTyping = JSON.parse(", content)
        self.assertNotIn("data-drafts-url=", content)
        self.assertNotIn("data-summary-url=", content)
        self.assertNotIn("data-quick-insights-url=", content)
        self.assertNotIn("data-toggle-command-url=", content)
        self.assertNotIn("data-engage-preview-url=", content)
        self.assertNotIn("data-engage-send-url=", content)
        self.assertNotIn("compose-ticks", content)
        self.assertNotIn("compose-receipt-modal", content)

    def test_compose_page_shows_chat_feature_controls(self):
        project = TaskProject.objects.create(user=self.user, name="Compose Tasks")
        ChatTaskSource.objects.create(
            user=self.user,
            service="signal",
            channel_identifier="+15551230000",
            project=project,
            settings={"announce_task_id": True},
            enabled=True,
        )

        response = self.client.get(
            reverse("compose_page"),
            {
                "service": "signal",
                "identifier": "+15551230000",
            },
        )

        self.assertEqual(200, response.status_code)
        content = response.content.decode("utf-8")
        self.assertIn("Features", content)
        self.assertIn("Business Plans", content)
        self.assertIn("Tasks", content)
        self.assertIn("Task ID replies", content)
        self.assertIn(reverse("compose_toggle_command"), content)

    def test_compose_toggle_command_hx_returns_feature_controls_partial(self):
        response = self.client.post(
            reverse("compose_toggle_command"),
            {
                "service": "signal",
                "identifier": "+15551230000",
                "slug": "bp",
                "enabled": "1",
                "panel_id": "compose-panel-test",
            },
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        content = response.content.decode("utf-8")
        self.assertIn('id="compose-panel-test-feature-controls"', content)
        self.assertIn("Business Plans", content)
        self.assertIn("Disable", content)
        self.assertIn("Business Plans enabled for this chat.", content)

    @patch("core.views.compose.process_inbound_translation", new_callable=AsyncMock)
    @patch("core.views.compose.process_inbound_assist", new_callable=AsyncMock)
    @patch("core.views.compose.transport.enqueue_runtime_command")
    @patch("core.views.compose.transport.get_runtime_client")
    @patch("core.views.compose.transport.send_message_raw", new_callable=AsyncMock)
    def test_compose_send_preserves_external_reply_source_for_queued_signal_send(
        self,
        mocked_send_message_raw,
        mocked_get_runtime_client,
        mocked_enqueue_runtime_command,
        mocked_process_inbound_assist,
        mocked_process_inbound_translation,
    ):
        person = Person.objects.create(user=self.user, name="Reply Person")
        person_identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=person,
            service="signal",
            identifier="+15551235555",
        )
        session = ChatSession.objects.create(
            user=self.user, identifier=person_identifier
        )
        anchor = Message.objects.create(
            user=self.user,
            session=session,
            sender_uuid="contact@example.test",
            text="xmpp anchor",
            ts=1710000000100,
            custom_author="CONTACT",
            source_service="xmpp",
            source_message_id="xmpp-anchor-001",
            source_chat_id="contact@example.test/mobile",
        )
        mocked_get_runtime_client.return_value = None
        mocked_enqueue_runtime_command.return_value = "queued-1"

        response = self.client.post(
            reverse("compose_send"),
            {
                "service": "signal",
                "identifier": "+15551235555",
                "person": str(person.id),
                "text": "queued reply",
                "reply_to_message_id": str(anchor.id),
                "failsafe_arm": "1",
                "failsafe_confirm": "1",
            },
        )

        self.assertEqual(200, response.status_code)
        created = Message.objects.filter(session=session, text="queued reply").latest(
            "ts"
        )
        self.assertEqual(anchor.id, created.reply_to_id)
        self.assertEqual("xmpp", created.reply_source_service)
        self.assertEqual("xmpp-anchor-001", created.reply_source_message_id)
        mocked_send_message_raw.assert_not_awaited()
        self.assertGreaterEqual(mocked_enqueue_runtime_command.call_count, 1)
        self.assertEqual(
            "send_message_raw",
            mocked_enqueue_runtime_command.call_args_list[0].args[1],
        )

    @patch("core.views.compose.process_inbound_translation", new_callable=AsyncMock)
    @patch("core.views.compose.process_inbound_assist", new_callable=AsyncMock)
    @patch("core.views.compose._transport_enabled_for_user", return_value=True)
    @patch("core.views.compose.transport.enqueue_runtime_command")
    @patch("core.views.compose.transport.get_runtime_client")
    @patch("core.views.compose.transport.send_message_raw", new_callable=AsyncMock)
    def test_compose_send_preserves_external_reply_source_for_inprocess_signal_send(
        self,
        mocked_send_message_raw,
        mocked_get_runtime_client,
        mocked_enqueue_runtime_command,
        _mocked_transport_enabled,
        mocked_process_inbound_assist,
        mocked_process_inbound_translation,
    ):
        person = Person.objects.create(user=self.user, name="Reply Person")
        person_identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=person,
            service="signal",
            identifier="+15551236666",
        )
        session = ChatSession.objects.create(
            user=self.user, identifier=person_identifier
        )
        anchor = Message.objects.create(
            user=self.user,
            session=session,
            sender_uuid="+15551236666",
            text="signal anchor",
            ts=1710000000200,
            custom_author="CONTACT",
            source_service="signal",
            source_message_id="1771234567000",
            source_chat_id="+15551236666",
        )
        mocked_get_runtime_client.return_value = object()
        mocked_send_message_raw.return_value = 1771234567999

        response = self.client.post(
            reverse("compose_send"),
            {
                "service": "signal",
                "identifier": "+15551236666",
                "person": str(person.id),
                "text": "inprocess reply",
                "reply_to_message_id": str(anchor.id),
                "failsafe_arm": "1",
                "failsafe_confirm": "1",
            },
        )

        self.assertEqual(200, response.status_code)
        created = Message.objects.filter(
            session=session, text="inprocess reply"
        ).latest("ts")
        self.assertEqual(anchor.id, created.reply_to_id)
        self.assertEqual("signal", created.reply_source_service)
        self.assertEqual("1771234567000", created.reply_source_message_id)
        mocked_send_message_raw.assert_awaited_once()
        self.assertEqual(
            ["notify_xmpp_sent"],
            [call.args[1] for call in mocked_enqueue_runtime_command.call_args_list],
        )

    @patch("core.views.compose.process_inbound_translation", new_callable=AsyncMock)
    @patch("core.views.compose.process_inbound_assist", new_callable=AsyncMock)
    @patch("core.views.compose._transport_enabled_for_user", return_value=True)
    @patch("core.views.compose.hub_billing.record_usage_for_user")
    @patch("core.views.compose.transport.enqueue_runtime_command")
    @patch("core.views.compose.transport.get_runtime_client")
    @patch("core.views.compose.transport.send_message_raw", new_callable=AsyncMock)
    def test_compose_send_records_chat_usage_metrics(
        self,
        mocked_send_message_raw,
        mocked_get_runtime_client,
        mocked_enqueue_runtime_command,
        mocked_record_usage,
        _mocked_transport_enabled,
        mocked_process_inbound_assist,
        mocked_process_inbound_translation,
    ):
        person = Person.objects.create(user=self.user, name="Usage Person")
        PersonIdentifier.objects.create(
            user=self.user,
            person=person,
            service="signal",
            identifier="+15551237777",
        )
        mocked_get_runtime_client.return_value = object()
        mocked_send_message_raw.return_value = 1771234567999

        response = self.client.post(
            reverse("compose_send"),
            {
                "service": "signal",
                "identifier": "+15551237777",
                "person": str(person.id),
                "text": "usage tracked",
                "failsafe_arm": "1",
                "failsafe_confirm": "1",
            },
        )

        self.assertEqual(200, response.status_code)
        created = Message.objects.get(text="usage tracked")
        self.assertEqual("USER", created.custom_author)
        self.assertEqual(
            ["chat_messages", "chat_threads"],
            [call.kwargs["meter_code"] for call in mocked_record_usage.call_args_list],
        )

    @patch("core.views.compose.process_inbound_translation", new_callable=AsyncMock)
    @patch("core.views.compose.process_inbound_assist", new_callable=AsyncMock)
    @patch("core.views.compose.transport.enqueue_runtime_command")
    @patch("core.views.compose.transport.get_runtime_client")
    @patch("core.views.compose.transport.send_message_raw", new_callable=AsyncMock)
    def test_compose_send_surfaces_bp_reply_requirement(
        self,
        mocked_send_message_raw,
        mocked_get_runtime_client,
        mocked_enqueue_runtime_command,
        mocked_process_inbound_assist,
        mocked_process_inbound_translation,
    ):
        person, _person_identifier = self._enable_bp_for_signal_chat()
        mocked_get_runtime_client.return_value = object()
        mocked_send_message_raw.return_value = 1234567890
        mocked_enqueue_runtime_command.return_value = "notify-1"

        response = self.client.post(
            reverse("compose_send"),
            {
                "service": "signal",
                "identifier": "+15551230000",
                "person": str(person.id),
                "text": ".bp",
                "failsafe_arm": "1",
                "failsafe_confirm": "1",
            },
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(
            response,
            "Business Plans needs a reply target here.",
        )
        payload = json.loads(response.headers["HX-Trigger"])["composeSendResult"]
        self.assertTrue(payload["ok"])
        self.assertEqual("warning", payload["level"])
        self.assertFalse(BusinessPlanDocument.objects.exists())
        mocked_process_inbound_assist.assert_awaited()
        mocked_process_inbound_translation.assert_awaited()

    @patch("core.views.compose.process_inbound_translation", new_callable=AsyncMock)
    @patch("core.views.compose.process_inbound_assist", new_callable=AsyncMock)
    @patch("core.views.compose.transport.enqueue_runtime_command")
    @patch("core.views.compose.transport.get_runtime_client")
    @patch("core.views.compose.transport.send_message_raw", new_callable=AsyncMock)
    def test_compose_send_confirms_bp_document_saved(
        self,
        mocked_send_message_raw,
        mocked_get_runtime_client,
        mocked_enqueue_runtime_command,
        mocked_process_inbound_assist,
        mocked_process_inbound_translation,
    ):
        person, _person_identifier = self._enable_bp_for_signal_chat()
        mocked_get_runtime_client.return_value = object()
        mocked_send_message_raw.return_value = 1234567890
        mocked_enqueue_runtime_command.return_value = "notify-2"

        response = self.client.post(
            reverse("compose_send"),
            {
                "service": "signal",
                "identifier": "+15551230000",
                "person": str(person.id),
                "text": ".bp set direct plan body",
                "failsafe_arm": "1",
                "failsafe_confirm": "1",
            },
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Business plan saved to Business Plans.")
        payload = json.loads(response.headers["HX-Trigger"])["composeSendResult"]
        self.assertTrue(payload["ok"])
        self.assertEqual("success", payload["level"])
        doc = BusinessPlanDocument.objects.get()
        self.assertEqual("direct plan body", doc.content_markdown)
        self.assertEqual("web", doc.source_service)
        mocked_process_inbound_assist.assert_awaited()
        mocked_process_inbound_translation.assert_awaited()

    def test_compose_widget_declares_compose_assets_on_widget_shell(self):
        response = self.client.get(
            reverse("compose_widget"),
            {
                "service": "signal",
                "identifier": "+15551230000",
            },
        )

        self.assertEqual(200, response.status_code)
        content = response.content.decode("utf-8")
        self.assertIn("data-gia-style-hrefs=", content)
        self.assertIn(
            f"/static/css/compose-panel.css?v={COMPOSE_ASSET_VERSION}",
            content,
        )
        self.assertIn("data-gia-script-srcs=", content)
        self.assertIn(
            f"/static/js/compose-panel-core.js?v={COMPOSE_ASSET_VERSION}",
            content,
        )
        self.assertIn(
            f"/static/js/compose-panel-thread.js?v={COMPOSE_ASSET_VERSION}",
            content,
        )
        self.assertIn(
            f"/static/js/compose-panel-send.js?v={COMPOSE_ASSET_VERSION}",
            content,
        )
        self.assertIn(
            f"/static/js/compose-panel.js?v={COMPOSE_ASSET_VERSION}",
            content,
        )
        self.assertIn('gs-id="widget-compose-widget-', content)
        self.assertNotIn('<script defer src="/static/js/compose-panel.js">', content)
        self.assertNotIn(
            '<link rel="stylesheet" href="/static/css/compose-panel.css">', content
        )
        self.assertNotIn('data-gia-action="lock"', content)
        self.assertIn('data-gia-action="snap-top"', content)
        self.assertIn('data-gia-action="snap-bottom"', content)

    def test_compose_workspace_history_widget_uses_shared_shell(self):
        response = self.client.get(reverse("compose_workspace_history_widget"))

        self.assertEqual(200, response.status_code)
        content = response.content.decode("utf-8")
        self.assertIn('gs-id="widget-compose-workspace-history"', content)
        self.assertNotIn('data-gia-action="lock"', content)
        self.assertIn('data-gia-action="snap-top"', content)
        self.assertIn('data-gia-action="snap-bottom"', content)

    def test_compose_contacts_dropdown_includes_workspace_link(self):
        response = self.client.get(reverse("compose_contacts_dropdown"))

        self.assertEqual(200, response.status_code)
        self.assertContains(response, reverse("compose_workspace"))
        self.assertContains(
            response,
            f'hx-get="{reverse("compose_contacts_dropdown")}?all=1"',
            html=False,
        )

    def test_compose_contacts_dropdown_hides_fetch_button_once_full_list_is_requested(
        self,
    ):
        response = self.client.get(
            reverse("compose_contacts_dropdown"),
            {"all": "1"},
        )

        self.assertEqual(200, response.status_code)
        self.assertNotContains(
            response,
            f'hx-get="{reverse("compose_contacts_dropdown")}?all=1"',
            html=False,
        )

    def test_home_compose_link_uses_preview_only_until_fetch_contacts(self):
        response = self.client.get(reverse("home"))

        self.assertEqual(200, response.status_code)
        content = response.content.decode("utf-8")
        self.assertEqual(
            2,
            content.count(f'href="{reverse("compose_workspace")}">Open Compose</a>'),
        )
        self.assertNotIn(f'href="{reverse("compose_page")}"', content)
        self.assertIn(
            f'data-preview-url="{reverse("compose_contacts_dropdown")}"',
            content,
        )
        compose_link_start = content.index('id="nav-compose-link"')
        compose_dropdown_start = content.index('id="nav-compose-contacts"')
        compose_link_markup = content[compose_link_start:compose_dropdown_start]
        self.assertNotIn('hx-get="', compose_link_markup)
        self.assertNotIn("?all=1", compose_link_markup)

    def test_compose_page_without_scope_redirects_to_workspace(self):
        response = self.client.get(reverse("compose_page"))

        self.assertEqual(302, response.status_code)
        self.assertEqual(reverse("compose_workspace"), response["Location"])

    def test_removed_compose_quick_insights_endpoint_returns_404(self):
        response = self.client.get("/compose/quick-insights/")

        self.assertEqual(404, response.status_code)

    @patch("core.views.compose._recent_manual_contacts")
    def test_compose_contact_options_use_compact_service_map(
        self, mocked_recent_contacts
    ):
        mocked_recent_contacts.return_value = [
            {
                "person_name": "Compact Contact",
                "service": "whatsapp",
                "identifier": "447777695114",
                "person_id": "53707cb8-5680-450f-94e2-a515f455c01e",
                "service_identifiers_json": '{"whatsapp":"447777695114"}',
                "is_active": True,
            }
        ]

        response = self.client.get(
            reverse("compose_page"),
            {
                "service": "whatsapp",
                "identifier": "447777695114",
            },
        )

        self.assertEqual(200, response.status_code)
        content = response.content.decode("utf-8")
        self.assertIn("data-service-map=", content)
        self.assertNotIn("data-signal-identifier=", content)
        self.assertNotIn("data-whatsapp-page-url=", content)
        self.assertNotIn("data-signal-widget-url=", content)

    def test_compose_thread_payload_omits_removed_availability_payload(self):
        response = self.client.get(
            reverse("compose_thread"),
            {
                "service": "signal",
                "identifier": "+15551230000",
            },
        )

        self.assertEqual(200, response.status_code)
        payload = response.json()
        self.assertIn("messages", payload)
        self.assertIn("messages_html", payload)
        self.assertIn("typing", payload)
        self.assertNotIn("availability_slices", payload)
        self.assertNotIn("availability_summary", payload)

    def test_compose_thread_payload_includes_rendered_message_rows(self):
        person = Person.objects.create(user=self.user, name="Rendered Contact")
        identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=person,
            service="signal",
            identifier="+15551230000",
        )
        session = ChatSession.objects.create(user=self.user, identifier=identifier)
        Message.objects.create(
            user=self.user,
            session=session,
            sender_uuid="contact",
            text="Rendered thread row",
            ts=1710000000000,
            custom_author="CONTACT",
        )

        response = self.client.get(
            reverse("compose_thread"),
            {
                "service": "signal",
                "identifier": "+15551230000",
            },
        )

        self.assertEqual(200, response.status_code)
        payload = response.json()
        self.assertIsInstance(payload.get("messages_html"), str)
        self.assertIn("compose-row", str(payload.get("messages_html") or ""))
        self.assertIn("Rendered thread row", str(payload.get("messages_html") or ""))

    def test_compose_thread_before_ts_returns_older_window(self):
        person = Person.objects.create(user=self.user, name="Older Contact")
        identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=person,
            service="signal",
            identifier="+15550001111",
        )
        session = ChatSession.objects.create(user=self.user, identifier=identifier)
        oldest = Message.objects.create(
            user=self.user,
            session=session,
            sender_uuid="contact",
            text="Oldest message",
            ts=1710000000000,
            custom_author="CONTACT",
        )
        middle = Message.objects.create(
            user=self.user,
            session=session,
            sender_uuid="contact",
            text="Middle message",
            ts=1710000001000,
            custom_author="CONTACT",
        )
        Message.objects.create(
            user=self.user,
            session=session,
            sender_uuid="contact",
            text="Newest message",
            ts=1710000002000,
            custom_author="CONTACT",
        )

        response = self.client.get(
            reverse("compose_thread"),
            {
                "service": "signal",
                "identifier": "+15550001111",
                "before_ts": middle.ts,
            },
        )

        self.assertEqual(200, response.status_code)
        payload = response.json()
        html = str(payload.get("messages_html") or "")
        self.assertIn("Oldest message", html)
        self.assertNotIn("Middle message", html)
        self.assertFalse(payload.get("has_older"))
        self.assertEqual(str(oldest.ts), str(payload["messages"][0]["ts"]))

    def test_compose_thread_payload_renders_reply_link_text_server_side(self):
        person = Person.objects.create(user=self.user, name="Reply Contact")
        identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=person,
            service="signal",
            identifier="+15551239999",
        )
        session = ChatSession.objects.create(user=self.user, identifier=identifier)
        anchor = Message.objects.create(
            user=self.user,
            session=session,
            sender_uuid="contact",
            text="Anchor message for reply preview",
            ts=1710000000000,
            custom_author="CONTACT",
        )
        Message.objects.create(
            user=self.user,
            session=session,
            sender_uuid="self",
            text="Reply message",
            ts=1710000001000,
            custom_author="USER",
            reply_to=anchor,
        )

        response = self.client.get(
            reverse("compose_thread"),
            {
                "service": "signal",
                "identifier": "+15551239999",
            },
        )

        self.assertEqual(200, response.status_code)
        payload = response.json()
        html = str(payload.get("messages_html") or "")
        self.assertIn("Reply to: Anchor message for reply preview", html)
        self.assertNotIn("data-reply-preview=", html)

    def test_compose_thread_does_not_render_non_image_url_only_text_as_image(self):
        person = Person.objects.create(user=self.user, name="URL Contact")
        identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=person,
            service="whatsapp",
            identifier="447490296227",
        )
        session = ChatSession.objects.create(user=self.user, identifier=identifier)
        url = (
            "https://e.customeriomail.com/e/c/"
            "eyJlbWFpbF9pZCI6ImRnU3ByUWtBQUktQ0VvNkNFZ0djMGdwRGhOQlFxRENuUVVZekFrZz0i/"
            "55116ac87e9ba5f4a641e314540c5c064a7c2dc8c2f997459fdf69b4a1fea7b4"
        )
        Message.objects.create(
            user=self.user,
            session=session,
            sender_uuid="447490296227@s.whatsapp.net",
            text=url,
            ts=1710000003000,
            custom_author="CONTACT",
            source_service="whatsapp",
            source_chat_id="447490296227@s.whatsapp.net",
        )

        response = self.client.get(
            reverse("compose_thread"),
            {
                "service": "whatsapp",
                "identifier": "447490296227",
            },
        )

        self.assertEqual(200, response.status_code)
        html = str(response.json().get("messages_html") or "")
        self.assertIn(url, html)
        self.assertNotIn('class="compose-image"', html)

    def test_compose_thread_recovers_image_from_platform_event_metadata_for_url_only_text(
        self,
    ):
        person = Person.objects.create(user=self.user, name="Recovered Image Contact")
        identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=person,
            service="whatsapp",
            identifier="447490296227",
        )
        session = ChatSession.objects.create(user=self.user, identifier=identifier)
        message = Message.objects.create(
            user=self.user,
            session=session,
            sender_uuid="contact",
            text="https://share.zm.is/file_share/opaque-image-token",
            ts=1710000004000,
            custom_author="CONTACT",
            source_service="whatsapp",
            source_chat_id="447490296227@s.whatsapp.net",
        )
        conversation = WorkspaceConversation.objects.create(
            user=self.user,
            platform_type="whatsapp",
            title="Recovered Image Thread",
            platform_thread_id="recovered-image-thread",
        )
        MessageEvent.objects.create(
            user=self.user,
            conversation=conversation,
            ts=1710000004000,
            direction="in",
            text="",
            source_system="whatsapp",
            attachments=[
                {
                    "url": "https://share.zm.is/file_share/opaque-image-token",
                    "content_type": "image/png",
                    "filename": "screenshot.png",
                }
            ],
            raw_payload_ref={},
        )

        response = self.client.get(
            reverse("compose_thread"),
            {
                "service": "whatsapp",
                "identifier": "447490296227",
            },
        )

        self.assertEqual(200, response.status_code)
        html = str(response.json().get("messages_html") or "")
        self.assertIn('class="compose-image"', html)
        self.assertIn("compose-image-fallback is-hidden", html)
        self.assertNotIn(
            '<p class="compose-body is-size-7">https://share.zm.is/file_share/opaque-image-token</p>',
            html,
        )

    def test_compose_thread_recovers_signal_image_from_message_meta_attachments(self):
        person = Person.objects.create(user=self.user, name="Signal Image Contact")
        identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=person,
            service="signal",
            identifier="147e75bd-91b7-4014-b9e5-12a44b978f7b",
        )
        session = ChatSession.objects.create(user=self.user, identifier=identifier)
        blob_key = media_bridge.put_blob(
            service="signal",
            content=b"fake-image",
            filename="signal-photo.jpg",
            content_type="image/jpeg",
        )
        Message.objects.create(
            user=self.user,
            session=session,
            sender_uuid="147e75bd-91b7-4014-b9e5-12a44b978f7b",
            text="caption",
            ts=1710000005000,
            custom_author="CONTACT",
            source_service="signal",
            source_chat_id="147e75bd-91b7-4014-b9e5-12a44b978f7b",
            message_meta={
                "attachments": [
                    {
                        "blob_key": str(blob_key),
                        "filename": "signal-photo.jpg",
                        "content_type": "image/jpeg",
                    }
                ]
            },
        )

        response = self.client.get(
            reverse("compose_thread"),
            {
                "service": "signal",
                "identifier": "147e75bd-91b7-4014-b9e5-12a44b978f7b",
            },
        )

        self.assertEqual(200, response.status_code)
        html = str(response.json().get("messages_html") or "")
        self.assertIn('class="compose-image"', html)
        self.assertIn("caption", html)
        self.assertIn("/compose/media/blob/?key=", html)
