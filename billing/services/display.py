"""How a payer-facing date is printed.

Small on purpose, and it exists because this repo had FOUR spellings of one date. Two of
them were byte-identical copies (``portal._fmt`` and ``payment_methods._fmt``); the other
two were the same unpadded format reached two different ways -- ``notify.day``, which
probed at runtime for glibc's ``%-d`` and fell back to ``"%d %b %Y".lstrip("0")`` on
Windows, and ``modules._fmt_day_month_year``, which just took the day as an int and let
strftime handle only the parts every platform agrees about.

What survives is ONE function per thing actually shown, and the difference between them is
a real typographic decision rather than an accident:

* :func:`day_padded` -- ``15 Aug 2026``. Tables. The payer portal's grid and the saved-card
  list set dates in a column, where a ragged left edge reads badly.
* :func:`day` -- ``5 Aug 2026``. Prose. Billing emails and the settings page, where nobody
  writes a zero in front of a date.
* :func:`day_month` -- ``5 Aug``. The same prose rule where the year is already obvious
  from context, as on a period that starts and ends inside one.

None of them uses ``%-d``: it is glibc-only and Windows strftime rejects it outright, and
these run under Task Scheduler on a Windows host. Formatting the day as an int sidesteps
the platform question entirely.

Every one answers ``None`` for a missing date rather than an empty string, so a caller can
tell "no date" from "a date that formatted to nothing".

WHICH day an instant falls on is a calendar's question. Outside any company it is UTC's. Inside
:func:`dated_in` - one company's page, the module settings page model - it is that company's
own zone (the owner's rule, 2026-11-04: a company's dates follow its country's zone; the
user, 2026-12-11, for the page). The payer screens span companies in different zones, so
they stay in UTC. A ``date`` has no clock and is printed as it is.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

_zone: ContextVar = ContextVar("display_zone", default=None)


@contextmanager
def dated_in(zone):
    """Print every date inside on ``zone``'s calendar (a tzinfo); UTC again after."""
    token = _zone.set(zone)
    try:
        yield
    finally:
        _zone.reset(token)


def local(moment):
    """``moment`` on the calendar dates are printed in: the :func:`dated_in` zone, else as
    it is. A naive instant is UTC, which is how the engine stores every one."""
    zone = _zone.get()
    if zone is None or not isinstance(moment, datetime):
        return moment
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(zone)


def day_padded(moment) -> str | None:
    """``15 Aug 2026`` -- zero-padded day, for dates set in a column."""
    return local(moment).strftime("%d %b %Y") if moment else None


def day(moment) -> str | None:
    """``5 Aug 2026`` -- unpadded day, for dates set in prose."""
    if not moment:
        return None
    moment = local(moment)
    return f"{moment.day} {moment:%b %Y}"


def day_month(moment) -> str | None:
    """``5 Aug`` -- unpadded, no year, where the year is already established."""
    if not moment:
        return None
    moment = local(moment)
    return f"{moment.day} {moment:%b}"
