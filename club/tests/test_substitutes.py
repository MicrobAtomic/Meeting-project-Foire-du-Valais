"""Se faire remplacer pour une soirée : formulaire, e-mails, annulation, isolation entre membres."""

from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest import mock

from django.core import mail
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone, translation

from club.forms import SubstituteForm
from club.models import RSVP, Event, Substitute
from club.tests.helpers import assert_csp_clean, make_member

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
