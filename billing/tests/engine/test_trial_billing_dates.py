"""When a trial-only company is first billed, and when it renews after that (2026-12-11).

The panel names no next invoice while a company has only trials (nothing has a cycle yet), so
the hub's footer fell back to the trial's end as "your next renewal date ... and each month
after". That holds only for a subscriber who has never been billed: their first charge anchors
them there. One who already has a billing day is charged a part period at the trial's end and
then renews on THEIR day with their other companies - Digitalisation's M11 trial ends 10 Jan and
renews on 6 Feb, not 10 Feb. ``panel.trial_billing_dates`` names both dates.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from .conftest import make_entity, make_user, seed_country, seed_currency

pytestmark = pytest.mark.django_db

TRIAL_END = datetime(2027, 1, 10, 11, 59, tzinfo=UTC)


@pytest.fixture
def company():
    currency = seed_currency("HKD")
    country = seed_country(currency)
    owner = make_user("owner@test.com")
    entity = make_entity(owner, currency=currency, country=country,
                         modules=("PETTY_CASH", "PAYMENT_REQUEST"))
    return owner, entity


def _trial(entity, code="PETTY_CASH", *, phase="trial", end=TRIAL_END):
    from billing.services import store

    store.upsert_module_row(entity.id, code, phase=phase, trial_end=end, app_access_until=end)


def _subscriber(entity, user):
    from minty_db.models import Entity

    Entity.objects.filter(id=str(entity.id)).update(subscriber_user_id=user.id)


def _dates(entity):
    from billing.services import panel

    return panel.trial_billing_dates(str(entity.id))


def test_a_subscriber_with_a_billing_day_renews_on_it_after_the_first_charge(company):
    from billing.services import store

    owner, entity = company
    _trial(entity)
    _subscriber(entity, owner)
    store.upsert_customer_mapping(owner.id, "cus_test")
    store.start_billing_cycle(owner.id, datetime(2026, 11, 6, 12, tzinfo=UTC), "HKD")

    got = _dates(entity)

    assert got["first_charge_on"] == "10 Jan 2027"
    assert got["renews_on"] == "6 Feb 2027"
    assert got["first_charge"] == TRIAL_END.isoformat()
    assert got["renews"] == datetime(2027, 2, 6, 12, tzinfo=UTC).isoformat()


def test_a_never_billed_subscriber_is_anchored_by_the_first_charge(company):
    owner, entity = company
    _trial(entity)
    _subscriber(entity, owner)

    got = _dates(entity)

    assert got["first_charge_on"] == "10 Jan 2027"
    assert got["renews_on"] == "10 Feb 2027"


def test_the_soonest_trial_is_the_first_charge(company):
    owner, entity = company
    _trial(entity, "PETTY_CASH", end=datetime(2027, 1, 12, tzinfo=UTC))
    _trial(entity, "PAYMENT_REQUEST", end=TRIAL_END)
    _subscriber(entity, owner)

    assert _dates(entity)["first_charge_on"] == "10 Jan 2027"


def test_nobody_to_bill_names_no_dates(company):
    _owner, entity = company
    _trial(entity)

    assert _dates(entity) is None


def test_a_cancelled_trial_bills_nothing(company):
    owner, entity = company
    _trial(entity, phase="scheduled_cancel")
    _subscriber(entity, owner)

    assert _dates(entity) is None
