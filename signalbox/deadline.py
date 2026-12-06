"""Turn deadline phrases ("by Friday", "6pm today", "tomorrow", "EOD") into real datetimes.

Everything is resolved relative to when the message was *sent*, in your local timezone (or the
`tz` you pass), because "6pm today" in a message from Monday means Monday 6pm, not today.

Defaults, chosen to match how people use these words:
  * EOD / end of day / COB / "today"   -> 17:00 that day (23:59 if the message was sent after 17:00)
  * tonight / midnight                  -> 23:59 that day
  * tomorrow, a weekday name            -> 17:00 on that day ("Friday" sent on a Friday = that day)
  * "next Friday"                       -> the next Friday that isn't today
  * end of week / EOW                   -> Friday 17:00
  * next week                           -> Monday 09:00 of next week
  * a bare time ("by 6pm", "11pm")      -> that time today, or tomorrow if it had already passed
  * asap / urgent / immediately         -> no date, but marked urgent
When a message has several deadlines, the earliest one wins.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, tzinfo

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_DAY = (r"today|tonight|tomorrow|tmrw|eod|cob|end of (?:the )?day|close of business|end of (?:the )?week|eow|"
        r"next week|(?:this |next )?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)")
_TIME = r"\d{1,2}(?::\d{2})?\s*(?:am|pm)\b|\d{1,2}:\d{2}|noon|midday|midnight"
_PHRASE = re.compile(
    rf"\b(?:(?P<day>{_DAY})(?:,?\s*(?:at|@|by|before)?\s*(?P<day_time>{_TIME}))?"
    rf"|(?P<time>{_TIME})(?:\s*(?:on\s+)?(?P<time_day>{_DAY}))?)\b", re.I)
_URGENT = re.compile(r"\b(asap|urgent(?:ly)?|immediately|right away)\b", re.I)

END_OF_DAY = time(17, 0)
LATE = time(23, 59)


@dataclass
class Deadline:
    due: datetime | None          # timezone-aware, or None if there was no date to resolve
    urgent: bool = False          # "asap", "urgent", ...
    phrase: str = ""              # the text the due date came from


def _parse_time(raw: str) -> time:
    raw = raw.strip().lower()
    if raw in ("noon", "midday"):
        return time(12, 0)
    if raw == "midnight":
        return LATE
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", raw)
    hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ampm:
        if not 1 <= hour <= 12:
            raise ValueError(raw)
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    if hour > 23 or minute > 59:
        raise ValueError(raw)
    return time(hour, minute)


def _resolve(day: str | None, at: time | None, sent: datetime) -> datetime:
    """`sent` is already in the target timezone."""
    d = (day or "").lower().strip()
    base = sent.date()
    if not d:                                         # bare time: next time it comes round
        due = datetime.combine(base, at, sent.tzinfo)
        return due if due > sent else due + timedelta(days=1)
    default = END_OF_DAY
    if d in ("tonight",):
        default = LATE
    elif d in ("tomorrow", "tmrw"):
        base += timedelta(days=1)
    elif d in ("end of week", "end of the week", "eow"):
        base += timedelta(days=(4 - base.weekday()) % 7)
    elif d == "next week":
        base += timedelta(days=7 - base.weekday())
        default = time(9, 0)
    elif d.split()[-1] in WEEKDAYS:
        offset = (WEEKDAYS.index(d.split()[-1]) - base.weekday()) % 7
        if d.startswith("next ") and offset == 0:
            offset = 7
        base += timedelta(days=offset)
    due = datetime.combine(base, at or default, sent.tzinfo)
    if at is None and due < sent:                     # "today" / "EOD" sent after 5pm: end of that day
        due = datetime.combine(base, LATE, sent.tzinfo)
    return due


def parse_deadline(text: str, sent: datetime, tz: tzinfo | None = None) -> Deadline:
    """The earliest deadline in `text`, resolved relative to `sent` (local time unless `tz` is given)."""
    sent = sent.astimezone(tz) if tz else sent.astimezone()
    best: tuple[datetime, str] | None = None
    for m in _PHRASE.finditer(text or ""):
        day = m.group("day") or m.group("time_day")
        raw_time = m.group("day_time") or m.group("time")
        try:
            at = _parse_time(raw_time) if raw_time else None
        except ValueError:
            continue
        due = _resolve(day, at, sent)
        if best is None or due < best[0]:
            best = (due, m.group(0).strip())
    urgent = bool(_URGENT.search(text or ""))
    return Deadline(best[0], urgent, best[1]) if best else Deadline(None, urgent)


def due_label(due: datetime | None, now: datetime, urgent: bool = False) -> str:
    """'overdue', 'due in 45m', 'due in 3h', 'due in 4d', 'urgent', or '' when there's nothing to say."""
    if due is None:
        return "urgent" if urgent else ""
    seconds = (due - now).total_seconds()
    if seconds < 0:
        return "overdue"
    if seconds < 3600:
        return f"due in {max(1, int(seconds // 60))}m"
    if seconds < 48 * 3600:
        return f"due in {int(seconds // 3600)}h"
    return f"due in {int(seconds // 86400)}d"


def due_soon(results, now: datetime, hours: float = 48, overdue_days: float = 7) -> list:
    """Triage results that still want something from you and are due within `hours` (or overdue by
    at most `overdue_days`; older ones are almost certainly stale), soonest first."""
    start, end = now - timedelta(days=overdue_days), now + timedelta(hours=hours)
    hits = [t for t in results if t.due is not None and not t.replied
            and t.tier in ("needs_you", "worth_a_look") and start <= t.due <= end]
    return sorted(hits, key=lambda t: t.due)
