"""Se faire remplacer pour une soirée : formulaire, e-mails, annulation, isolation entre membres."""

import re
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest import mock
from zoneinfo import ZoneInfo

from django.core import mail
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone, translation

from club.forms import SubstituteForm
from club.models import RSVP, Event, Match, SeatAssignment, Substitute
from club.services.calendar import escape_text, event_ics, fold
from club.services.events import attendees, generate_matches, generate_seating, seated_guests
from club.tests.helpers import assert_csp_clean, make_member, make_staff

DINNER_START = datetime(2030, 10, 15, 17, 0, tzinfo=dt_timezone.utc)  # 19:00 in Switzerland (CEST), a Tuesday


def anna(**extra):
    data = {"action": "save", "first_name": "Anna", "last_name": "Muster", "email": "Anna.Muster@Example.com",
            "company": "Lärchenwerk AG", "job_title": "Assistante de direction"}
    data.update(extra)
    return data


class SubstituteTestCase(TestCase):
    def setUp(self):
        self.lukas = make_member("lukas@example.com", first_name="Lukas", last_name="Imboden", company="Lärchenwerk AG")
        self.alice = make_member("alice@example.com", first_name="Alice", last_name="Aubert", company="Aubert SA")
        self.event = Event.objects.create(
            title="Dîner d'automne", kind="dinner", location="Salle des Bisses, Martigny", has_seating=True,
            description="Apéritif debout, puis trois services à trois tables différentes.", starts_at=DINNER_START,
        )
        self.past = Event.objects.create(title="Apéro passé", kind="apero", location="Sion",
                                         starts_at=timezone.now() - timedelta(days=10))
        self.url = reverse("club:event_substitute", args=[self.event.pk])
        self.detail_url = reverse("club:event_detail", args=[self.event.pk])
        self.client.force_login(self.lukas.user)
        self.addCleanup(translation.activate, "fr")  # a request in another language leaves it active in the thread

    def designate(self, client=None, **extra):
        return (client or self.client).post(self.url, anna(**extra), follow=True)

    def messages_of(self, response):
        return [str(message) for message in response.context["messages"]]


