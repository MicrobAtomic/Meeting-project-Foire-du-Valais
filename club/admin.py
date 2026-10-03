import logging

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.db.models import Count, Q
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from club.models import (
    RSVP,
    Connection,
    Event,
    InvitationRequest,
    Match,
    Member,
    MemberTag,
    SeatAssignment,
    SeatingPlan,
    Substitute,
    Tag,
    new_qr_token,
)
from club.services import welcome
from club.services.auth_links import send_login_link
from club.services.events import generate_matches, generate_seating
from club.ui import RANK_STYLE

logger = logging.getLogger(__name__)
User = get_user_model()

admin.site.site_header = f"{settings.SITE_NAME} — administration"
admin.site.site_title = settings.SITE_NAME
admin.site.index_title = _("Gestion du Club")


class MemberTagInline(admin.TabularInline):
    model = MemberTag
    extra = 0
    autocomplete_fields = ["tag"]


class MemberAdminForm(forms.ModelForm):
    """Only there to give French labels to the read-only technical fields (they have no verbose name)."""

    class Meta:
        model = Member
        fields = "__all__"
        labels = {"qr_token": _("code du QR"), "referral_code": _("code de parrainage"), "created_at": _("créé le")}


@admin.register(Member)
class MemberAdmin(admin.ModelAdmin):
    form = MemberAdminForm
    list_display = [
        "display_name", "company", "sector", "member_since", "rank_display", "connections", "visible_in_directory", "is_active",
    ]
    list_filter = ["sector", "member_since", "is_founder", "speaks_de", "speaks_en", "visible_in_directory", "user__is_active"]
    list_select_related = ["user"]
    search_fields = ["first_name", "last_name", "company", "user__email"]
    readonly_fields = ["email", "qr_token", "referral_code", "created_at"]
    autocomplete_fields = ["user"]
    inlines = [MemberTagInline]
    actions = ["send_password_links", "send_login_links", "deactivate_members", "reactivate_members", "rotate_qr_token"]
    fieldsets = (
        (_("Identité"), {
            "description": _("Ce qui s'affiche en haut de la carte du membre et sur son badge."),
            "fields": (("first_name", "last_name"), ("company", "job_title")),
        }),
        (_("Carte et affinités"), {
            "description": _(
                "Le secteur et les langues servent à choisir les personnes à présenter. "
                "Ses affinités (j'adore, bof, je déteste) sont en bas de la page."
            ),
            "fields": ("sector", "region", ("speaks_fr", "speaks_de", "speaks_en"), "fun_fact", "talk_to_me_about"),
        }),
        (_("Coordonnées"), {
            "description": _("Visibles uniquement par les membres qu'il ou elle a rencontrés, jamais dans l'album."),
            "fields": ("email", "phone", "linkedin_url"),
        }),
        (_("Club"), {
            "description": _(
                "L'année d'entrée donne le rang de la carte. Pour un membre qui part, ne le supprime pas : "
                "utilise « Désactiver » dans la liste des membres (ses rencontres restent comptées)."
            ),
            "fields": ("member_since", "is_founder", "visible_in_directory", "onboarding_done"),
        }),
        (_("Technique"), {
            "classes": ("collapse",),
            "description": _(
                "Rien à modifier ici : tout est géré automatiquement. "
                "Pour remplacer le QR code d'un membre, utilise « Régénérer le QR code » dans la liste des membres."
            ),
            "fields": ("user", "qr_token", "referral_code", "created_at"),
        }),
    )

    @admin.display(description=_("nom complet"), ordering="last_name")
    def display_name(self, obj):
        return obj.full_name

    @admin.display(description=_("e-mail"))
    def email(self, obj):
        return obj.user.email if obj.user_id else None  # None: nothing to show yet on the "add" page

    @admin.display(description=_("rang"))
    def rank_display(self, obj):
        return RANK_STYLE[obj.rank][0]

    @admin.display(description=_("rencontres"))
    def connections(self, obj):
        return Connection.involving(obj).count()

    @admin.display(boolean=True, description=_("actif"), ordering="user__is_active")
    def is_active(self, obj):
        return obj.user.is_active

    @admin.action(description=_("Envoyer un lien de connexion"))
    def send_login_links(self, request, queryset):
        sent = 0
        for member in queryset.select_related("user"):
            if not member.user.is_active or not member.user.email:
                continue
            try:
                send_login_link(request, member)
                sent += 1
            except Exception as error:  # mail server down, bad SMTP settings…
                self.message_user(request, f"{member}: {error}", level=messages.ERROR)
        self.message_user(request, ngettext("%(count)s lien envoyé.", "%(count)s liens envoyés.", sent) % {"count": sent})

    @admin.action(description=_("Envoyer un lien pour choisir son mot de passe"), permissions=["change"])
    def send_password_links(self, request, queryset):
        sent = 0
        for member in queryset.select_related("user"):
            if not member.user.is_active or not member.user.email:
                continue
            try:
                welcome.send_password_email(request, member)
                sent += 1
            except Exception as error:  # mail server down, bad SMTP settings…
                self.message_user(request, f"{member}: {error}", level=messages.ERROR)
        self.message_user(request, ngettext("%(count)s lien envoyé.", "%(count)s liens envoyés.", sent) % {"count": sent})

    @admin.action(description=_("Désactiver (a quitté le Club)"), permissions=["change"])
    def deactivate_members(self, request, queryset):
        """The card leaves the album and the person can no longer log in; the meetings stay in the numbers."""
        if queryset.filter(user=request.user).exists():  # never lock yourself out of the administration
            self.message_user(request, _("Tu ne peux pas désactiver ton propre compte."), level=messages.WARNING)
        others = queryset.exclude(user=request.user)
        count = User.objects.filter(member__in=others, is_active=True).update(is_active=False)
        self.message_user(
            request,
            ngettext(
                "%(count)s membre désactivé : sa carte n'apparaît plus dans l'album.",
                "%(count)s membres désactivés : leurs cartes n'apparaissent plus dans l'album.",
                count,
            )
            % {"count": count},
        )

    @admin.action(description=_("Réactiver"), permissions=["change"])
    def reactivate_members(self, request, queryset):
        count = User.objects.filter(member__in=queryset, is_active=False).update(is_active=True)
        self.message_user(request, ngettext("%(count)s membre réactivé.", "%(count)s membres réactivés.", count) % {"count": count})

    @admin.action(description=_("Régénérer le QR code (l'ancien ne fonctionnera plus)"))
    def rotate_qr_token(self, request, queryset):
        for member in queryset:
            member.qr_token = new_qr_token()
            member.save(update_fields=["qr_token"])
        self.message_user(request, _("%(count)s QR code(s) régénéré(s).") % {"count": queryset.count()})


