"""« Je peux aider sur… / Je cherche… »: the themes of mutual help, their bonus in « Tes 3 rencontres » and their display.

A discreet door, never the core: affinities still weigh more than a synergy (see SynergyScoreTests)."""

from datetime import timedelta
from html import unescape
from io import StringIO

from unittest import mock

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone, translation

from club import demo_data
from club.management.commands import seed_demo
from club.models import RSVP, Connection, Event, Expertise, Match, Member, MemberExpertise
from club.services.events import generate_matches
from club.services.expertise import MAX_PER_KIND, save_expertise
from club.services.intros import intros_for
from club.services.matching import (
    MAX_SYNERGIES_PER_PAIR, WEIGHT_CROSS_SECTOR, WEIGHT_SHARED_LIKE, WEIGHT_SYNERGY, Profile, Proposal, compute_matches,
    pair_key, score_pair,
)
from club.tests.helpers import assert_csp_clean, make_member, make_staff

FR = frozenset({"fr"})
DE = frozenset({"de"})
OFFER, NEED = MemberExpertise.Kind.OFFER, MemberExpertise.Kind.NEED


def theme(slug, label_fr=None, **extra):
    return Expertise.objects.create(slug=slug, emoji=extra.pop("emoji", "🧰"), label_fr=label_fr or slug.capitalize(), **extra)


def profile(member_id, offers=(), needs=(), sector="tech", **extra):
    return Profile(member_id, sector, extra.pop("languages", FR), offers=frozenset(offers), needs=frozenset(needs), **extra)


