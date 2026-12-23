"""MINTY'S OWN TEAM IS INVISIBLE TO CUSTOMERS (the owner, 2026-12-21).

A person whose ``email``, ``username`` or ``xero_email`` is on ``@oliveandvinehk.com`` or
``@dailyminty.com`` (``minty_shared.staff``) is one of the team. A customer - a viewer on
neither domain, judged by their own user row - never sees them:

* left out of the handover's candidate list (``subscriber-options``);
* named by id in a handover offer: the very answer a non-member gets (422, the same sentence),
  so the reply gives nothing away;
* wherever something names one - a handover's sender, recipient or outcome, the handover
  emails - they are "Minty Support" with no address.

THE ENTITY'S SUBSCRIBER IS NEVER HIDDEN FROM THAT ENTITY (the owner, 2026-12-22): a team member
who holds its subscription (``store.subscriber_for_entity``) is named and found like anyone else
- on the list (and its search), the module page, the notice, the trial reminder, a handover they
send and the emails naming them. Once they stop holding it they are hidden again.

The team see everyone as before. Nothing stored changes.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from billing.tests.api.conftest import bearer, post_json
from billing.tests.engine.conftest import make_entity, make_user, seed_country, seed_currency

pytestmark = pytest.mark.django_db

ME = "/api/me/subscriptions"
SUPPORT = "Minty Support"
TRIAL_END = datetime(2027, 1, 4, 15, 59, tzinfo=UTC)  # 23:59 in Hong Kong


@pytest.fixture
def shop(monkeypatch):
    """A company on a trial nobody pays for yet: a customer creator (admin), a customer
    accountant, and two of Minty's team as admins - one by ``email``, one only by
    ``xero_email``."""
    from minty_db.models import Entity, User

    from billing.services import clock, store

    monkeypatch.setattr(
        clock,
        "now",
        lambda: datetime(2026, 12, 28, 9, tzinfo=ZoneInfo("Asia/Hong_Kong")).astimezone(UTC),
    )
    currency = seed_currency("HKD")
    country = seed_country(currency)
    owner = make_user("owner@shop.test", first_name="Olivia", last_name="Owner")
    entity = make_entity(owner, name="Olive Shop", currency=currency, country=country)
    Entity.objects.filter(id=entity.id).update(timezone="Asia/Hong_Kong")
    store.upsert_module_row(
        entity.id, "PETTY_CASH", phase="trial", trial_end=TRIAL_END, app_access_until=TRIAL_END
    )
    people = {
        "owner": owner,
        "accountant": _member(entity, "acc@shop.test", "accountant", "Ann", "Count"),
        "cara": _member(entity, "cara@shop.test", "admin", "Cara", "Admin"),
        "staff": _member(entity, "Jo@DailyMinty.com", "admin", "Jo", "Staff"),
        "xero_staff": _member(entity, "kim@kim.test", "admin", "Kim", "Xero"),
    }
    User.objects.filter(id=people["xero_staff"].id).update(xero_email="kim@oliveandvinehk.com")
    return entity, people


def _member(entity, email, role, first, last):
    from minty_db.models import UserEntity

    person = make_user(email, first_name=first, last_name=last)
    UserEntity.objects.create(user_id=person.id, entity_id=entity.id, role=role, approved=True)
    return person


def _designate(entity, person):
    from minty_db.models import Entity

    Entity.objects.filter(id=entity.id).update(subscriber_user_id=person.id)


@pytest.fixture
def quiet(monkeypatch):
    """No handover email: the tests about what an email says capture ``notify`` instead."""
    from billing.services import transfers

    monkeypatch.setattr(transfers, "_notify", lambda *a, **k: None)


@pytest.fixture
def sent(monkeypatch):
    """Every email ``notify`` was asked to send: ``[(user_id, event, context)]``."""
    from billing.services import notify

    mails = []
    monkeypatch.setattr(
        notify,
        "notify",
        lambda user_id, event, *, dedupe_key, context=None: (
            mails.append((str(user_id), event, context)) or True
        ),
    )
    return mails


def _options(client, person, entity):
    response = client.get(f"{ME}/subscriber-options?entity={entity.id}", **bearer(person))
    assert response.status_code == 200, response.content
    return response.json()


# --- the handover's candidates ----------------------------------------------------------------


def test_a_customer_is_not_offered_the_team(client, shop):
    entity, people = shop
    _designate(entity, people["owner"])

    names = [c["name"] for c in _options(client, people["owner"], entity)["candidates"]]

    assert names == ["Olivia Owner", "Ann Count", "Cara Admin"]


def test_the_team_are_offered_everyone(client, shop):
    entity, people = shop
    _designate(entity, people["staff"])

    names = [c["name"] for c in _options(client, people["staff"], entity)["candidates"]]

    assert names == ["Jo Staff", "Ann Count", "Cara Admin", "Kim Xero", "Olivia Owner"]


def test_a_customer_naming_the_team_by_id_gets_a_non_members_answer(client, shop, quiet):
    from minty_db.models import SubscriptionTransfer

    entity, people = shop
    _designate(entity, people["owner"])
    outsider = make_user("nobody@else.test", first_name="Not", last_name="Here")

    def offer(person):
        return post_json(
            client,
            f"{ME}/transfer",
            {"entity": str(entity.id), "to_user": str(person.id)},
            **bearer(people["owner"]),
        )

    stranger = offer(outsider)
    assert stranger.status_code == 422
    for who in ("staff", "xero_staff"):
        response = offer(people[who])
        assert (response.status_code, response.json()) == (stranger.status_code, stranger.json())
    assert not SubscriptionTransfer.objects.exists()


def test_a_customer_still_offers_a_customer(client, shop, quiet):
    entity, people = shop
    _designate(entity, people["owner"])

    response = post_json(
        client,
        f"{ME}/transfer",
        {"entity": str(entity.id), "to_user": str(people["cara"].id)},
        **bearer(people["owner"]),
    )

    assert response.status_code == 200, response.content
    assert response.json()["transfer"]["to_name"] == "Cara Admin"


def test_the_team_may_offer_the_team(client, shop, quiet):
    entity, people = shop
    _designate(entity, people["staff"])

    response = post_json(
        client,
        f"{ME}/transfer",
        {"entity": str(entity.id), "to_user": str(people["xero_staff"].id)},
        **bearer(people["staff"]),
    )

    assert response.status_code == 200, response.content
    assert response.json()["transfer"]["to_name"] == "Kim Xero"


def _offer_made_before_the_rule(monkeypatch, from_id, entity_id, to_id):
    """An offer to one of the team from before 2026-12-21 (a customer can no longer make one)."""
    from billing.services import transfers

    with monkeypatch.context() as m:
        m.setattr(transfers, "hidden_from", lambda *_: False)
        ok, message, offer = transfers.offer_transfer(from_id, entity_id, to_id)
    assert ok, message
    return offer


def test_a_pending_offer_to_the_team_is_minty_support_to_a_customer(
    client, shop, quiet, monkeypatch
):
    entity, people = shop
    _designate(entity, people["owner"])
    _offer_made_before_the_rule(monkeypatch, people["owner"].id, entity.id, people["staff"].id)

    pending = _options(client, people["owner"], entity)["pending_transfer"]

    assert (pending["to_name"], pending["to_email"]) == (SUPPORT, "")


@pytest.mark.parametrize("address", ["jo@dailyminty.com", "Brand.New@OliveAndVineHK.com"])
def test_a_customer_cannot_invite_the_team_and_learns_nothing(shop, quiet, address):
    """ "Invite someone new" with a team address - one already in the entity or not: the same
    refusal (accounts-api's sentence), nothing sent and nothing written."""
    from minty_db.models import SubscriptionTransfer

    from billing.services import portal, transfers

    entity, people = shop
    _designate(entity, people["owner"])

    ok, message, offer = portal.invite_and_transfer(
        people["owner"].id,
        entity.id,
        address,
        send=lambda body: pytest.fail("nothing is sent"),
    )

    assert (ok, message, offer) == (False, transfers.TEAM_ADDRESS_REFUSED, None)
    assert not SubscriptionTransfer.objects.exists()


# --- the subscriber, wherever it is named -----------------------------------------------------


def _rows(client, person, q=""):
    response = client.get(f"{ME}?q={q}", **bearer(person))
    assert response.status_code == 200, response.content
    return response.json()["entities"]


def test_the_list_names_a_team_subscriber_to_a_customer(client, shop):
    entity, people = shop
    _designate(entity, people["staff"])

    [row] = _rows(client, people["cara"])

    assert (row["subscriber"]["name"], row["subscriber"]["email"]) == (
        "Jo Staff",
        "Jo@DailyMinty.com",
    )
    assert row["subscriber_set"] is True


@pytest.mark.parametrize("q", ["dailyminty", "Jo Staff", "jo@"])
def test_a_customer_finds_a_team_subscriber_by_their_name(client, shop, q):
    entity, people = shop
    _designate(entity, people["staff"])

    [row] = _rows(client, people["cara"], q)

    assert row["subscriber"]["name"] == "Jo Staff"


def test_the_team_see_a_team_subscriber(client, shop):
    entity, people = shop
    _designate(entity, people["staff"])

    [row] = _rows(client, people["xero_staff"], "dailyminty")

    assert (row["subscriber"]["name"], row["subscriber"]["email"]) == (
        "Jo Staff",
        "Jo@DailyMinty.com",
    )


def test_a_customer_subscriber_is_named_as_before(client, shop):
    entity, people = shop
    _designate(entity, people["owner"])

    [row] = _rows(client, people["cara"], "owner@shop")

    assert row["subscriber"]["name"] == "Olivia Owner"


@pytest.fixture
def page_services(monkeypatch):
    """The module page's reads that need Stripe or a seeded catalogue, stubbed."""
    from billing.services import entity_modules

    monkeypatch.setattr(entity_modules, "get_module_cards", lambda eid: [])
    monkeypatch.setattr(
        entity_modules, "build_subscription_panel", lambda cards, summary, anchor: None
    )
    monkeypatch.setattr(
        entity_modules,
        "build_consent_takeover",
        lambda eid, uid, *, can_manage, access_state=None: None,
    )


def _page(client, person, entity):
    response = client.get(
        f"/api/entities/{entity.id}/modules",
        **bearer(person, entity_id=entity.id),
        HTTP_X_ENTITY_ID=str(entity.id),
    )
    assert response.status_code == 200, response.content
    return response.json()


def test_the_module_page_names_a_team_subscriber(client, shop, page_services):
    entity, people = shop
    _designate(entity, people["staff"])

    customer = _page(client, people["cara"], entity)["payer"]
    team = _page(client, people["xero_staff"], entity)["payer"]

    assert (customer["name"], customer["email"]) == ("Jo Staff", "Jo@DailyMinty.com")
    assert (team["name"], team["email"]) == ("Jo Staff", "Jo@DailyMinty.com")


def test_the_notice_names_a_team_subscriber(shop, monkeypatch):
    from billing.services import entity_modules, notices

    entity, people = shop
    _designate(entity, people["staff"])
    monkeypatch.setattr(entity_modules, "get_module_cards", lambda eid: [])

    customer = notices.build_subscription_notices(str(entity.id), people["cara"].id)["payer"]
    team = notices.build_subscription_notices(str(entity.id), people["xero_staff"].id)["payer"]

    assert customer == {"name": "Jo Staff", "email": "Jo@DailyMinty.com"}
    assert team == {"name": "Jo Staff", "email": "Jo@DailyMinty.com"}


def test_the_trial_reminder_names_a_team_subscriber(client, shop):
    entity, people = shop
    _designate(entity, people["staff"])

    response = client.get(f"{ME}/trial-reminder", **bearer(people["accountant"]))

    assert response.status_code == 200
    [company] = response.json()["companies"]
    assert (company["is_subscriber"], company["subscriber_name"]) == (False, "Jo Staff")


# --- a handover between the team and a customer -----------------------------------------------


def test_an_offer_from_a_team_subscriber_names_them(client, shop, quiet):
    from billing.services import transfers

    entity, people = shop
    _designate(entity, people["staff"])
    ok, message, _ = transfers.offer_transfer(people["staff"].id, entity.id, people["cara"].id)
    assert ok, message

    response = client.get(f"{ME}/transfers", **bearer(people["cara"]))

    assert response.status_code == 200
    [offer] = response.json()["transfers"]
    assert offer["from_name"] == "Jo Staff"


def test_a_team_members_answer_is_minty_supports_to_a_customer(shop, quiet, monkeypatch):
    from billing.services import portal, transfers

    entity, people = shop
    _designate(entity, people["owner"])
    offer = _offer_made_before_the_rule(
        monkeypatch, people["owner"].id, entity.id, people["staff"].id
    )
    ok, message, _ = transfers.respond_to_transfer(people["staff"].id, offer["id"], accept=False)
    assert ok, message

    [outcome] = portal.build_payer_subscriptions(people["owner"].id)["transfer_outcomes"]

    assert outcome["who"] == SUPPORT


def test_a_team_member_who_took_it_on_is_named_until_they_hand_it_on(shop, quiet, monkeypatch):
    """Shown once they accept and become the subscriber; hidden again once it moves on."""
    from billing.services import portal, transfers

    entity, people = shop
    _designate(entity, people["owner"])
    offer = _offer_made_before_the_rule(
        monkeypatch, people["owner"].id, entity.id, people["staff"].id
    )
    ok, message, accepted = transfers.respond_to_transfer(
        people["staff"].id, offer["id"], accept=True
    )
    assert ok, message
    [outcome] = portal.build_payer_subscriptions(people["owner"].id)["transfer_outcomes"]
    assert outcome["who"] == "Jo Staff"
    assert (
        transfers._as_dict(
            transfers.SubscriptionTransfer.objects.get(id=offer["id"]), people["owner"]
        )["to_name"]
        == "Jo Staff"
    )

    ok, message, onward = transfers.offer_transfer(people["staff"].id, entity.id, people["cara"].id)
    assert ok, message
    ok, message, _ = transfers.respond_to_transfer(people["cara"].id, onward["id"], accept=True)
    assert ok, message

    [outcome] = portal.build_payer_subscriptions(people["owner"].id)["transfer_outcomes"]
    assert outcome["who"] == SUPPORT


def test_the_handover_emails_name_a_team_subscriber_and_hide_the_rest(shop, sent, monkeypatch):
    from billing.services import notify, transfers

    entity, people = shop
    _designate(entity, people["staff"])
    ok, message, offer = transfers.offer_transfer(people["staff"].id, entity.id, people["cara"].id)
    assert ok, message
    [(to, event, context)] = sent
    assert (to, event) == (str(people["cara"].id), notify.SUBSCRIBER_TRANSFER_REQUESTED)
    assert context["from_name"] == "Jo Staff"  # the subscriber, shown to their entity

    # Cara (a customer) offered it back to the team before the rule; the team member declines.
    transfers.respond_to_transfer(people["cara"].id, offer["id"], accept=True)
    sent.clear()
    offer = _offer_made_before_the_rule(
        monkeypatch, people["cara"].id, entity.id, people["staff"].id
    )
    assert sent[0][2]["from_name"] == "Cara Admin"  # the team see the customer's name
    transfers.respond_to_transfer(people["staff"].id, offer["id"], accept=False)
    to, event, context = sent[-1]
    assert (to, event) == (str(people["cara"].id), notify.SUBSCRIBER_TRANSFER_DECLINED)
    assert context["to_name"] == SUPPORT  # never the subscriber: still hidden

    # Offered again, and this time accepted: the new subscriber is named to the customer.
    offer = _offer_made_before_the_rule(
        monkeypatch, people["cara"].id, entity.id, people["staff"].id
    )
    transfers.respond_to_transfer(people["staff"].id, offer["id"], accept=True)
    to, event, context = sent[-1]
    assert (to, event) == (str(people["cara"].id), notify.SUBSCRIBER_TRANSFER_ACCEPTED)
    assert context["to_name"] == "Jo Staff"


def test_the_handover_emails_between_the_team_name_the_team(shop, sent):
    from billing.services import transfers

    entity, people = shop
    _designate(entity, people["staff"])
    ok, message, _ = transfers.offer_transfer(
        people["staff"].id, entity.id, people["xero_staff"].id
    )
    assert ok, message

    assert sent[0][2]["from_name"] == "Jo Staff"