class DesignateTests(SubstituteTestCase):
    def test_designating_creates_the_substitute_and_goes_back_to_the_event(self):
        response = self.designate()
        self.assertRedirects(response, self.detail_url)
        substitute = Substitute.objects.get()
        self.assertEqual((substitute.event, substitute.member), (self.event, self.lukas))
        self.assertEqual((substitute.first_name, substitute.last_name), ("Anna", "Muster"))
        self.assertEqual(substitute.email, "anna.muster@example.com")  # lowercase
        self.assertEqual((substitute.company, substitute.job_title), ("Lärchenwerk AG", "Assistante de direction"))
        self.assertEqual(self.messages_of(response),
                         ["C'est noté : Anna Muster te représentera, et un e-mail avec toutes les infos vient de partir."])

    def test_the_member_is_no_longer_expected_in_person(self):
        RSVP.objects.create(event=self.event, member=self.lukas, status="yes")
        self.designate()
        self.assertEqual(RSVP.objects.get(event=self.event, member=self.lukas).status, "no")
        # ...also when the member had not answered yet, and without touching anybody else's answer
        RSVP.objects.create(event=self.event, member=self.alice, status="yes")
        self.client.force_login(self.alice.user)
        self.designate(first_name="Bernard", email="bernard@example.com")
        self.assertEqual(RSVP.objects.get(event=self.event, member=self.alice).status, "no")
        self.assertEqual(RSVP.objects.get(event=self.event, member=self.lukas).status, "no")
        self.client.force_login(make_member("carla@example.com").user)
        self.designate(first_name="Chloé", email="chloe@example.com")
        self.assertEqual(RSVP.objects.filter(event=self.event, status="no").count(), 3)

    def test_the_substitute_gets_one_email_with_everything_in_it(self):
        self.designate()
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["anna.muster@example.com"])
        self.assertIn("Dîner d'automne", message.subject)
        self.assertIn("Lukas Imboden", message.subject)
        for text in (
            "Bonjour Anna,",
            "Lukas Imboden (Lärchenwerk AG) ne pourra pas venir à « Dîner d'automne » et te propose de venir à sa place.",
            "📅 mardi 15 octobre 2030, 19:00",  # Swiss time, not the 17:00 UTC stored in the database
            "📍 Salle des Bisses, Martigny",
            "Apéritif debout, puis trois services à trois tables différentes.",
            "Ton badge t'attendra à l'accueil : présente-toi de la part de Lukas.",
            "Club des Affaires de la Foire du Valais",
            "Envie d'en savoir plus sur le Club ?",
            f"http://testserver{reverse('club:join')}?ref={self.lukas.referral_code}",
            "L'équipe du Club",
        ):
            self.assertIn(text, message.body)
        self.assertNotIn("CHF", message.body)  # no price in this e-mail

    def test_the_link_in_the_email_is_the_sponsored_invitation_request(self):
        self.designate()
        link = next(line for line in mail.outbox[0].body.splitlines() if "/rejoindre/" in line)
        page = self.client.get(link)
        self.assertContains(page, "Invité·e par Lukas I.")
        self.assertEqual(page.context["referrer"], self.lukas)

    def test_email_is_written_in_the_active_language(self):
        self.client.post(self.url, anna(), headers={"Accept-Language": "de"})
        body = mail.outbox[0].body
        self.assertIn("📅 Dienstag, 15. Oktober 2030, 19:00", body)  # the date follows the language (and stays in Swiss time)
        self.assertNotIn("mardi", body)

    def test_a_line_break_in_a_name_cannot_break_the_subject(self):
        self.lukas.last_name = "Imboden\nBcc: spy@example.com"
        self.lukas.save()
        self.designate()
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn("\n", mail.outbox[0].subject)
        self.assertEqual(mail.outbox[0].bcc, [])

    def test_invalid_data_is_explained_and_stores_and_sends_nothing(self):
        for bad in ({"email": "pas-un-email"}, {"email": ""}, {"first_name": ""}, {"last_name": ""}, {"company": ""}):
            response = self.client.post(self.url, anna(**bad))
            self.assertEqual(response.status_code, 200, bad)
            self.assertContains(response, 'role="alert"')
        self.assertFalse(Substitute.objects.exists())
        self.assertFalse(RSVP.objects.exists())
        self.assertEqual(mail.outbox, [])

    def test_the_job_title_is_optional(self):
        self.designate(job_title="")
        self.assertEqual(Substitute.objects.get().job_title, "")

    def test_a_failing_mail_server_still_saves_the_substitute_and_says_so(self):
        with mock.patch("club.services.substitutes.send_mail", side_effect=OSError("SMTP down")):
            with self.assertLogs("club.services.substitutes", level="ERROR"):
                response = self.designate()
        self.assertEqual(Substitute.objects.count(), 1)
        self.assertEqual(RSVP.objects.get().status, "no")
        self.assertEqual(self.messages_of(response), [
            "C'est noté : Anna Muster te représentera, mais l'e-mail n'a pas pu partir. Préviens cette personne directement."])


class ModifyTests(SubstituteTestCase):
    def test_saving_again_updates_the_same_substitute_and_resends_the_email(self):
        self.designate()
        self.designate(job_title="Directrice adjointe", company="Lärchenwerk Holding AG")
        substitute = Substitute.objects.get()
        self.assertEqual((substitute.job_title, substitute.company), ("Directrice adjointe", "Lärchenwerk Holding AG"))
        self.assertEqual([m.to for m in mail.outbox], [["anna.muster@example.com"]] * 2)  # resend if the first got lost

    def test_a_different_person_replaces_the_first_one_who_is_told(self):
        self.designate()
        mail.outbox.clear()
        self.designate(first_name="Bernard", last_name="Zurbriggen", email="bernard@example.com")
        substitute = Substitute.objects.get()
        self.assertEqual((substitute.first_name, substitute.email), ("Bernard", "bernard@example.com"))
        by_recipient = {m.to[0]: m for m in mail.outbox}
        self.assertEqual(set(by_recipient), {"anna.muster@example.com", "bernard@example.com"})
        self.assertIn("Remplacement annulé", by_recipient["anna.muster@example.com"].subject)
        self.assertIn("Bonjour Bernard,", by_recipient["bernard@example.com"].body)
        self.assertEqual(RSVP.objects.get().status, "no")

    def test_the_edit_page_shows_the_current_substitute_and_a_prefilled_form(self):
        self.designate()
        page = self.client.get(self.url)
        assert_csp_clean(self, page)
        self.assertContains(page, "Ton remplacement")
        self.assertContains(page, "anna.muster@example.com")
        self.assertContains(page, 'value="Anna"')
        self.assertContains(page, 'value="Assistante de direction"')
        self.assertContains(page, 'name="action" value="cancel"')
        self.assertContains(page, "Annuler le remplacement")


