"""THE TRIAL-ENDING POP-UP'S API (the owner, 2026-12-21): ``GET /api/me/subscriptions/trial-reminder``
and ``POST .../trial-reminder/dismiss``.

* Who: the subscriber always (whatever their role), otherwise accountant and up; never a cashier
  or shop manager, never someone outside the company, never one of Minty's own people.
* What: companies whose running trial will not convert and is at a checkpoint (D-7, D-3, D-1).
* "Remind me later" / "Got it" close it on the server until the next checkpoint; a later trial
  asks again; the client cannot close somebody else's company.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from billing.tests.api.conftest import bearer, post_json
from billing.tests.engine.conftest import make_entity, make_user, seed_country, seed_currency

pytestmark = pytest.mark.django_db

READ = "/api/me/subscriptions/trial-reminder"
DISMISS = "/api/me/subscriptions/trial-reminder/dismiss"
BATCH_END = datetime(2027, 1, 4, 15, 59, tzinfo=UTC)  # 23:59 in Hong Kong


def _hk(year, month, day, hour=9):
    return datetime(year, month, day, hour, tzinfo=ZoneInfo("Asia/Hong_Kong")).astimezone(UTC)


@pytest.fixture
def at(monkeypatch):
    """Set the engine's clock: ``at(_hk(2026, 12, 28))``."""
    from billing.services import clock

    def move(moment):
        monkeypatch.setattr(clock, "now", lambda: moment)

    move(_hk(2026, 12, 28))
    return move


@pytest.fixture
def shop():
    from minty_db.models import Entity

    currency = seed_currency("HKD")
    country = seed_country(currency)
    owner = make_user("owner@shop.test", first_name="Olivia", last_name="Owner")
    entity = make_entity(owner, name="Olive Shop", currency=currency, country=country)
    Entity.objects.filter(id=entity.id).update(subscriber_user_id=owner.id,
                                               timezone="Asia/Hong_Kong")
    _trial(entity)
    return owner, entity


def _trial(entity, ends=BATCH_END, phase="trial"):
    from billing.services import store

    store.upsert_module_row(entity.id, "PETTY_CASH", phase=phase, trial_end=ends,
                            app_access_until=ends)


def _member(entity, email, role, **names):
    from minty_db.models import UserEntity

    person = make_user(email, **names)
    UserEntity.objects.create(user_id=person.id, entity_id=entity.id, role=role, approved=True)
    return person


def _read(client, person):
    response = client.get(READ, **bearer(person))
    assert response.status_code == 200
    return response.json()["companies"]


def _dismiss(client, person, ids):
    return post_json(client, DISMISS, {"entity_ids": ids}, **bearer(person))


# --- who sees it -----------------------------------------------------------------------------


def test_the_subscriber_sees_their_company(client, shop, at):
    owner, entity = shop
    assert _read(client, owner) == [{
        "id": str(entity.id), "name": "Olive Shop", "trial_ends_on": "2027-01-04",
        "checkpoint": "d7", "is_subscriber": True, "subscriber_name": "",
    }]


def test_an_accountant_is_told_whom_to_ask(client, shop, at):
    owner, entity = shop
    accountant = _member(entity, "acc@shop.test", "accountant")
    [row] = _read(client, accountant)
    assert (row["is_subscriber"], row["subscriber_name"]) == (False, "Olivia Owner")


@pytest.mark.parametrize("role", ["cashier", "shop_manager"])
def test_cashiers_and_shop_managers_see_nothing(client, shop, at, role):
    owner, entity = shop
    assert _read(client, _member(entity, f"{role}@shop.test", role)) == []


def test_a_subscriber_who_is_a_cashier_still_sees_it(client, shop, at):
    from minty_db.models import UserEntity

    owner, entity = shop
    UserEntity.objects.filter(user_id=owner.id, entity_id=entity.id).update(role="cashier")
    assert [r["is_subscriber"] for r in _read(client, owner)] == [True]


def test_someone_outside_the_company_sees_nothing(client, shop, at):
    assert _read(client, make_user("stranger@else.test")) == []


@pytest.mark.parametrize("address", ["jo@oliveandvinehk.com", "jo@DailyMinty.com"])
def test_minty_staff_see_nothing(client, shop, at, address):
    owner, entity = shop
    assert _read(client, _member(entity, address, "admin")) == []


