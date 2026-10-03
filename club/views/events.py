from django.contrib import messages
from django.db.models import Count, Q
from django.forms.models import model_to_dict
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from club.decorators import member_required
from club.forms import SubstituteForm
from club.models import RSVP, Event, Substitute
from club.services.calendar import event_ics
from club.services.events import attendees
from club.services.federation import collected_ids
from club.services.intros import intros_for, seats_for
from club.services.substitutes import cancel, designate


def visible_intros(member, event):
    """'Tes rencontres' without the people who chose to hide their card (they cannot be introduced)."""
    return [intro for intro in intros_for(member, event) if intro["other"].visible_in_directory]


@member_required
def event_list(request):
    now = timezone.now()
    events = Event.objects.annotate(yes_count=Count("rsvps", filter=Q(rsvps__status=RSVP.Status.YES)))
    answers = dict(RSVP.objects.filter(member=request.member).values_list("event_id", "status"))
    context = {
        "upcoming": [(e, answers.get(e.pk)) for e in events.filter(starts_at__gte=now).order_by("starts_at")],
        "past": [(e, answers.get(e.pk)) for e in events.filter(starts_at__lt=now).order_by("-starts_at")],
    }
    return render(request, "club/event_list.html", context)


@member_required
def event_detail(request, pk):
    me = request.member
    event = get_object_or_404(Event, pk=pk)
    answer = RSVP.objects.filter(event=event, member=me).values_list("status", flat=True).first()
    registered = answer == RSVP.Status.YES
    collected = collected_ids(me)
    coming = (
        attendees(event)
        .filter(Q(visible_in_directory=True) | Q(pk__in=collected) | Q(pk=me.pk))
        .select_related("user")
        .prefetch_related("tag_links__tag")
    )
    intros = visible_intros(me, event) if registered else []
    context = {
        "event": event,
        "my_status": answer,
        "substitute": Substitute.objects.filter(event=event, member=me).first(),
        "registered": registered,
        "attendee_count": attendees(event).count(),
        # (member, collected?) — None hides the footer on my own card
        "attendees": [(m, None if m.pk == me.pk else m.pk in collected) for m in coming],
        "intros": intros,
        "show_intros": registered and (not event.is_past or bool(intros)),
        "seats": seats_for(me, event) if registered else [],
    }
    return render(request, "club/event_detail.html", context)


@member_required
@require_POST
def event_rsvp(request, pk):
    event = get_object_or_404(Event, pk=pk)
    status = request.POST.get("status")
    if status not in RSVP.Status.values:
        return HttpResponseBadRequest("Invalid status")
    if event.is_past:
        messages.error(request, _("Cet événement est déjà passé."))
        return redirect("club:event_detail", pk=event.pk)
    RSVP.objects.update_or_create(event=event, member=request.member, defaults={"status": status})
    if status == RSVP.Status.YES:
        messages.success(request, _("C'est noté, à bientôt ! 🥂"))
        removed = cancel(request, event, request.member)  # coming in person: nobody needs to take my place any more
        if removed:
            messages.info(request, _("Ton remplacement est annulé : on prévient %(name)s.") % {"name": removed.full_name})
    else:
        messages.info(request, _("C'est noté. On pensera à toi !"))
    return redirect("club:event_detail", pk=event.pk)


@member_required
@require_http_methods(["GET", "POST"])
def event_substitute(request, pk):
    """'Me faire remplacer': send someone in my place. Always MY substitute (request.member), never an id from the request."""
    me = request.member
    event = get_object_or_404(Event, pk=pk)
    if event.is_past:
        messages.error(request, _("Cet événement est déjà passé."))
        return redirect("club:event_detail", pk=event.pk)
    substitute = Substitute.objects.filter(event=event, member=me).first()
    if substitute:
        form = SubstituteForm(initial=model_to_dict(substitute, fields=SubstituteForm.Meta.fields))
    else:
        form = SubstituteForm(initial={"company": me.company})  # most of the time a colleague
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "cancel":
            removed = cancel(request, event, me)
            if removed:
                messages.info(request, _("Ton remplacement est annulé : on prévient %(name)s.") % {"name": removed.full_name})
            return redirect("club:event_detail", pk=event.pk)
        if action != "save":
            return HttpResponseBadRequest("Unknown action")
        form = SubstituteForm(request.POST)
        if form.is_valid():
            substitute, emailed = designate(request, event, me, form.cleaned_data)
            if emailed:
                message = _("C'est noté : %(name)s te représentera, et un e-mail avec toutes les infos vient de partir.")
                messages.success(request, message % {"name": substitute.full_name})
            else:
                message = _("C'est noté : %(name)s te représentera, mais l'e-mail n'a pas pu partir. Préviens cette personne directement.")
                messages.warning(request, message % {"name": substitute.full_name})
            return redirect("club:event_detail", pk=event.pk)
    return render(request, "club/event_substitute.html", {"event": event, "substitute": substitute, "form": form})


@member_required
@require_GET
def event_calendar(request, pk):
    """'Ajouter à mon agenda': the event as an .ics file that Apple, Google and Outlook calendars open. Read-only."""
    event = get_object_or_404(Event, pk=pk)
    ics = event_ics(
        event,
        event_url=request.build_absolute_uri(reverse("club:event_detail", args=[event.pk])),
        substitute_url=request.build_absolute_uri(reverse("club:event_substitute", args=[event.pk])),
    )
    response = HttpResponse(ics, content_type="text/calendar; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{slugify(event.title) or "evenement"}.ics"'
    return response