class CancelTests(SubstituteTestCase):
    def test_cancelling_removes_the_substitute_and_tells_them(self):
        RSVP.objects.create(event=self.event, member=self.lukas, status="yes")
        self.designate()
        mail.outbox.clear()
        response = self.client.post(self.url, {"action": "cancel"}, follow=True)
        self.assertRedirects(response, self.detail_url)
        self.assertFalse(Substitute.objects.exists())
        self.assertEqual(self.messages_of(response), ["Ton remplacement est annulé : on prévient Anna Muster."])
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["anna.muster@example.com"])
        self.assertIn("Remplacement annulé", message.subject)
        self.assertIn("Dîner d'automne", message.subject)
        self.assertIn("Bonjour Anna,", message.body)
        self.assertIn("Lukas Imboden", message.body)
        self.assertIn("mardi 15 octobre 2030, 19:00", message.body)
        self.assertNotIn("?ref=", message.body)  # a short note, not an invitation
        # cancelling a substitution does not make the member come
        self.assertEqual(RSVP.objects.get(event=self.event, member=self.lukas).status, "no")

    def test_cancelling_twice_is_harmless(self):
        self.designate()
        self.client.post(self.url, {"action": "cancel"}, follow=True)
        mail.outbox.clear()
        response = self.client.post(self.url, {"action": "cancel"}, follow=True)
        self.assertRedirects(response, self.detail_url)
        self.assertEqual(self.messages_of(response), [])
        self.assertEqual(mail.outbox, [])

    def test_saying_i_come_cancels_the_substitution(self):
        self.designate()
        mail.outbox.clear()
        response = self.client.post(reverse("club:event_rsvp", args=[self.event.pk]), {"status": "yes"}, follow=True)
        self.assertFalse(Substitute.objects.exists())
        self.assertEqual(RSVP.objects.get().status, "yes")
        self.assertEqual(self.messages_of(response), ["C'est noté, à bientôt ! 🥂",
                                                      "Ton remplacement est annulé : on prévient Anna Muster."])
        self.assertEqual([m.to for m in mail.outbox], [["anna.muster@example.com"]])
        self.assertIn("Remplacement annulé", mail.outbox[0].subject)

    def test_saying_i_do_not_come_keeps_the_substitution(self):
        self.designate()
        mail.outbox.clear()
        self.client.post(reverse("club:event_rsvp", args=[self.event.pk]), {"status": "no"})
        self.assertEqual(Substitute.objects.count(), 1)
        self.assertEqual(mail.outbox, [])

    def test_saying_i_come_without_substitute_sends_nothing(self):
        response = self.client.post(reverse("club:event_rsvp", args=[self.event.pk]), {"status": "yes"}, follow=True)
        self.assertEqual(self.messages_of(response), ["C'est noté, à bientôt ! 🥂"])
        self.assertEqual(mail.outbox, [])


