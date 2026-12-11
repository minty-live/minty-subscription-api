"""A company's screen is dated on the company's calendar (the user, 2026-12-11).

The owner's rule (2026-11-04) is that a company's dates follow ITS time zone - the one its
country gives it - never the browser's. Emails already did (``notify.entity_zone``); the module
settings page printed UTC, so a trial ending 20:00 UTC on 25 Dec read "25 Dec" on a page while
the company's Hong Kong calendar, and its email, said the 26th.

``display.dated_in(zone)`` is how one company's page asks for its zone: every date ``display``
prints inside it is on that zone's wall clock, and every date outside it stays UTC - the payer
screens, which span companies in different zones, are not one company's calendar.
"""
from __future__ import annotations

from datetime import UTC, date, datetime

import pytz

LATE = datetime(2026, 12, 25, 20, 0, tzinfo=UTC)  # 26 Dec 04:00 in Hong Kong
HK = pytz.timezone("Asia/Hong_Kong")


def test_outside_a_company_dates_are_utc():
    from billing.services import display

    assert display.day(LATE) == "25 Dec 2026"
    assert display.day_padded(LATE) == "25 Dec 2026"
    assert display.day_month(LATE) == "25 Dec"
    assert display.local(LATE) == LATE


def test_inside_a_company_dates_are_on_its_calendar():
    from billing.services import display

    with display.dated_in(HK):
        assert display.day(LATE) == "26 Dec 2026"
        assert display.day_padded(LATE) == "26 Dec 2026"
        assert display.day_month(LATE) == "26 Dec"
        assert display.local(LATE).strftime("%B %d, %Y") == "December 26, 2026"


def test_the_zone_ends_with_the_scope_even_when_it_raises():
    from billing.services import display

    try:
        with display.dated_in(HK):
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert display.day(LATE) == "25 Dec 2026"


def test_a_naive_instant_is_utc_and_a_plain_date_is_already_a_day():
    """The engine stores every instant in UTC; a ``date`` has no clock to move."""
    from billing.services import display

    with display.dated_in(HK):
        assert display.day(datetime(2026, 12, 25, 20, 0)) == "26 Dec 2026"
        assert display.day(date(2026, 12, 25)) == "25 Dec 2026"
        assert display.day(None) is None
