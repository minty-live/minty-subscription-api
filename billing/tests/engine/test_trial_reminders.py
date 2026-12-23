"""THE TRIAL-ENDING REMINDER'S EMAILS (the owner, 2026-12-21; the pop-up's API is pinned in
``billing/tests/api/test_trial_reminder_api.py``).

* A company whose running trial will not convert is mailed at D-7, D-3 and D-1, counted in
  calendar days on its own calendar (Hong Kong) - each checkpoint once, only the latest one due
  after a missed day, nothing on the end day itself.
* A card alone does not count; an activated company drops out; a cancelled trial says nothing.
* To the subscriber's own address, the business email only when they have none; never to one
  of Minty's own people.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from .conftest import make_entity, make_user, seed_country, seed_currency, seed_module, seed_plan
from .test_subscription_notifications import mail  # noqa: F401 - the outbox fixture

pytestmark = pytest.mark.django_db

PC, PR = "PETTY_CASH", "PAYMENT_REQUEST"

#: The 4 Jan 2027 batch: 23:59 in Hong Kong.
BATCH_END = datetime(2027, 1, 4, 15, 59, tzinfo=UTC)


def _hk(year, month, day, hour=9):
    """``hour`` o'clock in Hong Kong, as the UTC instant the engine stores."""
    return datetime(year, month, day, hour, tzinfo=ZoneInfo("Asia/Hong_Kong")).astimezone(UTC)


@pytest.fixture
def shop():
    currency = seed_currency("HKD")
    country = seed_country(currency)
    owner = make_user("owner@shop.test", first_name="Olivia", last_name="Owner")
    entity = make_entity(owner, name="Olive Shop", currency=currency, country=country,
                         modules=(PC, PR))
    seed_module(PC, "Petty Cash")
    seed_module(PR, "Payment Request")
    seed_plan(PC, 28000, display_name="Petty Cash")
    seed_plan(PR, 28000, display_name="Payment Request")
    from minty_db.models import Entity

    Entity.objects.filter(id=entity.id).update(subscriber_user_id=owner.id,
                                               timezone="Asia/Hong_Kong")
    return owner, entity


def _trial(entity, ends=BATCH_END, codes=(PC,), phase="trial"):
    from billing.services import store

    for code in codes:
        store.upsert_module_row(entity.id, code, phase=phase, trial_end=ends, app_access_until=ends)


def _run(monkeypatch, at):
    from billing.services import checkout, clock

    monkeypatch.setattr(clock, "now", lambda: at)
    return checkout.notify_trials_ending()


def _activate(owner, entity, codes):
    from minty_db.models import User

    from billing.services import checkout, store

    store.upsert_customer_mapping(owner.id, "cus_test")
    store.nominate_card_for_entity(entity.id, owner.id, "pm_card", source="chosen")
    checkout.activate_entity_billing(entity, User.objects.get(id=owner.id), codes=codes)


# --- the checkpoints -------------------------------------------------------------------------


def test_the_checkpoint_windows():
    from billing.services.trial_reminders import checkpoint

    assert [checkpoint(n) for n in range(9, -2, -1)] == [
        None, None, "d7", "d7", "d7", "d7", "d3", "d3", "d1", "d1", None,
    ]


def test_the_4_jan_batch_is_mailed_on_28_dec_1_jan_and_3_jan_once_each(shop, mail, monkeypatch):  # noqa: F811
    owner, entity = shop
    _trial(entity, codes=(PC, PR))

    days = [(2026, 12, 27), (2026, 12, 28), (2026, 12, 29), (2026, 12, 31), (2027, 1, 1),
            (2027, 1, 2), (2027, 1, 3), (2027, 1, 4)]
    points = []
    for y, m, d in days:
        result = _run(monkeypatch, _hk(y, m, d))
        points.append([w["checkpoint"] for w in result["warned"]])

    assert points == [[], ["d7"], ["d7"], ["d7"], ["d3"], ["d3"], ["d1"], []]
    assert [m.subject for m in mail.sent] == [
        "Your Minty free trial ends on 4 Jan",
        "Your Minty free trial ends in 3 days",
        "Your Minty free trial ends tomorrow",
    ]
    assert [m.to for m in mail.sent] == [["owner@shop.test"]] * 3
    assert "Your modules will stop when it ends." in mail.sent[2].alternatives[0][0]
    assert "From 4 January 2027, your Minty subscription will move to a paid plan." in mail.sent[0].alternatives[0][0]


def test_after_missed_days_only_the_latest_checkpoint_is_sent(shop, mail, monkeypatch):  # noqa: F811
    owner, entity = shop
    _trial(entity)

    _run(monkeypatch, _hk(2027, 1, 2))  # 28 Dec to 1 Jan never ran
    _run(monkeypatch, _hk(2027, 1, 3))

    assert [m.subject for m in mail.sent] == [
        "Your Minty free trial ends in 2 days",
        "Your Minty free trial ends tomorrow",
    ]


