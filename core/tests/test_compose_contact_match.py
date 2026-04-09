from django.test import TestCase
from django.urls import reverse

from core.models import Person, PersonIdentifier, User


class ComposeContactMatchWidgetTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "compose-match-user",
            "compose-match@example.com",
            "x",
        )
        self.client.force_login(self.user)

    def test_widget_get_redirects_to_page_for_direct_navigation(self):
        response = self.client.get(
            reverse("compose_contact_match_widget"),
            {"service": "whatsapp", "identifier": "447700900001@s.whatsapp.net"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            f"{reverse('compose_contact_match')}?service=whatsapp&identifier=447700900001%40s.whatsapp.net",
        )

    def test_widget_get_renders_widget_for_htmx_request(self):
        response = self.client.get(
            reverse("compose_contact_match_widget"),
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="widget-compose-contact-match"')
        self.assertContains(response, "overflow-x: auto;")
        self.assertContains(response, "min-width: 52rem;")

    def test_widget_post_redirects_cleanly_for_non_htmx_submit(self):
        person = Person.objects.create(user=self.user, name="Mark")

        response = self.client.post(
            reverse("compose_contact_match_widget"),
            {
                "service": "xmpp",
                "identifier": "mark@example.test",
                "person_id": str(person.id),
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            f"{reverse('compose_contact_match')}?service=xmpp&identifier=mark%40example.test",
        )
        self.assertTrue(
            PersonIdentifier.objects.filter(
                user=self.user,
                person=person,
                service="xmpp",
                identifier="mark@example.test",
            ).exists()
        )
