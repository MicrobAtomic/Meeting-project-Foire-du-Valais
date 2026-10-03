import logging
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.views import PasswordResetConfirmView
from django.core.cache import cache
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.utils import timezone, translation
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods
from sesame.views import LoginView as SesameLoginView

from club.forms import InvitationRequestForm, MagicLinkRequestForm, WelcomeSetPasswordForm
from club.models import InvitationRequest, Member
from club.services.auth_links import send_login_link

logger = logging.getLogger(__name__)


@login_not_required
def landing(request):
    """Public showcase: only aggregate numbers, never a name."""
    members = Member.objects.filter(user__is_active=True)
    context = {
        "member_count": members.count(),
        "sector_count": members.values("sector").distinct().count(),
    }
    return render(request, "public/landing.html", context)


def referrer_from(request):
    """The member whose personal link (?ref=CODE) was used. An unknown code is silently ignored."""
    code = request.GET.get("ref", "").strip().upper()
    if not code:
        return None
    return Member.objects.filter(referral_code=code, user__is_active=True).first()


@login_not_required
@require_http_methods(["GET", "POST"])
def join(request):
    """Public 'Demander une invitation' mini-form (no account needed, nothing about members is shown)."""
    referrer = referrer_from(request)
    if request.method == "POST":
        form = InvitationRequestForm(request.POST)
        if form.is_valid():
            recent = InvitationRequest.objects.filter(
                email__iexact=form.cleaned_data["email"], created_at__gte=timezone.now() - timedelta(hours=24)
            )
            # Bots (honeypot) and double submissions get the same "thank you": nothing is stored, nothing is revealed.
            if not form.is_bot and not recent.exists():
                invitation = form.save(commit=False)
                invitation.referred_by = referrer
                language = (translation.get_language() or "")[:2]  # the language we will answer in
                if language in dict(settings.LANGUAGES):
                    invitation.language = language
                invitation.save()
            return redirect("club:join_thanks")
    else:
        form = InvitationRequestForm()
    return render(request, "public/join.html", {"form": form, "referrer": referrer})


@login_not_required
def join_thanks(request):
    return render(request, "public/join_thanks.html")


class MagicLoginView(SesameLoginView):
    """The page an e-mailed link opens. Same behaviour as django-sesame (log in, then redirect), but an expired or
    already used link gets a friendly page (still a 403) instead of the bare 'forbidden' one."""

    def login_failed(self):
        return render(self.request, "registration/magic_link_expired.html", status=403)


@login_not_required
@require_http_methods(["GET", "POST"])
def magic_link_request(request):
    """'Recevoir un lien de connexion par e-mail'. The answer is the same whether or not the address is a member's,
    so nobody can use this page to find out who is in the Club."""
    if request.method == "POST":
        form = MagicLinkRequestForm(request.POST)
        if form.is_valid():
            email = form.cleaned_data["email"]
            member = Member.objects.select_related("user").filter(user__email__iexact=email, user__is_active=True).first()
            # one e-mail per address and minute: this page cannot be used to flood someone's mailbox
            if member and cache.add(f"magic-link:{email}", True, timeout=60):
                try:
                    send_login_link(request, member)
                except Exception:  # a failing mail server must not reveal that the address exists
                    logger.exception("Could not send the login link")
            messages.info(request, _("Si cette adresse est connue, un lien vient d'être envoyé."))
            return redirect("club:magic_link_request")
    else:
        form = MagicLinkRequestForm()
    return render(request, "public/magic_link_request.html", {"form": form})


class WelcomePasswordView(PasswordResetConfirmView):
    """The page the welcome e-mail opens: the new member chooses a password, is logged in and lands on their card.
    Django checks the signed link; an invalid or already used one shows the same page, with a way out."""

    form_class = WelcomeSetPasswordForm
    template_name = "registration/password_set.html"
    post_reset_login = True
    post_reset_login_backend = "django.contrib.auth.backends.ModelBackend"
    success_url = reverse_lazy("club:profile_edit")

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, _("Bienvenue au Club ! Vérifie ta carte : c'est elle que les autres membres verront."))
        return response