class AccessTests(SubstituteTestCase):
    def test_a_past_event_cannot_get_a_substitute(self):
        url = reverse("club:event_substitute", args=[self.past.pk])
        for response in (self.client.get(url, follow=True), self.client.post(url, anna(), follow=True)):
            self.assertRedirects(response, reverse("club:event_detail", args=[self.past.pk]))
            self.assertEqual(self.messages_of(response), ["Cet événement est déjà passé."])
        self.assertFalse(Substitute.objects.exists())
        self.assertFalse(RSVP.objects.exists())
        self.assertEqual(mail.outbox, [])

    def test_unknown_event_is_404(self):
        self.assertEqual(self.client.get(reverse("club:event_substitute", args=[9999])).status_code, 404)

    def test_each_member_sees_and_changes_only_their_own_substitute(self):
        self.designate()  # lukas -> Anna
        alice = Client()
        alice.force_login(self.alice.user)
        self.designate(alice, first_name="Bernard", last_name="Zurbriggen", email="bernard@example.com")
        # each page shows only my own substitute
        self.assertContains(self.client.get(self.url), "anna.muster@example.com")
        self.assertNotContains(self.client.get(self.url), "bernard@example.com")
        self.assertContains(alice.get(self.url), "bernard@example.com")
        self.assertNotContains(alice.get(self.url), "anna.muster@example.com")
        # a forged request cannot name somebody else's substitute or member: the form has no such field
        alice.post(self.url, anna(first_name="Pirate", member=self.lukas.pk, id=Substitute.objects.get(member=self.lukas).pk,
                                  event=self.past.pk, pk=1))
        self.assertEqual(Substitute.objects.get(member=self.lukas).first_name, "Anna")
        self.assertEqual(Substitute.objects.get(member=self.alice).first_name, "Pirate")
        self.assertEqual(Substitute.objects.count(), 2)
        # cancelling is also mine only
        alice.post(self.url, {"action": "cancel", "member": self.lukas.pk})
        self.assertEqual([s.member for s in Substitute.objects.all()], [self.lukas])
        # the event page says who represents ME
        self.assertContains(self.client.get(self.detail_url), "Tu seras représenté·e par Anna Muster.")
        self.assertNotContains(alice.get(self.detail_url), "Anna Muster")
        self.assertNotContains(alice.get(self.detail_url), "Tu seras représenté·e")

    def test_get_never_changes_anything_and_unknown_actions_are_refused(self):
        self.designate()
        mail.outbox.clear()
        self.client.get(self.url + "?action=cancel")
        self.assertEqual(Substitute.objects.count(), 1)
        for action in ("drop-everything", ""):
            self.assertEqual(self.client.post(self.url, {"action": action}).status_code, 400)
        self.assertEqual(self.client.post(self.url).status_code, 400)
        self.assertEqual(self.client.put(self.url).status_code, 405)
        self.assertEqual(Substitute.objects.count(), 1)
        self.assertEqual(mail.outbox, [])

    def test_csrf_token_is_required(self):
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.lukas.user)
        self.assertEqual(strict.post(self.url, anna()).status_code, 403)
        self.assertFalse(Substitute.objects.exists())
        self.assertEqual(mail.outbox, [])


class PagesTests(SubstituteTestCase):
    def test_the_form_is_csp_clean_with_my_company_prefilled(self):
        page = self.client.get(self.url)
        assert_csp_clean(self, page)
        self.assertContains(page, "Tu ne peux pas venir ? Envoie quelqu'un de ton entreprise à ta place")
        self.assertContains(page, 'value="Lärchenwerk AG"')  # most of the time a colleague
        for name in ("first_name", "last_name", "email", "company", "job_title"):
            self.assertContains(page, f'name="{name}"')
        self.assertContains(page, "Envoyer l'invitation")
        self.assertNotContains(page, "Annuler le remplacement")  # nothing to cancel yet
        self.assertIsInstance(page.context["form"], SubstituteForm)

    def test_the_form_looks_like_the_invitation_form(self):
        html = self.client.get(self.url).content.decode()
        for autocomplete in ("given-name", "family-name", "email", "organization", "organization-title"):
            self.assertIn(f'autocomplete="{autocomplete}"', html)
        self.assertEqual(html.count('class="input"'), 5)

    def test_the_event_page_offers_the_substitution_then_shows_who_represents_me(self):
        page = self.client.get(self.detail_url)
        assert_csp_clean(self, page)
        self.assertContains(page, f'href="{self.url}"')
        self.assertContains(page, "Je ne peux pas venir : me faire remplacer")
        self.assertNotContains(page, "Tu seras représenté·e")
        self.designate()
        page = self.client.get(self.detail_url)
        assert_csp_clean(self, page)
        self.assertContains(page, "Tu seras représenté·e par Anna Muster.")
        self.assertContains(page, "Modifier")
        self.assertNotContains(page, "me faire remplacer")

    def test_a_past_event_page_offers_neither_substitution_nor_calendar(self):
        page = self.client.get(reverse("club:event_detail", args=[self.past.pk]))
        self.assertNotContains(page, "me faire remplacer")
        self.assertNotContains(page, "Ajouter à mon agenda")