class RSVPInline(admin.TabularInline):
    model = RSVP
    extra = 0
    autocomplete_fields = ["member"]


@admin.register(Event)
class EventAdmin(admin.ModelAdmin):
    list_display = ["title", "kind", "starts_at", "location", "has_seating", "has_bingo", "attendees", "prepare_link"]
    list_filter = ["kind", "has_seating"]
    search_fields = ["title", "location"]
    date_hierarchy = "starts_at"
    inlines = [RSVPInline]
    actions = ["make_matches", "make_seating"]
    fieldsets = (
        (_("L'événement"), {
            "description": _("Titre, date et lieu : c'est ce que les membres voient dans la liste des événements."),
            "fields": ("title", "kind", "starts_at", "location", "description"),
        }),
        (_("Animations"), {
            "description": _(
                "Choisis les animations : tables tournantes pour un dîner assis, bingo des rencontres pour un apéro debout. "
                "Le reste se prépare depuis Tableau de bord → Préparer."
            ),
            "fields": ("has_seating", "has_bingo"),
        }),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            yes_count=Count("rsvps", filter=Q(rsvps__status=RSVP.Status.YES))
        )

    @admin.display(description=_("inscrits"), ordering="yes_count")
    def attendees(self, obj):
        return obj.yes_count

    @admin.display(description=_("préparation"))
    def prepare_link(self, obj):
        return format_html('<a href="{}">{}</a>', reverse("club:staff_event", args=[obj.pk]), _("Préparer"))

    @admin.action(description=_("Générer « Tes 3 rencontres »"))
    def make_matches(self, request, queryset):
        for event in queryset:
            count = generate_matches(event)
            self.message_user(request, _("%(event)s : %(count)s rencontres générées.") % {"event": event, "count": count})

    @admin.action(description=_("Générer le plan de tables (3 services, tables de 6)"))
    def make_seating(self, request, queryset):
        for event in queryset:
            if not event.has_seating:
                self.message_user(
                    request,
                    _("%(event)s : pas de repas assis, donc pas de plan de tables. Coche « repas assis » sur l'événement pour en faire un.")
                    % {"event": event},
                    level=messages.WARNING,
                )
                continue
            plan = generate_seating(event)
            self.message_user(
                request,
                _("%(event)s : %(new)s nouvelles paires, %(repeated)s répétition(s).")
                % {"event": event, "new": plan.new_pairs, "repeated": plan.repeated_pairs},
            )