def test_a_trial_ending_at_noon_is_counted_on_the_hong_kong_calendar(shop, mail, monkeypatch):  # noqa: F811
    """12:00 HKT on 4 Jan is 04:00 UTC: a UTC-day window would have put it a day out."""
    owner, entity = shop
    _trial(entity, ends=datetime(2027, 1, 4, 4, 0, tzinfo=UTC))

    assert [w["checkpoint"] for w in _run(monkeypatch, _hk(2027, 1, 3, 23))["warned"]] == ["d1"]
    # Past midnight in Hong Kong, still before the end: the end day, left to close-trials.
    assert _run(monkeypatch, _hk(2027, 1, 4, 1))["warned"] == []


def test_a_company_told_d3_the_old_way_is_not_told_d3_again(shop, mail, monkeypatch):  # noqa: F811
    """Before the checkpoints the one D-3 email was keyed without one."""
    from minty_db.models import SubscriptionEmailLog

    from billing.services import notify

    owner, entity = shop
    _trial(entity)
    SubscriptionEmailLog.objects.create(
        user_id=owner.id, event=notify.TRIAL_ENDING, status=notify.STATUS_SENT,
        dedupe_key=f"{owner.id}:{entity.id}:{PC}:2027-01-04", recipient="owner@shop.test",
    )

    result = _run(monkeypatch, _hk(2027, 1, 1))
    assert result["warned"] == []
    assert result["skipped"] == [{"entity_id": str(entity.id), "reason": "already_sent"}]
    assert [w["checkpoint"] for w in _run(monkeypatch, _hk(2027, 1, 3))["warned"]] == ["d1"]


# --- who is in it ----------------------------------------------------------------------------


def test_a_card_without_activation_is_still_mailed(shop, mail, monkeypatch):  # noqa: F811
    from billing.services import store

    owner, entity = shop
    _trial(entity)
    store.upsert_customer_mapping(owner.id, "cus_test")
    store.nominate_card_for_entity(entity.id, owner.id, "pm_card", source="chosen")

    [warned] = _run(monkeypatch, _hk(2026, 12, 28))["warned"]
    assert warned["checkpoint"] == "d7"


def test_an_activated_company_drops_out(shop, mail, monkeypatch):  # noqa: F811
    owner, entity = shop
    _trial(entity, codes=(PC, PR))
    _activate(owner, entity, [PC, PR])

    result = _run(monkeypatch, _hk(2026, 12, 28))
    assert result["warned"] == []
    assert result["skipped"] == [{"entity_id": str(entity.id), "reason": "will_convert"}]
    assert mail.sent == []


def test_one_module_left_unactivated_is_still_mailed(shop, mail, monkeypatch):  # noqa: F811
    owner, entity = shop
    _trial(entity, codes=(PC, PR))
    _activate(owner, entity, [PC])

    [warned] = _run(monkeypatch, _hk(2026, 12, 28))["warned"]
    assert warned["codes"] == [PR, PC]  # sorted


def test_a_cancelled_trial_says_nothing(shop, mail, monkeypatch):  # noqa: F811
    owner, entity = shop
    _trial(entity, phase="scheduled_cancel")

    assert _run(monkeypatch, _hk(2026, 12, 28)) == {"warned": [], "skipped": []}


def test_a_company_loaded_before_13_nov_is_mailed_through_its_subscriber(shop, mail, monkeypatch):  # noqa: F811
    """Every company has a subscriber now (owner, 2026-12-21), the 4 Nov load included."""
    from minty_db.models import EntityModuleSubscription

    owner, entity = shop
    _trial(entity)
    EntityModuleSubscription.objects.filter(entity_id=entity.id).update(
        created_at=datetime(2026, 11, 4, tzinfo=UTC))

    assert len(_run(monkeypatch, _hk(2026, 12, 28))["warned"]) == 1
    assert [m.to for m in mail.sent] == [["owner@shop.test"]]


# --- where it goes ---------------------------------------------------------------------------


def test_it_goes_to_the_subscriber_not_the_business_email(shop, mail, monkeypatch):  # noqa: F811
    from minty_db.models import Entity

    owner, entity = shop
    Entity.objects.filter(id=entity.id).update(business_email="hello@olive.test")
    _trial(entity)

    _run(monkeypatch, _hk(2026, 12, 28))
    assert [m.to for m in mail.sent] == [["owner@shop.test"]]


def test_the_business_email_when_the_subscriber_has_no_address(shop, mail, monkeypatch):  # noqa: F811
    from minty_db.models import Entity, User

    owner, entity = shop
    Entity.objects.filter(id=entity.id).update(business_email="hello@olive.test")
    User.objects.filter(id=owner.id).update(email="", xero_email=None)
    _trial(entity)

    _run(monkeypatch, _hk(2026, 12, 28))
    assert [m.to for m in mail.sent] == [["hello@olive.test"]]


@pytest.mark.parametrize("address", ["jo@oliveandvinehk.com", "Jo@DailyMinty.com"])
def test_minty_staff_are_never_mailed(shop, mail, monkeypatch, address):  # noqa: F811
    from minty_db.models import User

    owner, entity = shop
    User.objects.filter(id=owner.id).update(email=address, username=address)
    _trial(entity)

    result = _run(monkeypatch, _hk(2026, 12, 28))
    assert result["skipped"] == [{"entity_id": str(entity.id), "reason": "staff"}]
    assert mail.sent == []