# --- when ------------------------------------------------------------------------------------


@pytest.mark.parametrize(("moment", "point"), [
    (_hk(2026, 12, 27, 23), None), (_hk(2026, 12, 28, 0), "d7"), (_hk(2026, 12, 31), "d7"),
    (_hk(2027, 1, 1), "d3"), (_hk(2027, 1, 2), "d3"), (_hk(2027, 1, 3), "d1"),
    (_hk(2027, 1, 4, 23), "d1"), (_hk(2027, 1, 5), None),
])
def test_the_checkpoints_on_the_hong_kong_calendar(client, shop, at, moment, point):
    owner, entity = shop
    at(moment)
    assert [r["checkpoint"] for r in _read(client, owner)] == ([point] if point else [])


def test_an_activated_or_cancelled_trial_is_not_shown(client, shop, at):
    from minty_db.models import User

    from billing.services import checkout, store

    owner, entity = shop
    store.upsert_customer_mapping(owner.id, "cus_test")
    store.nominate_card_for_entity(entity.id, owner.id, "pm_card", source="chosen")
    assert len(_read(client, owner)) == 1, "a card alone does not count"
    checkout.activate_entity_billing(entity, User.objects.get(id=owner.id), codes=["PETTY_CASH"])
    assert _read(client, owner) == []

    other = make_entity(owner, name="Cancelled Shop")
    _trial(other, phase="scheduled_cancel")
    assert _read(client, owner) == []


def test_several_companies_come_earliest_end_first(client, shop, at):
    owner, entity = shop
    later = make_entity(owner, name="Alpha Later")
    _trial(later, ends=datetime(2027, 1, 2, 15, 59, tzinfo=UTC))
    assert [r["name"] for r in _read(client, owner)] == ["Alpha Later", "Olive Shop"]


# --- closing it ------------------------------------------------------------------------------


def test_closing_hides_it_until_the_next_checkpoint(client, shop, at):
    owner, entity = shop
    response = _dismiss(client, owner, [str(entity.id)])
    assert response.status_code == 200 and response.json() == {"closed": [str(entity.id)]}
    assert _read(client, owner) == []
    at(_hk(2026, 12, 31))
    assert _read(client, owner) == [], "still the D-7 window"
    at(_hk(2027, 1, 1))
    assert [r["checkpoint"] for r in _read(client, owner)] == ["d3"]


def test_closing_is_per_person(client, shop, at):
    owner, entity = shop
    accountant = _member(entity, "acc@shop.test", "accountant")
    _dismiss(client, owner, [str(entity.id)])
    assert len(_read(client, accountant)) == 1


def test_a_later_trial_asks_again(client, shop, at):
    owner, entity = shop
    _dismiss(client, owner, [str(entity.id)])
    _trial(entity, ends=datetime(2027, 1, 5, 15, 59, tzinfo=UTC))
    at(_hk(2026, 12, 29))
    assert [r["trial_ends_on"] for r in _read(client, owner)] == ["2027-01-05"]


def test_somebody_elses_company_cannot_be_closed(client, shop, at):
    from minty_db.models import NoticeDismissal

    owner, entity = shop
    stranger = make_user("stranger@else.test")
    response = _dismiss(client, stranger, [str(entity.id)])
    assert response.status_code == 200 and response.json() == {"closed": []}
    assert NoticeDismissal.objects.count() == 0


def test_closing_twice_writes_one_row(client, shop, at):
    from minty_db.models import NoticeDismissal

    owner, entity = shop
    _dismiss(client, owner, [str(entity.id)])
    _dismiss(client, owner, [str(entity.id)])
    [row] = NoticeDismissal.objects.all()
    assert row.notice_key == f"trial_ending:{entity.id}:2027-01-04:d7"


@pytest.mark.parametrize("payload", [{}, {"entity_ids": []}, {"entity_ids": "x"}, {"entity_ids": [1]}])
def test_a_bad_close_is_refused(client, shop, at, payload):
    owner, entity = shop
    response = post_json(client, DISMISS, payload, **bearer(owner))
    assert response.status_code == 400


def test_both_routes_need_a_bearer(client):
    assert client.get(READ).status_code == 401
    assert post_json(client, DISMISS, {"entity_ids": ["x"]}).status_code == 401