@admin.register(Tag)
class TagAdmin(admin.ModelAdmin):
    list_display = ["emoji", "label_fr", "label_de", "label_en", "category", "order"]
    list_editable = ["order"]
    list_filter = ["category"]
    search_fields = ["slug", "label_fr", "label_de", "label_en"]


class ConnectionAdminForm(forms.ModelForm):
    class Meta:
        model = Connection
        fields = ["member_a", "member_b", "event", "source", "created_at"]

    def clean(self):
        cleaned = super().clean()
        first, second = cleaned.get("member_a"), cleaned.get("member_b")
        if first and second:
            if first.pk == second.pk:
                raise forms.ValidationError(_("Choisis deux membres différents."))
            if first.pk > second.pk:  # the database stores each pair once, smallest id first
                cleaned["member_a"], cleaned["member_b"] = second, first
        return cleaned


@admin.register(Connection)
class ConnectionAdmin(admin.ModelAdmin):
    form = ConnectionAdminForm
    list_display = ["member_a", "member_b", "event", "source", "created_at"]
    list_filter = ["source", "event"]
    search_fields = ["member_a__first_name", "member_a__last_name", "member_b__first_name", "member_b__last_name"]
    autocomplete_fields = ["member_a", "member_b"]


@admin.register(Match)
class MatchAdmin(admin.ModelAdmin):
    list_display = ["event", "member_a", "member_b", "score", "shared_likes", "shared_dislikes", "welcomes_newcomer"]
    list_filter = ["event", "welcomes_newcomer", "cross_sector"]
    search_fields = ["member_a__first_name", "member_a__last_name", "member_b__first_name", "member_b__last_name"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class SeatAssignmentInline(admin.TabularInline):
    model = SeatAssignment
    extra = 0
    can_delete = False
    readonly_fields = ["round_index", "table_number", "member"]

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(SeatingPlan)
class SeatingPlanAdmin(admin.ModelAdmin):
    list_display = ["event", "rounds", "table_size", "new_pairs", "repeated_pairs", "updated_at"]
    readonly_fields = ["event", "rounds", "table_size", "new_pairs", "repeated_pairs", "updated_at"]
    inlines = [SeatAssignmentInline]

    def has_add_permission(self, request):
        return False


@admin.register(InvitationRequest)
class InvitationRequestAdmin(admin.ModelAdmin):
    list_display = ["candidate", "company", "job_title", "email", "referred_by", "language", "status", "account", "created_at"]
    list_editable = ["status"]
    list_filter = ["status", "language"]
    list_select_related = ["referred_by", "member"]
    search_fields = ["first_name", "last_name", "company", "email"]
    autocomplete_fields = ["referred_by"]
    readonly_fields = ["member", "welcome_sent_at", "created_at"]
    actions = ["accept_requests", "resend_welcome_emails"]
    fieldsets = (
        (_("Candidat·e"), {
            "description": _("Ce que la personne a rempli sur le site. Tu peux corriger une faute de frappe avant d'accepter."),
            "fields": (("first_name", "last_name"), "email", ("company", "job_title"), "language", "referred_by", "message"),
        }),
        (_("Suivi"), {
            "description": _(
                "Nouvelle, puis Contactée quand tu as répondu, puis Acceptée ou Refusée. "
                "Rien n'est envoyé à la personne tant que tu ne passes pas le statut à « Acceptée »."
            ),
            "fields": ("status", "member", "welcome_sent_at", "created_at"),
        }),
    )

    @admin.display(description=_("nom complet"), ordering="last_name")
    def candidate(self, obj):
        return f"{obj.first_name} {obj.last_name}"

    @admin.display(description=InvitationRequest._meta.get_field("member").verbose_name, ordering="member")
    def account(self, obj):
        if obj.member_id is None:
            return self.get_empty_value_display()
        return format_html('<a href="{}">{}</a>', reverse("admin:club_member_change", args=[obj.member_id]), obj.member)

    def save_model(self, request, obj, form, change):
        """Passing the status to « Acceptée » (in the form or straight from the list) creates the account."""
        super().save_model(request, obj, form, change)
        if obj.status == InvitationRequest.Status.ACCEPTED and "status" in form.changed_data and not obj.member_id:
            self.accept_and_report(request, obj)

    def accept_and_report(self, request, invitation):
        """Accept one request and tell the team what happened: all done, or the mail problem and what to do next."""
        name = f"{invitation.first_name} {invitation.last_name}"
        try:
            welcome.accept(request, invitation)
        except Exception as error:  # mail server down, bad SMTP settings…
            if not InvitationRequest.objects.filter(pk=invitation.pk, member__isnull=False).exists():
                raise  # the account itself was not created: that is not a mail problem
            logger.exception("Welcome e-mail not sent for invitation request %s", invitation.pk)
            self.message_user(
                request,
                _(
                    "Compte créé pour %(name)s, mais l'e-mail de bienvenue n'est pas parti (%(error)s). "
                    "Une fois le problème réglé, utilise l'action « Renvoyer l'e-mail de bienvenue »."
                )
                % {"name": name, "error": error},
                level=messages.ERROR,
            )
        else:
            self.message_user(
                request,
                _("Compte créé pour %(name)s : l'e-mail de bienvenue est parti.") % {"name": name},
                level=messages.SUCCESS,
            )

    @admin.action(description=_("✅ Accepter : créer le compte et envoyer l'e-mail de bienvenue"), permissions=["change"])
    def accept_requests(self, request, queryset):
        for invitation in queryset.select_related("referred_by", "member"):
            if invitation.member_id:
                self.message_user(
                    request,
                    _("%(name)s a déjà un compte : rien à faire.") % {"name": f"{invitation.first_name} {invitation.last_name}"},
                    level=messages.WARNING,
                )
            else:
                self.accept_and_report(request, invitation)

    @admin.action(description=_("Renvoyer l'e-mail de bienvenue"), permissions=["change"])
    def resend_welcome_emails(self, request, queryset):
        sent = 0
        for invitation in queryset.select_related("referred_by", "member__user"):
            name = f"{invitation.first_name} {invitation.last_name}"
            if invitation.member_id is None:
                self.message_user(
                    request,
                    _("%(name)s n'a pas encore de compte : passe d'abord la demande à « Acceptée ».") % {"name": name},
                    level=messages.WARNING,
                )
                continue
            if not invitation.member.user.is_active:
                continue
            try:
                welcome.resend(request, invitation)
                sent += 1
            except Exception as error:  # mail server down, bad SMTP settings…
                self.message_user(request, f"{name}: {error}", level=messages.ERROR)
        self.message_user(
            request,
            ngettext("%(count)s e-mail de bienvenue envoyé.", "%(count)s e-mails de bienvenue envoyés.", sent) % {"count": sent},
        )


@admin.register(Substitute)
class SubstituteAdmin(admin.ModelAdmin):
    list_display = ["display_name", "company", "member", "event", "email", "created"]
    list_filter = ["event"]
    list_select_related = ["member", "event"]
    search_fields = ["first_name", "last_name", "company", "email", "member__first_name", "member__last_name"]
    autocomplete_fields = ["member", "event"]

    @admin.display(description=_("nom complet"), ordering="last_name")
    def display_name(self, obj):
        return obj.full_name

    @admin.display(description=_("créé le"), ordering="created_at")
    def created(self, obj):
        return obj.created_at
