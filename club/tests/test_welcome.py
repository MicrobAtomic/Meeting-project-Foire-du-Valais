"""Accepting an invitation request creates the account and e-mails a link to choose a password."""

import re
from unittest import mock
from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core import mail
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext

from club.models import Connection, InvitationRequest, Member, Sector
from club.services import welcome
from club.tests.helpers import PASSWORD, assert_csp_clean, make_member, make_staff

User = get_user_model()
LINK = re.compile(r"https?://\S+/connexion/bienvenue/\S+/\S+/")
NEW_PASSWORD = "Un-mot-de-passe-solide-2026"


def messages_of(response):
    return [str(message) for message in response.context["messages"]]


def link_in(message):
    """The path of the 'choose your password' link written in an e-mail."""
    return urlparse(LINK.search(message.body).group(0)).path


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])  # fast hashing: tests only
class WelcomeTestCase(TestCase):
    """A superuser in the administration, invitation requests to accept, and the member's own browser (`phone`)."""

    def setUp(self):
        self.addCleanup(translation.activate, settings.LANGUAGE_CODE)  # a request in German leaves it active in the thread
        self.staff = User.objects.create_superuser("equipe@example.com", "equipe@example.com", PASSWORD)
        self.client.force_login(self.staff)
        self.phone = Client()
        self.changelist = reverse("admin:club_invitationrequest_changelist")
        self.request = RequestFactory().get("/")

    def invitation(self, **extra):
        data = {"first_name": "Marie", "last_name": "Dupont", "email": "marie.dupont@example.com",
                "company": "Dupont SA", "job_title": "Directrice"}
        data.update(extra)
        return InvitationRequest.objects.create(**data)

    def run_action(self, action, *invitations):
        return self.client.post(
            self.changelist, {"action": action, "_selected_action": [i.pk for i in invitations]}, follow=True
        )

    def change_form_data(self, invitation, **extra):
        data = {"first_name": invitation.first_name, "last_name": invitation.last_name, "email": invitation.email,
                "company": invitation.company, "job_title": invitation.job_title, "language": invitation.language,
                "referred_by": invitation.referred_by_id or "", "message": "", "status": invitation.status}
        data.update(extra)
        return data

    def choose_password(self, link, password=NEW_PASSWORD, client=None):
        """Open the e-mailed link in the member's browser, then submit the form the way a browser would."""
        browser = client or self.phone
        page = browser.get(link, follow=True)
        return page, browser.post(page.request["PATH_INFO"], {"new_password1": password, "new_password2": password}, follow=True)


