"""Accepting an invitation request: create the account, then e-mail the new member a link to choose a password.

The link is Django's own password-reset token (signed, tied to the current password hash, valid
PASSWORD_RESET_TIMEOUT seconds): it stops working as soon as the password is chosen."""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.utils.translation import gettext as _

from club.models import InvitationRequest, Member, Sector
from club.services.auth_links import email_language

User = get_user_model()


def link_days() -> int:
    """How many days the password link stays valid (at least 1, for the sentence 'valable N jours')."""
    return max(1, settings.PASSWORD_RESET_TIMEOUT // 86400)


def password_link(request, user) -> str:
    """Absolute URL of the 'choose your password' page for this user."""
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    return request.build_absolute_uri(reverse("password_set", kwargs={"uidb64": uid, "token": token}))


def languages_spoken(code) -> dict:
    """The language flags of someone who wrote to us in `code`: French unless they chose German or English."""
    return {"speaks_fr": code not in ("de", "en"), "speaks_de": code == "de", "speaks_en": code == "en"}


def sponsor_of(invitation):
    """The member whose personal link brought the candidate. Named in the welcome e-mail (with the offer) only when
    the account was created for this request: someone who was already a member has no 'first membership' to discount."""
    member = invitation.member
    if member is None or invitation.referred_by_id is None or member.created_at < invitation.created_at:
        return None
    return invitation.referred_by


def member_for(invitation) -> Member:
    """The member behind this request: the existing profile when the e-mail address is already known (case does not
    matter, nothing is duplicated, a former member who comes back is reactivated), otherwise a brand-new account
    (unusable password: the person chooses theirs from the welcome e-mail) with a card to complete."""
    email = invitation.email.strip().lower()
    user = User.objects.filter(Q(email__iexact=email) | Q(username__iexact=email)).first()
    if user is None:
        user = User(username=email, email=email, first_name=invitation.first_name, last_name=invitation.last_name)
        user.set_unusable_password()
        user.save()
    elif not user.is_active or not user.email:
        user.is_active = True
        user.email = user.email or email
        user.save(update_fields=["is_active", "email"])
    member = Member.objects.filter(user=user).first()
    if member is None:
        member = Member.objects.create(
            user=user,
            first_name=invitation.first_name,
            last_name=invitation.last_name,
            company=invitation.company,
            job_title=invitation.job_title,
            sector=Sector.OTHER,  # "Autre secteur" until the member picks theirs
            member_since=timezone.localdate().year,
            **languages_spoken(invitation.language),
        )
    return member


def accept(request, invitation) -> Member:
    """Accept an invitation request: account, link to the request, status « Acceptée », then the welcome e-mail.

    Safe to call twice: a request that already has its account changes nothing and sends nothing. The account is
    created in one transaction; if the e-mail cannot be sent (mail server down…), the account stays created and the
    error is raised to the caller, who shows it (the 'resend' action sends the e-mail again)."""
    if invitation.member_id:
        if invitation.status != InvitationRequest.Status.ACCEPTED:
            invitation.status = InvitationRequest.Status.ACCEPTED
            invitation.save(update_fields=["status"])
        return invitation.member
    with transaction.atomic():
        member = member_for(invitation)
        invitation.member = member
        invitation.status = InvitationRequest.Status.ACCEPTED
        invitation.save(update_fields=["member", "status"])
    send_welcome_email(request, member, invitation.language, sponsor=sponsor_of(invitation))
    invitation.welcome_sent_at = timezone.now()
    invitation.save(update_fields=["welcome_sent_at"])
    return member


def resend(request, invitation) -> None:
    """Send the welcome e-mail again (a fresh link) to the member created from this request."""
    send_welcome_email(request, invitation.member, invitation.language, sponsor=sponsor_of(invitation))
    invitation.welcome_sent_at = timezone.now()
    invitation.save(update_fields=["welcome_sent_at"])


def send_welcome_email(request, member, language, sponsor=None) -> None:
    """The e-mail of an accepted request, written in `language`: the link to choose a password, then the 2 minutes
    that complete the card. With a `sponsor`, it also states the offer for a sponsored first membership."""
    link = password_link(request, member.user)
    with translation.override(language):
        subject = _("Bienvenue au Club des Affaires")
        paragraphs = [
            _("Salut %(name)s,") % {"name": member.first_name},
            _("Ta demande est acceptée : bienvenue au Club des Affaires !"),
            _("Pour commencer, choisis ton mot de passe (le lien est valable %(days)s jours) :") % {"days": link_days()},
            link,
            _(
                "Ensuite, prends 2 minutes pour compléter ta carte (ton secteur, tes affinités) : "
                "on pourra te présenter les bonnes personnes dès la prochaine soirée."
            ),
        ]
        if sponsor is not None:
            paragraphs.append(
                _("%(sponsor)s t'a parrainé·e : ta première cotisation est de %(price)s CHF au lieu de %(full)s CHF.")
                % {
                    "sponsor": sponsor.full_name,
                    "price": settings.REFERRAL_NEW_MEMBER_PRICE,
                    "full": settings.MEMBERSHIP_PRICE,
                }
            )
        paragraphs.append(_("À très vite !\nL'équipe du Club"))
    send_mail(subject, "\n\n".join(paragraphs), None, [member.user.email])


def send_password_email(request, member) -> None:
    """A short e-mail with the link to choose a password, for a member who never made one or forgot it."""
    link = password_link(request, member.user)
    with translation.override(email_language(member)):
        subject = _("Choisis ton mot de passe")
        paragraphs = [
            _("Salut %(name)s,") % {"name": member.first_name},
            _("Voici ton lien pour choisir ton mot de passe :"),
            link,
            _("Il est valable %(days)s jours et ne sert qu'une fois. Si tu n'as rien demandé, ignore simplement ce message.")
            % {"days": link_days()},
            _("À bientôt !\nL'équipe du Club"),
        ]
    send_mail(subject, "\n\n".join(paragraphs), None, [member.user.email])
