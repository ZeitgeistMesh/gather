from __future__ import annotations

from django.test import RequestFactory, TestCase
from django.urls import resolve, reverse

from core.context_processors import settings_hierarchy_nav
from core.security.capabilities import all_scope_keys
from core.settings_navigation import build_settings_menu, visible_settings_tree
from core.models import CommandProfile, TaskProject, User


class SettingsIntegrityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="settings-user",
            email="settings@example.com",
            password="x",
        )
        self.client.force_login(self.user)
        self.factory = RequestFactory()

    def test_permissions_page_shows_gateway_capabilities(self):
        response = self.client.get(reverse("permission_settings"))
        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Gateway contacts command")
        self.assertContains(response, "Gateway help command")
        self.assertContains(response, "Gateway whoami command")
        for scope_key in all_scope_keys(configurable_only=True):
            self.assertContains(response, scope_key)

    def test_profile_settings_receives_profile_nav_first(self):
        response = self.client.get(reverse("profile_settings"))

        self.assertEqual(200, response.status_code)
        settings_nav = response.context.get("settings_nav")
        self.assertIsNotNone(settings_nav)
        self.assertEqual("Profile", settings_nav["title"])
        active_tabs = [
            str(item["label"]) for item in settings_nav["tabs"] if item["active"]
        ]
        self.assertEqual(["Profile"], active_tabs)
        settings_menu = response.context.get("settings_menu")
        self.assertIsNotNone(settings_menu)
        self.assertEqual("Profile", str(settings_menu[0]["group"]["label"]))

    def test_capability_registry_excludes_removed_totp_scope(self):
        self.assertNotIn("gateway.totp", all_scope_keys())

    def test_business_plan_inbox_receives_modules_settings_nav(self):
        response = self.client.get(reverse("business_plan_inbox"))
        self.assertEqual(200, response.status_code)
        settings_nav = response.context.get("settings_nav")
        self.assertIsNotNone(settings_nav)
        self.assertEqual("Modules", settings_nav["title"])
        active_tabs = [
            str(item["label"]) for item in settings_nav["tabs"] if item["active"]
        ]
        self.assertEqual(["Business Plans"], active_tabs)

    def test_behavioral_settings_receives_modules_settings_nav(self):
        response = self.client.get(reverse("behavioral_signals_settings"))
        self.assertEqual(200, response.status_code)
        settings_nav = response.context.get("settings_nav")
        self.assertIsNotNone(settings_nav)
        self.assertEqual("Modules", settings_nav["title"])
        labels = [str(item["label"]) for item in settings_nav["tabs"]]
        self.assertIn("Behavioral Signals", labels)
        self.assertNotIn("Task Automation", labels)
        self.assertNotIn("Data Entry", labels)

    def test_data_entry_settings_receives_data_settings_nav(self):
        response = self.client.get(reverse("data_entry_settings"), follow=True)
        self.assertEqual(200, response.status_code)
        settings_nav = response.context.get("settings_nav")
        self.assertIsNotNone(settings_nav)
        self.assertEqual("Gather", settings_nav["title"])
        labels = [str(item["label"]) for item in settings_nav["tabs"]]
        self.assertIn("Gatherers", labels)
        self.assertIn("Graphs", labels)
        self.assertNotIn("OpenCode", labels)

    def test_help_settings_receives_help_nav_with_icon(self):
        response = self.client.get(reverse("help_settings"))
        self.assertEqual(200, response.status_code)
        settings_nav = response.context.get("settings_nav")
        self.assertIsNotNone(settings_nav)
        self.assertEqual("Help", settings_nav["title"])
        active_groups = [item for item in settings_nav["groups"] if item["active"]]
        self.assertEqual("Help", active_groups[0]["label"])
        self.assertIn("circle-question", active_groups[0]["icon"])

    def test_modules_agents_settings_receives_modules_nav(self):
        response = self.client.get(reverse("modules_agents_settings"))
        self.assertEqual(200, response.status_code)
        settings_nav = response.context.get("settings_nav")
        self.assertIsNotNone(settings_nav)
        self.assertEqual("Modules", settings_nav["title"])
        active_tabs = [
            str(item["label"]) for item in settings_nav["tabs"] if item["active"]
        ]
        self.assertEqual(["Agents"], active_tabs)

    def test_non_superuser_does_not_see_admin_settings_group(self):
        response = self.client.get(reverse("help_settings"))
        self.assertEqual(200, response.status_code)
        settings_nav = response.context.get("settings_nav")
        labels = [str(item["label"]) for item in settings_nav["groups"]]
        self.assertNotIn("Admin", labels)
        self.assertNotIn("Services", labels)

    def test_superuser_sees_services_settings_group(self):
        admin = User.objects.create_superuser(
            username="admin-settings",
            email="admin-settings@example.com",
            password="x",
        )
        self.client.force_login(admin)

        response = self.client.get(reverse("admin_services_signal"))

        self.assertEqual(200, response.status_code)
        settings_nav = response.context.get("settings_nav")
        self.assertIsNotNone(settings_nav)
        self.assertEqual("Services", settings_nav["title"])
        labels = [str(item["label"]) for item in settings_nav["groups"]]
        self.assertIn("Services", labels)
        self.assertNotIn("Admin", labels)
        tab_labels = [str(item["label"]) for item in settings_nav["tabs"]]
        self.assertIn("Signal", tab_labels)
        self.assertIn("WhatsApp", tab_labels)
        self.assertIn("Garmin", tab_labels)

    def test_settings_menu_order_matches_canonical_tree_for_normal_user(self):
        response = self.client.get(reverse("help_settings"))

        self.assertEqual(200, response.status_code)
        settings_menu = response.context.get("settings_menu")
        self.assertIsNotNone(settings_menu)
        expected_tree = visible_settings_tree(self.user)
        self.assertEqual(
            [str(node["label"]) for node in expected_tree],
            [str(section["group"]["label"]) for section in settings_menu],
        )
        self.assertEqual(
            [
                [str(child["label"]) for child in tuple(node.get("children") or ())]
                for node in expected_tree
            ],
            [
                [str(item["label"]) for item in section["items"]]
                for section in settings_menu
            ],
        )

    def test_settings_menu_order_matches_canonical_tree_for_superuser(self):
        admin = User.objects.create_superuser(
            username="menu-admin",
            email="menu-admin@example.com",
            password="x",
        )
        self.client.force_login(admin)

        response = self.client.get(reverse("admin_services_signal"))

        self.assertEqual(200, response.status_code)
        settings_menu = response.context.get("settings_menu")
        self.assertIsNotNone(settings_menu)
        expected_tree = visible_settings_tree(admin)
        self.assertEqual(
            [str(node["label"]) for node in expected_tree],
            [str(section["group"]["label"]) for section in settings_menu],
        )
        self.assertEqual(
            [
                [str(child["label"]) for child in tuple(node.get("children") or ())]
                for node in expected_tree
            ],
            [
                [str(item["label"]) for item in section["items"]]
                for section in settings_menu
            ],
        )

    def test_settings_tabs_follow_same_order_as_generated_menu_for_active_section(self):
        route_names = (
            "help_settings",
            "encryption_settings",
            "modules_agents_settings",
            "data_entry_settings",
        )
        for route_name in route_names:
            with self.subTest(route_name=route_name):
                response = self.client.get(reverse(route_name), follow=True)
                self.assertEqual(200, response.status_code)
                settings_nav = response.context.get("settings_nav")
                settings_menu = response.context.get("settings_menu")
                self.assertIsNotNone(settings_nav)
                self.assertIsNotNone(settings_menu)
                active_group = next(
                    section
                    for section in settings_menu
                    if bool(section["group"]["active"])
                )
                self.assertEqual(
                    [str(item["label"]) for item in active_group["items"]],
                    [str(item["label"]) for item in settings_nav["tabs"]],
                )

    def test_superuser_services_tabs_follow_same_order_as_generated_menu(self):
        admin = User.objects.create_superuser(
            username="tabs-admin",
            email="tabs-admin@example.com",
            password="x",
        )
        self.client.force_login(admin)

        response = self.client.get(reverse("admin_services_signal"))

        self.assertEqual(200, response.status_code)
        settings_nav = response.context.get("settings_nav")
        settings_menu = response.context.get("settings_menu")
        self.assertIsNotNone(settings_nav)
        self.assertIsNotNone(settings_menu)
        active_group = next(
            section for section in settings_menu if bool(section["group"]["active"])
        )
        self.assertEqual(
            [str(item["label"]) for item in active_group["items"]],
            [str(item["label"]) for item in settings_nav["tabs"]],
        )

    def test_security_settings_receives_group_and_child_tabs(self):
        response = self.client.get(reverse("encryption_settings"))
        self.assertEqual(200, response.status_code)
        settings_nav = response.context.get("settings_nav")
        self.assertIsNotNone(settings_nav)
        self.assertEqual("Security", settings_nav["title"])
        active_groups = [
            str(item["label"]) for item in settings_nav["groups"] if item["active"]
        ]
        self.assertEqual(["Security"], active_groups)
        active_tabs = [
            str(item["label"]) for item in settings_nav["tabs"] if item["active"]
        ]
        self.assertEqual(["Encryption"], active_tabs)

    def test_legacy_tasks_settings_route_redirects_to_tasks_hub(self):
        response = self.client.get(reverse("tasks_settings"))
        self.assertEqual(302, response.status_code)
        self.assertEqual(reverse("tasks_hub"), response["Location"])

    def test_command_routing_redirects_to_compose_workspace(self):
        CommandProfile.objects.create(
            user=self.user,
            slug="bp",
            name="Business Plan",
            enabled=True,
            trigger_token=".bp",
            reply_required=False,
            exact_match_only=False,
        )
        response = self.client.get(reverse("command_routing"))
        self.assertEqual(302, response.status_code)
        self.assertEqual(reverse("compose_workspace"), response["Location"])

    def test_settings_nav_includes_translation_preview_route(self):
        request = self.factory.post(reverse("translation_preview"))
        request.user = self.user
        request.resolver_match = resolve(reverse("translation_preview"))
        settings_nav = settings_hierarchy_nav(request)["settings_nav"]
        self.assertEqual("Modules", settings_nav["title"])
        active_tabs = [
            str(item["label"]) for item in settings_nav["tabs"] if item["active"]
        ]
        self.assertEqual(["Translation"], active_tabs)

    def test_settings_pages_with_shared_shell_render_section_container(self):
        for route_name in (
            "notifications_settings",
            "ai_models",
            "ai_execution_log",
            "help_settings",
        ):
            with self.subTest(route_name=route_name):
                response = self.client.get(reverse(route_name))
                self.assertEqual(200, response.status_code)
                self.assertContains(response, '<section class="section">', html=False)
                self.assertContains(response, '<div class="container">', html=False)

    def test_home_nav_no_longer_shows_search_page_link(self):
        response = self.client.get(reverse("home"))
        self.assertEqual(200, response.status_code)
        self.assertNotContains(response, 'href="/search/page/"', html=False)

    def test_removed_search_page_returns_404(self):
        response = self.client.get("/search/page/")
        self.assertEqual(404, response.status_code)

    def test_auth_login_redirects_to_authelia_portal(self):
        response = self.client.get(reverse("auth_login"), {"next": reverse("home")})
        self.assertEqual(302, response.status_code)
        self.assertIn("https://auth.zm.is/", response["Location"])
        self.assertIn("rd=", response["Location"])