class AcceptingARequestTests(WelcomeTestCase):
    def assert_account_created_for_marie(self, invitation):
        user = User.objects.get(email="marie.dupont@example.com")
        self.assertEqual(User.objects.filter(email__iexact="marie.dupont@example.com").count(), 1)
        self.assertEqual(user.username, "marie.dupont@example.com")
        self.assertEqual((user.first_name, user.last_name), ("Marie", "Dupont"))
        self.assertFalse(user.has_usable_password())  # she chooses hers from the welcome e-mail
        member = user.member
        self.assertEqual((member.first_name, member.last_name, member.company, member.job_title),
                         ("Marie", "Dupont", "Dupont SA", "Directrice"))
        self.assertEqual(member.sector, Sector.OTHER)
        self.assertEqual(member.member_since, timezone.localdate().year)
        self.assertEqual(member.rank, Member.RANK_NEWCOMER)
        self.assertEqual((member.speaks_fr, member.speaks_de, member.speaks_en), (True, False, False))
        self.assertFalse(member.onboarding_done)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, InvitationRequest.Status.ACCEPTED)
        self.assertEqual(invitation.member, member)
        self.assertIsNotNone(invitation.welcome_sent_at)
        # one e-mail, to her, in French (the language of her request), with a link that opens the password form
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["marie.dupont@example.com"])
        self.assertEqual(message.subject, "Bienvenue au Club des Affaires")
        for text in ("Salut Marie,", "Ta demande est acceptée", "valable 3 jours", "2 minutes", "L'équipe du Club"):
            self.assertIn(text, message.body)
        self.assertNotIn("parrainé", message.body)  # nobody sponsored her
        page = self.phone.get(link_in(message), follow=True)
        self.assertContains(page, 'name="new_password1"')
        return member

    def test_the_action_creates_one_account_and_sends_the_welcome_email(self):
        invitation = self.invitation()
        response = self.run_action("accept_requests", invitation)
        self.assert_account_created_for_marie(invitation)
        self.assertEqual(messages_of(response), ["Compte créé pour Marie Dupont : l'e-mail de bienvenue est parti."])

    def test_changing_the_status_in_the_form_does_the_same(self):
        invitation = self.invitation()
        url = reverse("admin:club_invitationrequest_change", args=[invitation.pk])
        response = self.client.post(url, self.change_form_data(invitation, status="accepted"), follow=True)
        self.assert_account_created_for_marie(invitation)
        self.assertIn("Compte créé pour Marie Dupont : l'e-mail de bienvenue est parti.", messages_of(response))

    def test_changing_the_status_in_the_list_does_the_same(self):
        invitation = self.invitation()
        response = self.client.post(self.changelist, {
            "form-TOTAL_FORMS": "1", "form-INITIAL_FORMS": "1", "form-MIN_NUM_FORMS": "0", "form-MAX_NUM_FORMS": "1000",
            "form-0-id": invitation.pk, "form-0-status": "accepted", "_save": "Enregistrer",
        }, follow=True)
        self.assert_account_created_for_marie(invitation)
        self.assertIn("Compte créé pour Marie Dupont : l'e-mail de bienvenue est parti.", messages_of(response))

    def test_adding_a_request_by_hand_with_the_status_accepted_does_the_same(self):
        data = {"first_name": "Marie", "last_name": "Dupont", "email": "marie.dupont@example.com", "company": "Dupont SA",
                "job_title": "Directrice", "language": "fr", "referred_by": "", "message": "", "status": "accepted"}
        self.client.post(reverse("admin:club_invitationrequest_add"), data)
        self.assert_account_created_for_marie(InvitationRequest.objects.get())

    def test_the_other_statuses_create_nothing_and_send_nothing(self):
        invitation = self.invitation()
        url = reverse("admin:club_invitationrequest_change", args=[invitation.pk])
        for status in ("contacted", "declined", "new"):
            self.client.post(url, self.change_form_data(invitation, status=status))
        self.assertFalse(Member.objects.exists())
        self.assertEqual(User.objects.count(), 1)  # the superuser
        self.assertEqual(mail.outbox, [])
        invitation.refresh_from_db()
        self.assertIsNone(invitation.member)
        self.assertIsNone(invitation.welcome_sent_at)

    def test_editing_an_accepted_request_does_not_send_anything_again(self):
        invitation = self.invitation()
        self.run_action("accept_requests", invitation)
        mail.outbox.clear()
        invitation.refresh_from_db()
        url = reverse("admin:club_invitationrequest_change", args=[invitation.pk])
        self.client.post(url, self.change_form_data(invitation, job_title="Directrice générale"))
        self.client.post(url, self.change_form_data(invitation, status="declined"))
        self.client.post(url, self.change_form_data(invitation, status="accepted"))  # back to accepted: the account exists
        self.assertEqual(mail.outbox, [])
        self.assertEqual(Member.objects.count(), 1)

    def test_accepting_twice_creates_nothing_more(self):
        invitation = self.invitation()
        self.run_action("accept_requests", invitation)
        mail.outbox.clear()
        response = self.run_action("accept_requests", invitation)
        self.assertEqual((User.objects.filter(email="marie.dupont@example.com").count(), Member.objects.count()), (1, 1))
        self.assertEqual(mail.outbox, [])
        self.assertEqual(messages_of(response), ["Marie Dupont a déjà un compte : rien à faire."])
        invitation.refresh_from_db()
        self.assertEqual(welcome.accept(self.request, invitation), invitation.member)  # the service is idempotent too
        self.assertEqual((Member.objects.count(), len(mail.outbox)), (1, 0))

    def test_several_requests_are_accepted_at_once(self):
        first, second = self.invitation(), self.invitation(first_name="Paul", last_name="Roux", email="paul.roux@example.com")
        response = self.run_action("accept_requests", first, second)
        self.assertEqual(Member.objects.count(), 2)
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), ["marie.dupont@example.com", "paul.roux@example.com"])
        self.assertEqual(len(messages_of(response)), 2)

    def test_an_address_that_is_already_known_gets_no_second_account(self):
        known = make_member("Marie.Dupont@Example.com", first_name="Marie", last_name="Dupont", company="Ancienne SA")
        invitation = self.invitation(referred_by=make_member("camille@example.com"))
        self.run_action("accept_requests", invitation)
        self.assertEqual(User.objects.filter(email__iexact="marie.dupont@example.com").count(), 1)
        self.assertEqual(Member.objects.filter(first_name="Marie").count(), 1)
        invitation.refresh_from_db()
        self.assertEqual(invitation.member, known)
        self.assertEqual(invitation.status, InvitationRequest.Status.ACCEPTED)
        known.refresh_from_db()
        self.assertEqual((known.company, known.sector), ("Ancienne SA", "tech"))  # the existing card is left alone
        self.assertEqual(len(mail.outbox), 1)  # she still receives her link
        self.assertNotIn("parrainé", mail.outbox[0].body)  # no 'first membership' offer for someone already in the Club

    def test_a_former_member_who_applies_again_is_reactivated(self):
        former = make_member("marie.dupont@example.com", first_name="Marie", last_name="Dupont")
        former.user.is_active = False
        former.user.save()
        self.run_action("accept_requests", self.invitation())
        former.user.refresh_from_db()
        self.assertTrue(former.user.is_active)
        self.assertEqual(Member.objects.count(), 1)

    def test_a_staff_account_without_a_card_gets_a_card_not_a_second_account(self):
        colleague = make_staff("marie.dupont@example.com")
        self.run_action("accept_requests", self.invitation())
        self.assertEqual(User.objects.filter(email="marie.dupont@example.com").count(), 1)
        self.assertEqual(Member.objects.get(user=colleague).company, "Dupont SA")

    def test_the_language_of_the_request_decides_the_languages_spoken(self):
        expected = {"fr": (True, False, False), "de": (False, True, False), "en": (False, False, True)}
        for code, flags in expected.items():
            invitation = self.invitation(language=code, email=f"{code}@example.com")
            member = welcome.accept(self.request, invitation)
            self.assertEqual((member.speaks_fr, member.speaks_de, member.speaks_en), flags, code)

    def test_a_failing_mail_server_keeps_the_account_and_shows_the_error(self):
        invitation = self.invitation()
        with mock.patch("club.services.welcome.send_mail", side_effect=OSError("SMTP down")):
            with self.assertLogs("club.admin", level="ERROR"):
                response = self.run_action("accept_requests", invitation)
        [message] = messages_of(response)
        self.assertIn("Compte créé pour Marie Dupont, mais l'e-mail de bienvenue n'est pas parti (SMTP down)", message)
        self.assertIn("Renvoyer l'e-mail de bienvenue", message)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, InvitationRequest.Status.ACCEPTED)
        self.assertIsNotNone(invitation.member)  # the account is there...
        self.assertIsNone(invitation.welcome_sent_at)  # ...and the team can see the e-mail did not leave
        # once the problem is fixed, the resend action sends it
        response = self.run_action("resend_welcome_emails", invitation)
        self.assertEqual(messages_of(response), ["1 e-mail de bienvenue envoyé."])
        self.assertEqual([m.to for m in mail.outbox], [["marie.dupont@example.com"]])
        invitation.refresh_from_db()
        self.assertIsNotNone(invitation.welcome_sent_at)

    def test_the_service_raises_the_mail_error_after_creating_the_account(self):
        invitation = self.invitation()
        with mock.patch("club.services.welcome.send_mail", side_effect=OSError("SMTP down")):
            with self.assertRaises(OSError):
                welcome.accept(self.request, invitation)
        invitation.refresh_from_db()
        self.assertIsNotNone(invitation.member)
        self.assertEqual(invitation.status, InvitationRequest.Status.ACCEPTED)

    def test_resending_needs_an_account_and_an_active_member(self):
        waiting = self.invitation()
        response = self.run_action("resend_welcome_emails", waiting)
        self.assertEqual(mail.outbox, [])
        self.assertIn("Marie Dupont n'a pas encore de compte : passe d'abord la demande à « Acceptée ».", messages_of(response))
        self.run_action("accept_requests", waiting)
        waiting.refresh_from_db()
        waiting.member.user.is_active = False
        waiting.member.user.save()
        mail.outbox.clear()
        self.run_action("resend_welcome_emails", waiting)
        self.assertEqual(mail.outbox, [])

    def test_actions_are_reserved_to_people_who_may_change_requests(self):
        invitation = self.invitation()
        viewer = User.objects.create_user("lecteur@example.com", "lecteur@example.com", PASSWORD, is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_invitationrequest"))
        self.client.force_login(viewer)
        self.run_action("accept_requests", invitation)
        self.assertFalse(Member.objects.exists())
        self.assertEqual(mail.outbox, [])


class WelcomeEmailTests(WelcomeTestCase):
    def probe(self):
        """Replace the translation function of the service: records the language active at each call."""
        spoken = []

        def record(text):
            spoken.append(translation.get_language())
            return text

        return spoken, mock.patch("club.services.welcome._", side_effect=record)

    def test_the_email_is_written_in_the_language_of_the_request(self):
        for code in ("fr", "de", "en"):
            invitation = self.invitation(language=code, email=f"{code}@example.com")
            spoken, patched = self.probe()
            with patched:
                welcome.accept(self.request, invitation)
            self.assertTrue(spoken, code)
            self.assertEqual(set(spoken), {code}, code)  # every sentence of the e-mail, in that language only
            with translation.override(code):
                self.assertEqual(mail.outbox[-1].subject, gettext("Bienvenue au Club des Affaires"), code)
        self.assertEqual([m.to[0] for m in mail.outbox], ["fr@example.com", "de@example.com", "en@example.com"])

    def test_a_sponsored_request_names_the_sponsor_and_the_offer(self):
        sponsor = make_member("camille@example.com", first_name="Camille", last_name="Rey")
        self.run_action("accept_requests", self.invitation(referred_by=sponsor))
        self.assertIn(
            f"Camille Rey t'a parrainé·e : ta première cotisation est de "
            f"{settings.REFERRAL_NEW_MEMBER_PRICE} CHF au lieu de {settings.MEMBERSHIP_PRICE} CHF.",
            mail.outbox[0].body,
        )

    @override_settings(MEMBERSHIP_PRICE=600, REFERRAL_NEW_MEMBER_PRICE=420, PASSWORD_RESET_TIMEOUT=5 * 86400)
    def test_prices_and_validity_come_from_the_settings(self):
        sponsor = make_member("camille@example.com", first_name="Camille", last_name="Rey")
        self.run_action("accept_requests", self.invitation(referred_by=sponsor))
        body = mail.outbox[0].body
        self.assertIn("ta première cotisation est de 420 CHF au lieu de 600 CHF.", body)
        self.assertIn("valable 5 jours", body)

    def test_the_link_is_absolute_and_belongs_to_the_account_it_was_made_for(self):
        member = make_member("alice@example.com")
        link = welcome.password_link(self.request, member.user)
        self.assertTrue(link.startswith("http://testserver/connexion/bienvenue/"), link)
        page = self.phone.get(urlparse(link).path, follow=True)
        self.assertFalse(page.context["user"].is_authenticated)  # opening the link does not log anybody in
        self.assertContains(page, 'name="new_password1"')

    def test_the_short_email_for_a_member_without_a_password(self):
        german = make_member("hans@example.com", first_name="Hans", speaks_fr=False, speaks_de=True)
        english = make_member("eve@example.com", first_name="Eve", speaks_fr=False, speaks_en=True)
        french = make_member("alice@example.com", first_name="Alice")
        for member, code in ((french, "fr"), (german, "de"), (english, "en")):
            spoken, patched = self.probe()
            with patched:
                welcome.send_password_email(self.request, member)
            self.assertEqual(set(spoken), {code}, code)
        message = mail.outbox[0]
        self.assertEqual((message.to, message.subject), (["alice@example.com"], "Choisis ton mot de passe"))
        for text in ("Salut Alice,", "Voici ton lien pour choisir ton mot de passe", "valable 3 jours", "ne sert qu'une fois"):
            self.assertIn(text, message.body)
        self.assertEqual(len(mail.outbox), 3)


class PasswordPageTests(WelcomeTestCase):
    def welcomed_member(self):
        self.run_action("accept_requests", self.invitation())
        return Member.objects.get(user__email="marie.dupont@example.com"), link_in(mail.outbox[-1])

    def test_the_link_shows_the_form_and_a_password_logs_the_new_member_in(self):
        member, link = self.welcomed_member()
        page = self.phone.get(link, follow=True)
        assert_csp_clean(self, page)
        self.assertContains(page, 'name="new_password1"')
        self.assertContains(page, 'name="new_password2"')
        self.assertContains(page, 'class="input"')
        self.assertContains(page, "Choisis ton mot de passe")
        token = link.rstrip("/").split("/")[-1]
        self.assertIn("/set-password/", page.request["PATH_INFO"])  # the signed token does not stay in the address bar
        self.assertNotIn(token, page.request["PATH_INFO"])
        done = self.phone.post(page.request["PATH_INFO"], {"new_password1": NEW_PASSWORD, "new_password2": NEW_PASSWORD}, follow=True)
        self.assertRedirects(done, reverse("club:profile_edit"))  # straight to the card she must check
        self.assertIn("Bienvenue au Club ! Vérifie ta carte : c'est elle que les autres membres verront.", messages_of(done))
        self.assertContains(done, "Dupont SA")
        member.user.refresh_from_db()
        self.assertTrue(member.user.check_password(NEW_PASSWORD))
        self.assertEqual(self.phone.get(reverse("club:home")).status_code, 200)  # logged in
        # and the password works for a normal login later on
        self.assertEqual(Client().post(reverse("login"), {"username": "marie.dupont@example.com", "password": NEW_PASSWORD}).status_code, 302)

    def test_the_link_works_only_once(self):
        member, link = self.welcomed_member()
        self.choose_password(link)
        again = Client().get(link, follow=True)
        self.assertEqual(again.status_code, 200)
        self.assertFalse(again.context["validlink"])
        self.assertNotContains(again, 'name="new_password1"')
        self.assertContains(again, "Ce lien n'est plus valable")
        self.assertContains(again, f'href="{reverse("club:magic_link_request")}"')
        self.assertContains(again, "Recevoir un lien de connexion")
        self.assertContains(again, f'href="{reverse("login")}"')  # she may simply have forgotten she chose a password
        # and nobody can use the old link to change the password again
        Client().post(link, {"new_password1": "Autre-mot-de-passe-2026", "new_password2": "Autre-mot-de-passe-2026"})
        member.user.refresh_from_db()
        self.assertTrue(member.user.check_password(NEW_PASSWORD))
        self.assertFalse(member.user.check_password("Autre-mot-de-passe-2026"))

    def test_an_expired_link_is_refused(self):
        _member, link = self.welcomed_member()
        with override_settings(PASSWORD_RESET_TIMEOUT=-1):
            page = Client().get(link, follow=True)
        self.assertFalse(page.context["validlink"])
        self.assertContains(page, "Recevoir un lien de connexion")

    def test_invalid_links_get_the_friendly_page_that_is_csp_clean(self):
        member = make_member("alice@example.com")
        uid = welcome.password_link(self.request, member.user).split("/")[-3]
        for args in (["MQ", "faux-lien"], ["pas-un-uid", "x"], [uid, "000-faux"], ["!!!", "abc-def"]):
            page = self.phone.get(reverse("password_set", args=args))
            assert_csp_clean(self, page)
            self.assertFalse(page.context["validlink"], args)
            self.assertContains(page, "Ce lien n'est plus valable")
            self.assertContains(page, f'href="{reverse("club:magic_link_request")}"')
            self.assertContains(page, "Recevoir un lien de connexion")

    def test_a_weak_or_mismatched_password_is_refused_and_nothing_changes(self):
        member, link = self.welcomed_member()
        page = self.phone.get(link, follow=True)
        path = page.request["PATH_INFO"]
        for first, second in (("court", "court"), ("12345678901234", "12345678901234"), (NEW_PASSWORD, "autre-chose-2026!")):
            response = self.phone.post(path, {"new_password1": first, "new_password2": second})
            self.assertEqual(response.status_code, 200, first)
            self.assertContains(response, 'role="alert"')
            self.assertContains(response, 'name="new_password1"')
        member.user.refresh_from_db()
        self.assertFalse(member.user.has_usable_password())
        self.assertNotIn("_auth_user_id", self.phone.session)
        # the form tells how long the password must be (it reads the validators, not a copy of the number)
        self.assertContains(page, "Au moins 10 caractères")

    def test_choosing_a_password_needs_the_csrf_token(self):
        member, link = self.welcomed_member()
        strict = Client(enforce_csrf_checks=True)
        page = strict.get(link, follow=True)
        response = strict.post(page.request["PATH_INFO"], {"new_password1": NEW_PASSWORD, "new_password2": NEW_PASSWORD})
        self.assertEqual(response.status_code, 403)
        member.user.refresh_from_db()
        self.assertFalse(member.user.has_usable_password())

    def test_the_password_link_of_an_existing_member_works_too(self):
        member = make_member("alice@example.com", first_name="Alice")
        welcome.send_password_email(self.request, member)
        page, done = self.choose_password(link_in(mail.outbox[0]))
        self.assertRedirects(done, reverse("club:profile_edit"))
        member.user.refresh_from_db()
        self.assertTrue(member.user.check_password(NEW_PASSWORD))
        self.assertFalse(member.user.check_password(PASSWORD))


class JoinLanguageTests(TestCase):
    def setUp(self):
        self.addCleanup(translation.activate, settings.LANGUAGE_CODE)
        self.url = reverse("club:join")

    def apply(self, email, **headers):
        data = {"first_name": "Marie", "last_name": "Dupont", "email": email, "company": "Dupont SA",
                "job_title": "Directrice", "website": ""}
        self.client.post(self.url, data, **headers)
        return InvitationRequest.objects.get(email=email)

    def test_the_form_records_the_language_of_the_page(self):
        for code in ("de", "en", "fr"):
            self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = code
            self.assertEqual(self.apply(f"{code}@example.com").language, code)

    def test_the_browser_language_counts_when_nothing_was_chosen(self):
        request = self.apply("hans@example.com", headers={"Accept-Language": "de-CH,de;q=0.9,fr;q=0.5"})
        self.assertEqual(request.language, "de")

    def test_an_unsupported_language_falls_back_to_french(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "it"
        self.assertEqual(self.apply("luca@example.com").language, "fr")

    def test_the_recorded_language_is_the_one_of_the_welcome_email(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "de"
        invitation = self.apply("hans@example.com")
        member = welcome.accept(RequestFactory().get("/"), invitation)
        self.assertEqual((member.speaks_fr, member.speaks_de), (False, True))


class MemberActionTests(WelcomeTestCase):
    def setUp(self):
        super().setUp()
        self.changelist = reverse("admin:club_member_changelist")
        self.alice = make_member("alice@example.com", first_name="Alice", last_name="Alpin")
        self.bob = make_member("bob@example.com", first_name="Bob", last_name="Bobson")

    def run_member_action(self, action, *members):
        return self.client.post(
            self.changelist, {"action": action, "_selected_action": [m.pk for m in members]}, follow=True
        )

    def test_the_team_can_send_a_link_to_choose_a_password(self):
        german = make_member("hans@example.com", first_name="Hans", speaks_fr=False, speaks_de=True)
        inactive = make_member("zoe@example.com", first_name="Zoé")
        inactive.user.is_active = False
        inactive.user.save()
        response = self.run_member_action("send_password_links", self.alice, german, inactive)
        self.assertEqual(messages_of(response), ["2 liens envoyés."])
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), ["alice@example.com", "hans@example.com"])
        alice_mail = next(m for m in mail.outbox if m.to == ["alice@example.com"])
        self.assertEqual(alice_mail.subject, "Choisis ton mot de passe")
        _page, done = self.choose_password(link_in(alice_mail))
        self.assertRedirects(done, reverse("club:profile_edit"))
        self.alice.user.refresh_from_db()
        self.assertTrue(self.alice.user.check_password(NEW_PASSWORD))

    def test_deactivating_removes_the_card_from_the_album_but_keeps_the_meetings(self):
        carol = make_member("carol@example.com", first_name="Carol", last_name="Cotter")
        Connection.link(self.bob, carol)
        self.client.force_login(self.alice.user)
        self.assertContains(self.client.get(reverse("club:album")), "Bobson")
        self.client.force_login(self.staff)
        response = self.run_member_action("deactivate_members", self.bob)
        self.assertEqual(messages_of(response), ["1 membre désactivé : sa carte n'apparaît plus dans l'album."])
        self.bob.user.refresh_from_db()
        self.assertFalse(self.bob.user.is_active)
        self.assertFalse(Client().login(username="bob@example.com", password=PASSWORD))  # he cannot come back in
        self.client.force_login(self.alice.user)
        self.assertNotContains(self.client.get(reverse("club:album")), "Bobson")
        self.assertEqual(Connection.objects.count(), 1)  # the meetings stay
        self.assertTrue(Member.objects.filter(pk=self.bob.pk).exists())

    def test_reactivating_brings_the_card_back(self):
        self.bob.user.is_active = False
        self.bob.user.save()
        response = self.run_member_action("reactivate_members", self.bob)
        self.assertEqual(messages_of(response), ["1 membre réactivé."])
        self.bob.user.refresh_from_db()
        self.assertTrue(self.bob.user.is_active)
        self.client.force_login(self.alice.user)
        self.assertContains(self.client.get(reverse("club:album")), "Bobson")

    def test_the_list_shows_who_is_active(self):
        self.assertNotContains(self.client.get(self.changelist), "icon-no.svg")  # everybody is active (and visible)
        self.bob.user.is_active = False
        self.bob.user.save()
        listing = self.client.get(self.changelist)
        self.assertContains(listing, "icon-no.svg")
        self.assertContains(listing, "Actif")  # the column header
        inactive_only = self.client.get(self.changelist + "?user__is_active__exact=0")
        self.assertContains(inactive_only, "Bobson")
        self.assertNotContains(inactive_only, "Alpin")

    def test_nobody_can_deactivate_their_own_account(self):
        mine = Member.objects.create(user=self.staff, first_name="Eva", last_name="Équipe", company="Club", job_title="Équipe",
                                     sector="other", member_since=2020)
        response = self.run_member_action("deactivate_members", mine, self.bob)
        self.assertIn("Tu ne peux pas désactiver ton propre compte.", messages_of(response))
        self.staff.refresh_from_db()
        self.assertTrue(self.staff.is_active)
        self.bob.user.refresh_from_db()
        self.assertFalse(self.bob.user.is_active)