class SynergyScoreTests(SimpleTestCase):
    """Score of a pair: +4 per need of one covered by the other (both directions), at most 2 per pair."""

    def base_score(self):
        return score_pair(profile(1), profile(2, sector="finance")).score  # the same pair, without any theme

    def test_the_weights_keep_affinities_at_the_centre(self):
        self.assertEqual((WEIGHT_SYNERGY, MAX_SYNERGIES_PER_PAIR), (4, 2))
        self.assertLess(WEIGHT_SYNERGY, 2 * WEIGHT_SHARED_LIKE)  # two shared passions beat one synergy

    def test_a_need_covered_by_the_other_adds_four_points(self):
        without = score_pair(profile(1), profile(2, sector="finance"))
        helper_is_second = score_pair(profile(1, needs={"digital"}), profile(2, offers={"digital"}, sector="finance"))
        helper_is_first = score_pair(profile(1, offers={"digital"}), profile(2, needs={"digital"}, sector="finance"))
        self.assertEqual(without.synergies, ())
        self.assertEqual(helper_is_second.score, without.score + WEIGHT_SYNERGY)
        self.assertEqual(helper_is_second.synergies, ((2, 1, "digital"),))  # (helper id, seeker id, slug)
        self.assertEqual(helper_is_first.score, without.score + WEIGHT_SYNERGY)
        self.assertEqual(helper_is_first.synergies, ((1, 2, "digital"),))

    def test_a_synergy_in_each_direction_adds_eight_points(self):
        p = profile(1, offers={"digital"}, needs={"marche-alemanique"})
        q = profile(2, offers={"marche-alemanique"}, needs={"digital"}, sector="construction")
        proposal = score_pair(p, q)
        self.assertEqual(proposal.score, score_pair(profile(1), profile(2, sector="construction")).score + 2 * WEIGHT_SYNERGY)
        self.assertEqual(set(proposal.synergies), {(1, 2, "digital"), (2, 1, "marche-alemanique")})

    def test_at_most_two_synergies_are_counted_per_pair(self):
        three = {"digital", "marketing", "financement"}
        one_way = score_pair(profile(1, offers=three), profile(2, needs=three, sector="finance"))
        self.assertEqual(len(one_way.synergies), 2)
        self.assertEqual(one_way.score, self.base_score() + 2 * WEIGHT_SYNERGY)
        # when they can help each other, one of each direction is kept before a second one the same way
        mixed = score_pair(profile(1, offers=three, needs={"export"}), profile(2, needs=three, offers={"export"}, sector="finance"))
        self.assertEqual(len(mixed.synergies), 2)
        self.assertEqual({(helper, seeker) for helper, seeker, _slug in mixed.synergies}, {(1, 2), (2, 1)})

    def test_no_synergy_without_a_need_covered_by_an_offer(self):
        cases = {
            "no themes": (profile(1), profile(2)),
            "offers only": (profile(1, offers={"digital"}), profile(2, offers={"digital"})),
            "needs only": (profile(1, needs={"digital"}), profile(2, needs={"digital"})),
            "other themes": (profile(1, offers={"digital"}), profile(2, needs={"export"})),
            "own offer is not a need": (profile(1, offers={"digital"}, needs={"digital"}), profile(2)),
        }
        for name, (p, q) in cases.items():
            proposal = score_pair(p, q)
            self.assertEqual(proposal.synergies, (), name)
            self.assertEqual(proposal.score, score_pair(profile(1), profile(2)).score, name)

    def test_existing_callers_still_build_profiles_and_proposals_without_themes(self):
        self.assertEqual(Profile(1, "tech", FR).offers, frozenset())
        self.assertEqual(Profile(1, "tech", FR).needs, frozenset())
        self.assertEqual(Proposal(1, 2, 0, (), (), False, False).synergies, ())

    def test_the_absolute_rules_do_not_change(self):
        helper, seeker = profile(1, offers={"digital"}, languages=FR), profile(2, needs={"digital"}, languages=DE)
        self.assertIsNone(score_pair(helper, seeker))  # no common language: never, whatever the synergy
        friends = [profile(1, offers={"digital"}), profile(2, needs={"digital"}), profile(3)]
        pairs = {(m.a, m.b) for m in compute_matches(friends, {pair_key(1, 2)}, per_person=2)}
        self.assertNotIn((1, 2), pairs)  # they already know each other: never, whatever the synergy

    def test_a_synergy_is_a_bonus_two_shared_passions_still_win(self):
        profiles = [
            profile(1, needs={"digital"}, likes=frozenset({"ski", "golf"})),
            profile(2, offers={"digital"}),  # synergy with 1 (+4)
            profile(3, likes=frozenset({"ski", "golf"})),  # two shared passions with 1 (+6)
        ]
        best = compute_matches(profiles, set(), per_person=1)[0]
        self.assertEqual((best.a, best.b), (1, 3))

    def test_the_proposal_carries_its_synergies_and_stays_deterministic(self):
        profiles = [profile(1, offers={"digital"}), profile(2, needs={"digital"}), profile(3), profile(4, needs={"digital"})]
        first = compute_matches(profiles, set(), seed=7)
        self.assertEqual(first, compute_matches(profiles, set(), seed=7))
        by_pair = {(m.a, m.b): m.synergies for m in first}
        self.assertEqual(by_pair[(1, 2)], ((1, 2, "digital"),))
        self.assertEqual(by_pair[(1, 4)], ((1, 4, "digital"),))
        self.assertEqual(by_pair[(2, 4)], ())


class SaveExpertiseTests(TestCase):
    def setUp(self):
        self.alice = make_member("alice@example.com")
        self.bob = make_member("bob@example.com")
        self.themes = {slug: theme(slug) for slug in ("digital", "marketing", "export", "financement", "juridique")}

    def slugs(self, member, kind):
        return set(MemberExpertise.objects.filter(member=member, kind=kind).values_list("expertise__slug", flat=True))

    def test_saves_and_replaces_the_themes_of_that_member_only(self):
        t = self.themes
        save_expertise(self.bob, [t["export"]], [t["juridique"]])
        save_expertise(self.alice, [t["digital"], t["marketing"]], [t["financement"]])
        self.assertEqual((self.slugs(self.alice, OFFER), self.slugs(self.alice, NEED)), ({"digital", "marketing"}, {"financement"}))
        save_expertise(self.alice, [t["marketing"], t["export"]], [])
        self.assertEqual((self.slugs(self.alice, OFFER), self.slugs(self.alice, NEED)), ({"marketing", "export"}, set()))
        self.assertEqual((self.slugs(self.bob, OFFER), self.slugs(self.bob, NEED)), ({"export"}, {"juridique"}))

    def test_saving_the_same_themes_twice_changes_nothing(self):
        save_expertise(self.alice, [self.themes["digital"]], [self.themes["export"]])
        before = set(MemberExpertise.objects.values_list("pk", flat=True))
        save_expertise(self.alice, [self.themes["digital"], self.themes["digital"]], [self.themes["export"]])
        self.assertEqual(set(MemberExpertise.objects.values_list("pk", flat=True)), before)

    def test_at_most_three_themes_per_kind_and_nothing_is_written_beyond(self):
        t = self.themes
        save_expertise(self.alice, [t["digital"]], [t["export"]])
        save_expertise(self.alice, [t["digital"], t["marketing"], t["export"]], [t["financement"], t["juridique"], t["digital"]])
        self.assertEqual(MAX_PER_KIND, 3)
        self.assertEqual(MemberExpertise.objects.filter(member=self.alice).count(), 6)  # 3 + 3 is allowed
        for too_many in (
            ([t["digital"], t["marketing"], t["export"], t["financement"]], []),
            ([], [t["digital"], t["marketing"], t["export"], t["financement"]]),
        ):
            with self.assertRaises(ValidationError):
                save_expertise(self.alice, *too_many)
            self.assertEqual(MemberExpertise.objects.filter(member=self.alice).count(), 6)  # untouched

    def test_the_database_refuses_the_same_theme_twice_in_the_same_kind(self):
        MemberExpertise.objects.create(member=self.alice, expertise=self.themes["digital"], kind=OFFER)
        with self.assertRaises(IntegrityError), transaction.atomic():
            MemberExpertise.objects.create(member=self.alice, expertise=self.themes["digital"], kind=OFFER)
        MemberExpertise.objects.create(member=self.alice, expertise=self.themes["digital"], kind=NEED)  # the other kind is fine