class StaffSideTests(SubstituteTestCase):
    """What the team sees: the event tools, the badges to print and the rotating tables."""

    def setUp(self):
        super().setUp()
        self.staff = make_staff()
        self.crowd = [make_member(f"m{i}@example.com", first_name=f"Prénom{i}", last_name=f"Nom{i}") for i in range(7)]
        for member in self.crowd:
            RSVP.objects.create(event=self.event, member=member, status="yes")
        self.tools_url = reverse("club:staff_event", args=[self.event.pk])
        self.badges_url = reverse("club:staff_badges", args=[self.event.pk])

    def substitute_for(self, member, **extra):
        client = Client()
        client.force_login(member.user)
        client.post(self.url, anna(**extra))

    def as_staff(self, url):
        self.client.force_login(self.staff)
        return self.client.get(url)

    def test_event_tools_say_nothing_about_substitutes_when_there_are_none(self):
        page = self.as_staff(self.tools_url)
        assert_csp_clean(self, page)
        self.assertNotContains(page, "remplaçant")
        self.assertNotContains(page, "Remplaçant")

    def test_event_tools_count_and_list_the_substitutes(self):
        self.substitute_for(self.lukas)
        page = self.as_staff(self.tools_url)
        assert_csp_clean(self, page)
        self.assertContains(page, "+ 1 remplaçant·e</p>")
        self.assertContains(page, "🔁 Remplaçant·e·s")
        self.assertContains(page, "Anna Muster")
        self.assertContains(page, "Lärchenwerk AG")
        self.assertContains(page, "remplace Lukas Imboden")
        self.assertContains(page, 'href="mailto:anna.muster@example.com"')
        self.assertContains(page, "7 inscrits")  # the substitute is not counted as a registered member
        self.substitute_for(self.alice, first_name="Bernard", last_name="Zurbriggen", email="bernard@example.com")
        page = self.as_staff(self.tools_url)
        self.assertContains(page, "+ 2 remplaçant·e·s")
        self.assertContains(page, "remplace Alice Aubert")

    def test_substitute_data_is_escaped(self):
        self.substitute_for(self.lukas, first_name="<script>alert(1)</script>")
        page = self.as_staff(self.tools_url)
        self.assertNotContains(page, "<script>alert(1)</script>")
        self.assertContains(page, "&lt;script&gt;alert(1)&lt;/script&gt;")

    def test_one_badge_per_substitute_after_those_of_the_members_without_qr_code(self):
        self.substitute_for(self.lukas)
        response = self.as_staff(self.badges_url)
        assert_csp_clean(self, response)
        badges = [badge for page in response.context["pages"] for badge in page]
        self.assertEqual(response.context["badge_count"], 8)  # 7 members + 1 substitute
        self.assertEqual([qr is None for _person, qr in badges], [False] * 7 + [True])
        person, qr = badges[-1]
        self.assertEqual((person.first_name, person.last_name, person.company), ("Anna", "Muster", "Lärchenwerk AG"))
        self.assertContains(response, "Anna")
        self.assertContains(response, "Muster")
        self.assertContains(response, "Invité·e · remplace Lukas Imboden")
        self.assertContains(response, "8 badges")
        self.assertEqual(response.content.decode().count("<svg"), 7)  # a QR code per member, none for the substitute

    def test_badges_of_substitutes_follow_the_sheets_of_eight(self):
        self.substitute_for(self.lukas)
        self.substitute_for(self.alice, first_name="Bernard", last_name="Zurbriggen", email="bernard@example.com")
        response = self.as_staff(self.badges_url)
        self.assertEqual([len(page) for page in response.context["pages"]], [8, 1])
        self.assertEqual(response.context["badge_count"], 9)

    def test_a_member_who_comes_back_loses_the_badge_of_the_substitute(self):
        self.substitute_for(self.lukas)
        self.client.force_login(self.lukas.user)
        self.client.post(reverse("club:event_rsvp", args=[self.event.pk]), {"status": "yes"})
        response = self.as_staff(self.badges_url)
        self.assertEqual(response.context["badge_count"], 8)  # lukas himself, no substitute any more
        self.assertNotContains(response, "Invité·e")

    def test_the_seat_of_a_replaced_member_is_planned_and_shows_the_substitute(self):
        self.substitute_for(self.lukas)
        self.assertEqual(attendees(self.event).count(), 7)  # lukas is not coming himself...
        self.assertIn(self.lukas, seated_guests(self.event))  # ...but his seat is planned
        plan = generate_seating(self.event, rounds=2, table_size=4)
        self.assertEqual(SeatAssignment.objects.filter(plan=plan).count(), 8 * 2)
        self.assertEqual(SeatAssignment.objects.filter(plan=plan, member=self.lukas).count(), 2)
        page = self.as_staff(self.tools_url)
        self.assertContains(page, "Anna Muster (pour Lukas Imboden)", count=2)  # once per service
        self.assertNotContains(page, "Lukas Imboden</li>")  # the member himself is not listed
        self.assertContains(page, "Prénom0 Nom0</li>")

    def test_a_plan_made_before_the_substitution_shows_the_substitute_without_being_regenerated(self):
        RSVP.objects.filter(event=self.event, member=self.crowd[0]).update(status="yes")
        plan = generate_seating(self.event, rounds=1, table_size=4)
        self.assertEqual(SeatAssignment.objects.filter(plan=plan, member=self.crowd[0]).count(), 1)
        self.substitute_for(self.crowd[0])
        page = self.as_staff(self.tools_url)
        self.assertContains(page, "Anna Muster (pour Prénom0 Nom0)")
        self.assertNotContains(page, "Prénom0 Nom0</li>")

    def test_the_seat_is_given_back_when_the_substitution_is_cancelled(self):
        self.substitute_for(self.lukas)
        self.client.force_login(self.lukas.user)
        self.client.post(self.url, {"action": "cancel"})
        self.assertNotIn(self.lukas, seated_guests(self.event))
        plan = generate_seating(self.event, rounds=2, table_size=4)
        self.assertEqual(SeatAssignment.objects.filter(plan=plan).count(), 7 * 2)

    def test_without_substitutes_the_seated_guests_are_exactly_the_attendees(self):
        self.assertEqual(list(seated_guests(self.event)), list(attendees(self.event)))
        RSVP.objects.filter(event=self.event, member=self.crowd[0]).update(status="no")
        self.crowd[1].user.is_active = False
        self.crowd[1].user.save()
        self.assertEqual(list(seated_guests(self.event)), list(attendees(self.event)))

    def test_inactive_accounts_and_other_events_do_not_take_a_seat(self):
        other = Event.objects.create(title="Autre soirée", kind="dinner", location="Sion",
                                     starts_at=timezone.now() + timedelta(days=30))
        Substitute.objects.create(event=other, member=self.alice, first_name="Zoé", last_name="Z", email="z@example.com",
                                  company="Aubert SA")
        self.assertNotIn(self.alice, seated_guests(self.event))
        Substitute.objects.create(event=self.event, member=self.alice, first_name="Zoé", last_name="Z",
                                  email="z@example.com", company="Aubert SA")
        self.assertIn(self.alice, seated_guests(self.event))
        self.alice.user.is_active = False
        self.alice.user.save()
        self.assertNotIn(self.alice, seated_guests(self.event))

    def test_substitutes_get_no_introductions(self):
        self.substitute_for(self.lukas)
        generate_matches(self.event)
        self.assertFalse(Match.objects.filter(event=self.event, member_a=self.lukas).exists())
        self.assertFalse(Match.objects.filter(event=self.event, member_b=self.lukas).exists())


