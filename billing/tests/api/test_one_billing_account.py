"""One subscriber = one billing account (owner, 2026-12-12).

The schema and the services still hold several accounts per payer, for later. Until then
``store.MULTI_BILLING_ACCOUNTS`` is False, and the three places that could open a SECOND
account reuse the payer's oldest one instead:

* a confirm with company + email and no ``billing_group_id`` (``_account_for_confirm``);
* a card-keyed nomination onto a card no account charges (``store._group_for_card``);
* onboarding's ``POST /billing/accounts``.

A payer's FIRST account still opens on each path. Flipping the constant to True brings the
multi-account behaviour back; the last test of each pair pins that.
"""

from __future__ import annotations

import uuid

import pytest

from billing.tests.api.conftest import bearer, post_json

pytestmark = pytest.mark.django_db


@pytest.fixture
def multi(monkeypatch):
    from billing.services import store

    monkeypatch.setattr(store, "MULTI_BILLING_ACCOUNTS", True)


def _entity(name="Acme"):
    from minty_db.models import Entity

    row = Entity(id=uuid.uuid4(), name=name, status="disconnected")
    row.save(force_insert=True)
    return row


def _accounts(user):
    from billing.services import store

    return store.billing_groups_for_payer(user.id)


def _cards(group_id):
    from billing.services import store

    return {r.stripe_payment_method_id: r.is_default for r in store.cards_in_group(group_id)}


# --- confirm with company + email ----------------------------------------------------


def test_a_first_confirm_still_opens_the_account(user):
    from billing.services import payment_methods as pm

    account = pm._account_for_confirm(user.id, "pm_first", None, "ap@acme.test", "Acme Ltd")

    assert [a.id for a in _accounts(user)] == [account.id]
    assert account.billing_company == "Acme Ltd"


def test_a_second_confirm_puts_the_card_on_the_existing_account(user):
    from billing.services import payment_methods as pm
    from billing.services import store

    first = store.create_billing_account(user.id, "pm_first", billing_company="Acme Ltd")

    account = pm._account_for_confirm(user.id, "pm_second", None, "new@other.test", "Other Ltd")

    assert account.id == first.id
    assert [a.id for a in _accounts(user)] == [first.id]
    # On the shelf, not charged: adding a card is not switching to it.
    assert _cards(first.id) == {"pm_first": True, "pm_second": False}
    # The new company/email do not rename the one account.
    account.refresh_from_db()
    assert (account.billing_company, account.billing_email) == ("Acme Ltd", None)


def test_with_multi_accounts_a_second_confirm_opens_another(user, multi):
    from billing.services import payment_methods as pm
    from billing.services import store

    first = store.create_billing_account(user.id, "pm_first")

    account = pm._account_for_confirm(user.id, "pm_second", None, "new@other.test", "Other Ltd")

    assert account.id != first.id
    assert len(_accounts(user)) == 2


# --- a card-keyed nomination -----------------------------------------------------------


def test_a_first_nomination_still_opens_the_account(user):
    from billing.services import store

    account = store.nominate_card_for_entity(_entity().id, user.id, "pm_first")

    assert [a.id for a in _accounts(user)] == [account.id]
    assert _cards(account.id) == {"pm_first": True}


def test_nominating_a_new_card_makes_it_the_one_accounts_card(user):
    """One account per payer charges one card for every company on it, so the card the payer
    picked is the card the account charges from now on."""
    from billing.services import store

    first = store.create_billing_account(user.id, "pm_first")

    account = store.nominate_card_for_entity(_entity().id, user.id, "pm_new")

    assert account.id == first.id
    assert [a.id for a in _accounts(user)] == [first.id]
    assert account.stripe_payment_method_id == "pm_new"
    assert _cards(first.id) == {"pm_first": False, "pm_new": True}


def test_with_multi_accounts_a_new_card_opens_another(user, multi):
    from billing.services import store

    first = store.create_billing_account(user.id, "pm_first")

    account = store.nominate_card_for_entity(_entity().id, user.id, "pm_new")

    assert account.id != first.id
    assert len(_accounts(user)) == 2


# --- onboarding's POST /billing/accounts -------------------------------------------------


@pytest.fixture
def owned(monkeypatch):
    from billing.services import payment_methods

    monkeypatch.setattr(payment_methods, "_owned", lambda _uid, _pm: None)


def test_onboarding_opens_a_first_account(client, user, owned):
    res = post_json(
        client, "/api/onboarding/billing/accounts",
        {"payment_method": "pm_first", "billing_company": "Acme Ltd"}, **bearer(user),
    )

    assert res.status_code == 200
    assert [a.id for a in _accounts(user)] == [uuid.UUID(res.json()["id"])]


def test_onboarding_answers_the_existing_account(client, user, owned):
    from billing.services import store

    first = store.create_billing_account(user.id, "pm_first", billing_company="Acme Ltd")

    res = post_json(
        client, "/api/onboarding/billing/accounts",
        {"payment_method": "pm_second", "billing_company": "Other Ltd"}, **bearer(user),
    )

    assert res.status_code == 200
    assert res.json()["id"] == str(first.id)
    assert res.json()["billing_company"] == "Acme Ltd"
    assert [a.id for a in _accounts(user)] == [first.id]
    assert _cards(first.id) == {"pm_first": True, "pm_second": False}


def test_with_multi_accounts_onboarding_opens_another(client, user, owned, multi):
    from billing.services import store

    store.create_billing_account(user.id, "pm_first")

    res = post_json(
        client, "/api/onboarding/billing/accounts", {"payment_method": "pm_second"}, **bearer(user),
    )

    assert res.status_code == 200
    assert len(_accounts(user)) == 2