class ExpertiseLabelTests(TestCase):
    def test_label_follows_the_active_language_and_falls_back_to_french(self):
        full = Expertise.objects.create(slug="digital", emoji="💻", label_fr="Digital & IA", label_de="Digitalisierung & KI",
                                        label_en="Digital & AI")
        partial = Expertise.objects.create(slug="export", emoji="🌍", label_fr="Export & international")
        for language, expected in (("fr", "Digital & IA"), ("de", "Digitalisierung & KI"), ("en", "Digital & AI")):
            with translation.override(language):
                self.assertEqual(full.label, expected, language)
        for language in ("fr", "de", "en"):
            with translation.override(language):
                self.assertEqual(partial.label, "Export & international", language)  # no translation typed in: French
        self.assertEqual(str(full), "💻 Digital & IA")
        self.assertEqual([t.slug for t in Expertise.objects.all()], ["digital", "export"])  # ordered by (order, slug)


class GenerateMatchesSynergyTests(TestCase):
    def setUp(self):
        self.event = Event.objects.create(is_published=True, title="Dîner", kind="dinner", location="Martigny",
                                          starts_at=timezone.now() + timedelta(days=5))
        self.alice = make_member("alice@example.com", first_name="Alice", sector="tech")
        self.bob = make_member("bob@example.com", first_name="Bob", sector="finance")
        self.carla = make_member("carla@example.com", first_name="Carla", sector="health")
        for member in (self.alice, self.bob, self.carla):
            RSVP.objects.create(event=self.event, member=member, status=RSVP.Status.YES)
        self.digital, self.export = theme("digital"), theme("export")

    def match(self, first, second):
        a, b = sorted((first.pk, second.pk))
        return Match.objects.get(event=self.event, member_a_id=a, member_b_id=b)

    def test_the_synergies_are_stored_as_helper_seeker_slug(self):
        save_expertise(self.alice, [self.digital], [self.export])
        save_expertise(self.bob, [self.export], [self.digital])
        generate_matches(self.event)
        self.assertCountEqual(self.match(self.alice, self.bob).synergies,
                              [[self.alice.pk, self.bob.pk, "digital"], [self.bob.pk, self.alice.pk, "export"]])
        self.assertEqual(self.match(self.alice, self.carla).synergies, [])
        # tech / finance / health: different sectors, no shared affinity, nobody is a newcomer
        self.assertEqual(self.match(self.alice, self.carla).score, WEIGHT_CROSS_SECTOR)
        self.assertEqual(self.match(self.alice, self.bob).score, WEIGHT_CROSS_SECTOR + 2 * WEIGHT_SYNERGY)

    def test_without_any_theme_nothing_changes(self):
        generate_matches(self.event)
        self.assertEqual(Match.objects.count(), 3)
        self.assertTrue(all(m.synergies == [] for m in Match.objects.all()))

    def test_people_who_already_met_get_no_synergy_introduction(self):
        save_expertise(self.alice, [self.digital], [])
        save_expertise(self.bob, [], [self.digital])
        Connection.link(self.alice, self.bob)
        generate_matches(self.event)
        a, b = sorted((self.alice.pk, self.bob.pk))
        self.assertFalse(Match.objects.filter(event=self.event, member_a_id=a, member_b_id=b).exists())


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SeededSynergyTests(TestCase):
    """The demo storyline: Camille and Lukas help each other, in both directions."""

    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.camille = Member.objects.get(user__email="camille.rey@example.com")
        cls.lukas = Member.objects.get(user__email="lukas.imboden@example.com")
        cls.dinner = Event.objects.get(title="Dîner d'automne")

    def slugs(self, member, kind):
        return set(MemberExpertise.objects.filter(member=member, kind=kind).values_list("expertise__slug", flat=True))

    def test_fourteen_themes_in_three_languages(self):
        self.assertEqual(Expertise.objects.count(), 14)
        self.assertFalse(Expertise.objects.filter(Q(label_de="") | Q(label_en="")).exists())
        digital = Expertise.objects.get(slug="digital")
        self.assertEqual((digital.emoji, digital.label_fr, digital.label_de, digital.label_en),
                         ("💻", "Digital & IA", "Digitalisierung & KI", "Digital & AI"))

    def test_camille_and_lukas_are_a_synergy_in_both_directions(self):
        self.assertEqual((self.slugs(self.camille, OFFER), self.slugs(self.camille, NEED)), ({"digital"}, {"marche-alemanique"}))
        self.assertEqual((self.slugs(self.lukas, OFFER), self.slugs(self.lukas, NEED)), ({"marche-alemanique"}, {"digital"}))
        a, b = sorted((self.camille.pk, self.lukas.pk))
        match = Match.objects.get(event=self.dinner, member_a_id=a, member_b_id=b)
        self.assertCountEqual(match.synergies, [[self.camille.pk, self.lukas.pk, "digital"],
                                                [self.lukas.pk, self.camille.pk, "marche-alemanique"]])

    def test_lukas_stays_at_the_top_of_camilles_introductions(self):
        intros = intros_for(self.camille, self.dinner)
        self.assertEqual(len(intros), 3)
        self.assertEqual(intros[0]["other"], self.lukas)
        self.assertGreater(intros[0]["score"], intros[1]["score"])

    def test_every_other_member_has_one_or_two_offers_and_at_most_two_needs(self):
        for member in Member.objects.exclude(pk__in=[self.camille.pk, self.lukas.pk]):
            self.assertIn(len(self.slugs(member, OFFER)), (1, 2), member)
            self.assertLessEqual(len(self.slugs(member, NEED)), 2, member)
            self.assertFalse(self.slugs(member, OFFER) & self.slugs(member, NEED), member)

    def test_the_offers_are_coherent_with_the_sector(self):
        for member in Member.objects.exclude(pk__in=[self.camille.pk, self.lukas.pk]):
            allowed = set(demo_data.SECTOR_EXPERTISE[member.sector]) | ({"marche-alemanique"} if member.speaks_de else set())
            self.assertTrue(self.slugs(member, OFFER) <= allowed, (member, self.slugs(member, OFFER)))

    def test_the_help_themes_do_not_move_the_existing_draws(self):
        """Own generator for the themes: the connections (hence the 15 % index) are the same with or without them."""
        def connections():
            return sorted(Connection.objects.values_list("member_a__user__email", "member_b__user__email", "event_id"))

        with mock.patch.object(seed_demo.Command, "assign_expertise", lambda *args, **kwargs: None), \
                mock.patch.object(seed_demo.Command, "check_storyline", lambda *args, **kwargs: None):
            call_command("seed_demo", reset=True, stdout=StringIO())
        self.assertFalse(MemberExpertise.objects.exists())
        without_themes = connections()
        call_command("seed_demo", reset=True, stdout=StringIO())
        self.assertTrue(MemberExpertise.objects.exists())
        self.assertEqual(connections(), without_themes)

    def test_seeding_again_with_reset_recreates_the_same_themes(self):
        before = sorted(MemberExpertise.objects.values_list("member__user__email", "expertise__slug", "kind"))
        call_command("seed_demo", reset=True, stdout=StringIO())
        self.assertEqual(Expertise.objects.count(), 14)
        self.assertEqual(sorted(MemberExpertise.objects.values_list("member__user__email", "expertise__slug", "kind")), before)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SynergyDisplayTests(TestCase):
    """« Tes rencontres » shows the synergy as a discreet 🤝 line, on the home page (short) and on the event page."""

    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.camille = Member.objects.get(user__email="camille.rey@example.com")
        cls.lukas = Member.objects.get(user__email="lukas.imboden@example.com")
        cls.dinner = Event.objects.get(title="Dîner d'automne")

    def page(self, name, *args, member=None, language=None):
        self.client.force_login((member or self.camille).user)
        if language:
            self.addCleanup(translation.activate, settings.LANGUAGE_CODE)
            self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
        response = self.client.get(reverse(name, args=args))
        self.assertEqual(response.status_code, 200)
        return response, unescape(response.content.decode())

    def test_intros_for_gives_the_synergies_as_the_member_sees_them(self):
        camille_view = next(i for i in intros_for(self.camille, self.dinner) if i["other"] == self.lukas)
        self.assertEqual([s["text"] for s in camille_view["synergies"]], [
            "Tu cherches « Marché alémanique » : Lukas peut t'aider.",
            "Lukas cherche « Digital & IA » : c'est ton domaine.",
        ])
        self.assertEqual([s["topic"].slug for s in camille_view["synergies"]], ["marche-alemanique", "digital"])
        lukas_view = next(i for i in intros_for(self.lukas, self.dinner) if i["other"] == self.camille)
        self.assertEqual([s["text"] for s in lukas_view["synergies"]], [
            "Tu cherches « Digital & IA » : Camille peut t'aider.",
            "Camille cherche « Marché alémanique » : c'est ton domaine.",
        ])

    def test_an_introduction_without_synergy_has_an_empty_list(self):
        without = [i for i in intros_for(self.camille, self.dinner) if i["other"] != self.lukas]
        self.assertTrue(any(i["synergies"] == [] for i in without))

    def test_home_shows_only_the_first_synergy(self):
        response, html = self.page("club:home")
        self.assertIn("Tu cherches « Marché alémanique » : Lukas peut t'aider.", html)
        self.assertNotIn("Lukas cherche « Digital & IA »", html)  # short version: the first one only
        self.assertIn("🤝", html)
        assert_csp_clean(self, response)

    def test_event_page_shows_every_synergy_under_the_affinities(self):
        response, html = self.page("club:event_detail", self.dinner.pk)
        self.assertIn("Tu cherches « Marché alémanique » : Lukas peut t'aider.", html)
        self.assertIn("Lukas cherche « Digital & IA » : c'est ton domaine.", html)
        self.assertLess(html.index("Vous aimez tous les deux"), html.index("Tu cherches « Marché alémanique »"))
        self.assertLess(html.index("Tu cherches « Marché alémanique »"), html.index("💬"))
        assert_csp_clean(self, response)

    def test_the_other_side_sees_it_too(self):
        _response, html = self.page("club:event_detail", self.dinner.pk, member=self.lukas)
        self.assertIn("Tu cherches « Digital & IA » : Camille peut t'aider.", html)
        self.assertIn("Camille cherche « Marché alémanique » : c'est ton domaine.", html)

    def test_the_topic_is_named_in_the_language_of_the_page(self):
        _response, german = self.page("club:event_detail", self.dinner.pk, language="de")
        self.assertIn("Deutschschweizer Markt", german)
        self.assertIn("Digitalisierung & KI", german)
        _response, english = self.page("club:event_detail", self.dinner.pk, language="en")
        self.assertIn("Swiss German market", english)
        self.assertIn("Digital & AI", english)

    def test_staff_sees_the_synergies_as_chips_in_the_list_of_introductions(self):
        self.client.force_login(make_staff("chef@example.com"))
        response = self.client.get(reverse("club:staff_event", args=[self.dinner.pk]))
        html = unescape(response.content.decode())
        self.assertIn("🤝 💻 Digital & IA", html)
        self.assertIn("🤝 🇨🇭 Marché alémanique", html)
        assert_csp_clean(self, response)