def unfold(ics):
    """The content lines of an .ics file once the folded lines are joined back (RFC 5545 section 3.1)."""
    return ics.replace("\r\n ", "").split("\r\n")


class CalendarFileTests(SubstituteTestCase):
    def setUp(self):
        super().setUp()
        self.calendar_url = reverse("club:event_calendar", args=[self.event.pk])

    def properties(self, response):
        return dict(line.split(":", 1) for line in unfold(response.content.decode()) if ":" in line)

    def test_download_headers(self):
        response = self.client.get(self.calendar_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/calendar; charset=utf-8")
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="diner-dautomne.ics"')

    def test_file_uses_crlf_and_short_lines(self):
        content = self.client.get(self.calendar_url).content.decode()
        self.assertTrue(content.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertTrue(content.endswith("END:VEVENT\r\nEND:VCALENDAR\r\n"))
        self.assertNotIn("\n", content.replace("\r\n", ""))  # no bare line feed
        self.assertNotIn("\r", content.replace("\r\n", ""))
        for line in content.split("\r\n"):
            self.assertLessEqual(len(line.encode("utf-8")), 75, line)

    def test_event_data_in_utc_with_a_stable_uid(self):
        properties = self.properties(self.client.get(self.calendar_url))
        self.assertEqual(properties["UID"], f"event-{self.event.pk}@club-des-affaires")
        self.assertEqual(properties["DTSTART"], "20301015T170000Z")  # 19:00 in Switzerland
        self.assertEqual(properties["DTEND"], "20301015T200000Z")  # three hours later
        self.assertRegex(properties["DTSTAMP"], r"^\d{8}T\d{6}Z$")
        self.assertEqual(properties["SUMMARY"], "Dîner d'automne")
        self.assertEqual(properties["LOCATION"], "Salle des Bisses\\, Martigny")
        self.assertEqual(properties["URL"], f"http://testserver{self.detail_url}")
        self.assertEqual(self.properties(self.client.get(self.calendar_url))["UID"], properties["UID"])  # same on every download

    def test_description_has_the_text_the_page_and_the_substitution_link(self):
        description = self.properties(self.client.get(self.calendar_url))["DESCRIPTION"]
        self.assertIn("Apéritif debout\\, puis trois services à trois tables différentes.", description)
        self.assertIn(f"http://testserver{self.detail_url}", description)
        self.assertIn(f"Empêché·e ? Fais-toi remplacer : http://testserver{self.url}", description)
        self.assertLess(description.index("Apéritif"), description.index(self.detail_url))
        self.assertLess(description.index(self.detail_url), description.index("Empêché·e"))

    def test_the_link_is_on_the_event_page_for_upcoming_events_only(self):
        page = self.client.get(self.detail_url)
        self.assertContains(page, f'href="{self.calendar_url}"')
        self.assertContains(page, "Ajouter à mon agenda")
        past = self.client.get(reverse("club:event_detail", args=[self.past.pk]))
        self.assertNotContains(past, "Ajouter à mon agenda")

    def test_only_members_can_download_and_nothing_can_be_posted(self):
        self.assertEqual(self.client.post(self.calendar_url).status_code, 405)
        self.client.logout()
        response = self.client.get(self.calendar_url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)

    def test_unknown_event_is_404_and_a_title_without_letters_still_gets_a_file_name(self):
        self.assertEqual(self.client.get(reverse("club:event_calendar", args=[9999])).status_code, 404)
        self.event.title = "🍷"
        self.event.save()
        self.assertIn('filename="evenement.ics"', self.client.get(self.calendar_url)["Content-Disposition"])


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

