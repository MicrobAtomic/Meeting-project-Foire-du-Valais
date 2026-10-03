"""A member who cannot come to an event sends someone in their place, usually a colleague.

The substitute is not a member: no account, no QR code, no suggested introductions. They only get an e-mail with
everything they need, and a badge that waits at the reception desk. E-mails are written in the active language,
which is the language of the member who fills in the form."""

import logging

from django.core.mail import send_mail
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from club.models import RSVP, Substitute
from club.templatetags.club_ui import datetime_long

logger = logging.getLogger(__name__)

FIELDS = ("first_name", "last_name", "email", "company", "job_title")


def designate(request, event, member, data):
    """Create or update the substitute of `member` for `event`, mark the member as not coming, e-mail the substitute.

    `data` holds the cleaned form fields. Saving again sends the e-mail again, so a member can resend it when it got
    lost; if the e-mail address changed, the previous address is told that the substitution is cancelled.
    Returns (substitute, emailed): `emailed` is False when the mail server failed, so the page can say so."""
    with transaction.atomic():
        previous = Substitute.objects.filter(event=event, member=member).first()
        substitute, _created = Substitute.objects.update_or_create(
            event=event, member=member, defaults={name: data.get(name, "") for name in FIELDS}
        )
        RSVP.objects.update_or_create(event=event, member=member, defaults={"status": RSVP.Status.NO})
    if previous and previous.email.lower() != substitute.email.lower():
        _notify(previous.email, cancellation_email(event, member, previous))
    return substitute, _notify(substitute.email, invitation_email(request, event, member, substitute))


def cancel(request, event, member):
    """Remove the substitute of `member` for `event` and tell them. Returns the removed Substitute, or None.
    The member's own answer is left alone: cancelling a substitution does not make them come."""
    substitute = Substitute.objects.filter(event=event, member=member).first()
    if substitute is None:
        return None
    substitute.delete()
    _notify(substitute.email, cancellation_email(event, member, substitute))
    return substitute


def invitation_email(request, event, member, substitute):
    """(subject, body) for the substitute, in the active language. The link leads to the sponsored invitation request."""
    join_link = request.build_absolute_uri(reverse("club:join")) + "?ref=" + member.referral_code
    paragraphs = [
        _("Bonjour %(name)s,") % {"name": substitute.first_name},
        _("%(member)s (%(company)s) ne pourra pas venir à « %(event)s » et te propose de venir à sa place.")
        % {"member": member.full_name, "company": member.company, "event": event.title},
        f"📅 {_when(event)}\n📍 {event.location}",
    ]
    if event.description.strip():
        paragraphs.append(event.description.strip())
    paragraphs += [
        _("Ton badge t'attendra à l'accueil : présente-toi de la part de %(name)s.") % {"name": member.first_name},
        " ".join(
            [
                _("Le Club des Affaires de la Foire du Valais réunit des dirigeantes et dirigeants quelques fois par an, dans la bonne humeur."),
                _("Ici, on se connaît avant, on se mélange pendant, on se retrouve après."),
            ]
        ),
        _("Envie d'en savoir plus sur le Club ?") + "\n" + join_link,
        _("À bientôt !\nL'équipe du Club"),
    ]
    subject = _("%(member)s te propose sa place à « %(event)s »") % {"member": member.full_name, "event": event.title}
    return _one_line(subject), "\n\n".join(paragraphs)


def cancellation_email(event, member, substitute):
    """(subject, body): a short note telling the substitute that they are not expected any more."""
    paragraphs = [
        _("Bonjour %(name)s,") % {"name": substitute.first_name},
        _(
            "Petit changement : le remplacement prévu par %(member)s pour « %(event)s » (%(when)s) est annulé. "
            "Tu n'as rien à faire de ton côté, et ton badge ne sera pas préparé."
        )
        % {"member": member.full_name, "event": event.title, "when": _when(event)},
        _("Merci pour ta disponibilité, et à une prochaine fois !\nL'équipe du Club"),
    ]
    subject = _("Remplacement annulé : « %(event)s »") % {"event": event.title}
    return _one_line(subject), "\n\n".join(paragraphs)


def _when(event):
    """'jeudi 15 octobre 2026, 19:00': in the language of the e-mail, in Swiss time."""
    return datetime_long(timezone.localtime(event.starts_at))


def _one_line(subject):
    return " ".join(subject.split())  # a name or a title with a line break must not break the header


def _notify(address, email):
    subject, body = email
    try:
        send_mail(subject, body, None, [address])
    except Exception:  # a failing mail server must not undo, nor hide, what the member has just saved
        logger.exception("Could not send a substitute e-mail")
        return False
    return True
