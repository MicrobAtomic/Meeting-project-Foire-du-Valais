"""'Ajouter à mon agenda': one event as an iCalendar file (RFC 5545), written by hand: no dependency for 20 lines."""

import re
from datetime import timedelta
from datetime import timezone as dt_timezone

from django.utils import timezone
from django.utils.translation import gettext as _

EVENT_DURATION = timedelta(hours=3)  # events have no end time in the database
LINE_LIMIT = 75  # octets per line, line break excluded
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")  # not allowed in iCalendar text (tab and newline are)


def escape_text(value) -> str:
    """Escape a TEXT value: backslash, semicolon, comma and line breaks (as the two characters backslash + n)."""
    text = _CONTROL_CHARACTERS.sub("", str(value).replace("\r\n", "\n").replace("\r", "\n"))
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def fold(line: str) -> list[str]:
    """Cut a content line into physical lines of at most 75 octets, never in the middle of a UTF-8 character.
    Every line after the first starts with one space, which counts in the 75 and is removed when the file is read."""
    lines, current, size = [], "", 0
    for character in line:
        width = len(character.encode("utf-8"))
        if size + width > LINE_LIMIT:
            lines.append(current)
            current, size = " ", 1
        current += character
        size += width
    lines.append(current)
    return lines


def utc_stamp(moment) -> str:
    return moment.astimezone(dt_timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def event_ics(event, event_url, substitute_url=None) -> str:
    """The .ics file of `event`: title, place, start and end (UTC), link to its page and, when
    `substitute_url` is given, a hint for those who cannot come. Texts are in the active language."""
    description = "\n\n".join(
        part
        for part in (
            event.localized_description.strip(),
            event_url,
            substitute_url and _("Empêché·e ? Fais-toi remplacer : %(url)s") % {"url": substitute_url},
        )
        if part
    )
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Club des Affaires//Foire du Valais//FR",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:event-{event.pk}@club-des-affaires",
        f"DTSTAMP:{utc_stamp(timezone.now())}",
        f"DTSTART:{utc_stamp(event.starts_at)}",
        f"DTEND:{utc_stamp(event.starts_at + EVENT_DURATION)}",
        f"SUMMARY:{escape_text(event.localized_title)}",
        f"LOCATION:{escape_text(event.localized_location)}",
        f"URL:{event_url}",
        f"DESCRIPTION:{escape_text(description)}",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "".join(f"{physical}\r\n" for line in lines for physical in fold(line))
