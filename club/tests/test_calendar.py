"""« Ajouter à mon agenda » : fichier .ics d'un événement (accès, langues, format RFC 5545)."""

import re
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest import mock
from zoneinfo import ZoneInfo

from django.conf import settings
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone, translation

from club.models import Event
from club.services.calendar import escape_text, event_ics, fold
from club.services.substitutions import approve_substitute, request_substitute
from club.tests.helpers import assert_csp_clean, make_member, make_staff
from club.tests.test_substitutions import substitute_data


def unfold(ics):
    """The content lines of an .ics file once the folded lines are joined back (RFC 5545 section 3.1)."""
    return ics.replace("\r\n ", "").split("\r\n")


class CalendarFileTests(TestCase):
    def setUp(self):
        self.addCleanup(translation.activate, settings.LANGUAGE_CODE)
        self.member = make_member("alice@example.com")
        self.event = Event.objects.create(
            is_published=True, title="Dîner d'automne", title_de="Herbstessen", kind="dinner", location="Salle des Bisses, Martigny",
            description="Apéritif debout, puis trois services.", starts_at=datetime(2030, 10, 15, 19, 0, tzinfo=ZoneInfo("Europe/Zurich")),
        )
        self.client.force_login(self.member.user)

    def url(self, name="event_calendar", event=None):
        return reverse(f"club:{name}", args=[(event or self.event).pk])

    def properties(self):
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 200)
        return dict(line.split(":", 1) for line in unfold(response.content.decode()) if ":" in line)

    def test_download_headers_and_line_format(self):
        response = self.client.get(self.url())
        self.assertEqual(response["Content-Type"], "text/calendar; charset=utf-8")
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="diner-dautomne.ics"')
        content = response.content.decode()
        self.assertTrue(content.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertTrue(content.endswith("END:VEVENT\r\nEND:VCALENDAR\r\n"))
        self.assertNotIn("\n", content.replace("\r\n", ""))
        for line in content.split("\r\n"):
            self.assertLessEqual(len(line.encode("utf-8")), 75, line)

    def test_event_data_in_utc_with_a_stable_uid(self):
        properties = self.properties()
        self.assertEqual(properties["UID"], f"event-{self.event.pk}@club-des-affaires")
        self.assertEqual(properties["DTSTART"], "20301015T170000Z")  # 19:00 in Switzerland
        self.assertEqual(properties["DTEND"], "20301015T200000Z")
        self.assertEqual(properties["SUMMARY"], "Dîner d'automne")
        self.assertEqual(properties["LOCATION"], "Salle des Bisses\\, Martigny")
        self.assertIn("Apéritif debout\\, puis trois services.", properties["DESCRIPTION"])
        self.assertIn(f"http://testserver{self.url('event_detail')}", properties["DESCRIPTION"])
        self.assertIn(f"Fais-toi remplacer : http://testserver{self.url('member_substitute')}", properties["DESCRIPTION"])

    def test_file_follows_the_language_of_the_member(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "de"
        properties = self.properties()
        self.assertEqual(properties["SUMMARY"], "Herbstessen")
        self.assertIn("Verhindert? Lass dich vertreten", properties["DESCRIPTION"])
        self.assertContains(self.client.get(self.url("event_detail")), "In meinen Kalender eintragen")

    def test_no_substitute_link_once_the_answers_are_closed(self):
        self.event.rsvp_deadline = timezone.now() - timedelta(hours=1)
        self.event.save()
        self.assertNotIn("remplacer", self.properties()["DESCRIPTION"])
        self.assertContains(self.client.get(self.url("event_detail")), self.url())  # still useful until the event

    def test_link_is_shown_for_upcoming_events_only(self):
        page = self.client.get(self.url("event_detail"))
        self.assertContains(page, f'href="{self.url()}"')
        assert_csp_clean(self, page)
        self.event.starts_at = timezone.now() - timedelta(days=1)
        self.event.save()
        self.assertNotContains(self.client.get(self.url("event_detail")), self.url())

    def test_cancelled_unpublished_and_unknown_events_have_no_file(self):
        self.event.cancelled_at = timezone.now()
        self.event.save()
        self.assertEqual(self.client.get(self.url()).status_code, 404)
        self.assertNotContains(self.client.get(self.url("event_detail")), self.url())
        self.event.cancelled_at, self.event.is_published = None, False
        self.event.save()
        self.assertEqual(self.client.get(self.url()).status_code, 404)
        self.assertEqual(self.client.get(reverse("club:event_calendar", args=[9999])).status_code, 404)

    def test_a_substitute_gets_only_the_file_of_their_event_without_the_substitute_link(self):
        Event.objects.filter(pk=self.event.pk).update(starts_at=timezone.now() + timedelta(days=1))
        other = Event.objects.create(is_published=True, title="Autre", kind="apero", location="Sion", starts_at=timezone.now() + timedelta(days=2))
        guest = approve_substitute(request_substitute(self.event.pk, self.member, substitute_data()).pk, make_staff())
        self.client.force_login(guest.user)
        self.assertNotIn("remplacer", self.properties()["DESCRIPTION"])
        self.assertEqual(self.client.get(self.url(event=other)).status_code, 404)

    def test_login_is_required_and_nothing_can_be_posted(self):
        self.assertEqual(self.client.post(self.url()).status_code, 405)
        self.client.logout()
        self.assertIn(reverse("login"), self.client.get(self.url()).url)

    def test_a_title_without_letters_still_gets_a_file_name(self):
        Event.objects.filter(pk=self.event.pk).update(title="🍷")
        self.assertIn('filename="evenement.ics"', self.client.get(self.url())["Content-Disposition"])


class IcsFormatTests(SimpleTestCase):
    def make_event(self, **extra):
        fields = {"pk": 7, "title": "Soirée", "kind": "dinner", "location": "Martigny", "description": "",
                  "starts_at": datetime(2030, 1, 15, 19, 0, tzinfo=ZoneInfo("Europe/Zurich"))}
        fields.update(extra)
        return Event(**fields)

    def ics(self, **extra):
        with translation.override("fr"):
            return event_ics(self.make_event(**extra), "https://club.example/e/7/", "https://club.example/e/7/remplacant/")

    def test_text_is_escaped(self):
        self.assertEqual(escape_text("a;b,c\\d"), "a\\;b\\,c\\\\d")
        self.assertEqual(escape_text("un\ndeux\r\ntrois\rquatre"), "un\\ndeux\\ntrois\\nquatre")
        self.assertEqual(escape_text("tab\tok\x00\x0bgone"), "tab\tokgone")  # control characters would corrupt the file

    def test_a_dangerous_title_cannot_add_properties(self):
        ics = self.ics(title="Soirée\r\nATTENDEE:mailto:spy@example.com", location="Lieu; avec, des\\ pièges")
        self.assertNotIn("\r\nATTENDEE", ics)
        self.assertIn("SUMMARY:Soirée\\nATTENDEE:mailto:spy@example.com\r\n", ics)
        self.assertIn("LOCATION:Lieu\\; avec\\, des\\\\ pièges\r\n", ics)

    def test_folding_keeps_lines_short_and_never_cuts_a_character(self):
        for text in ("x" * 300, "é" * 200, "🍷" * 80, "ab" + "é" * 100, "a" * 74 + "é" + "b" * 80):
            lines = fold("DESCRIPTION:" + text)
            for line in lines:
                self.assertLessEqual(len(line.encode("utf-8")), 75)
            self.assertTrue(all(line.startswith(" ") for line in lines[1:]))
            self.assertEqual("".join([lines[0]] + [line[1:] for line in lines[1:]]), "DESCRIPTION:" + text)
        self.assertEqual(fold("SHORT:line"), ["SHORT:line"])
        self.assertEqual(len(fold("x" * 75)), 1)  # exactly 75 octets fits
        self.assertEqual(len(fold("x" * 76)), 2)

    def test_a_long_description_survives_folding_and_escaping(self):
        description = ("Apéritif; puis dîner, avec un \\ et 🍷 des retours\nà la ligne. " * 12).strip()
        ics = self.ics(description=description)
        for line in ics.split("\r\n"):
            self.assertLessEqual(len(line.encode("utf-8")), 75)
        value = next(line for line in unfold(ics) if line.startswith("DESCRIPTION:"))[len("DESCRIPTION:"):]
        text = re.sub(r"\\(.)", lambda m: "\n" if m.group(1) == "n" else m.group(1), value)  # what a calendar app reads
        self.assertTrue(text.startswith(description))
        self.assertTrue(text.endswith("Empêché·e ? Fais-toi remplacer : https://club.example/e/7/remplacant/"))

    def test_start_is_converted_to_utc_and_the_stamp_is_now(self):
        now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=dt_timezone.utc)
        with mock.patch("django.utils.timezone.now", return_value=now):
            ics = self.ics()
        self.assertIn("DTSTART:20300115T180000Z\r\n", ics)  # 19:00 CET is 18:00 UTC
        self.assertIn("DTEND:20300115T210000Z\r\n", ics)
        self.assertIn("DTSTAMP:20300102T030405Z\r\n", ics)

    def test_event_without_description_still_has_the_links(self):
        description = next(line for line in unfold(self.ics()) if line.startswith("DESCRIPTION:"))
        self.assertTrue(description.startswith("DESCRIPTION:https://club.example/e/7/\\n\\nEmpêché·e"))
