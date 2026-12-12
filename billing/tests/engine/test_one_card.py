"""One subscriber = one billing account = ONE card (owner, 2026-12-12).

While ``store.MULTI_BILLING_ACCOUNTS`` is off, a card the payer confirms REPLACES the card
their one account charges: it becomes the account's card and the Stripe customer's default,
every other card of theirs is detached at Stripe and taken off the account, and when the
account is past due the unpaid invoice is charged to the new card straight away. Removing a
card is refused - the page offers "Change card" instead.

The multi-account behaviour (a card added is a spare on the shelf) is pinned last, with the
switch turned on.
"""

from __future__ import annotations

import pytest

from billing.tests.engine.test_billing_accounts import _entity, _user
from billing.tests.engine.test_billing_payment_methods import _card, wallet  # noqa: F401

pytestmark = pytest.mark.django_db


@pytest.fixture
def multi(monkeypatch):
    from billing.services import store

    monkeypatch.setattr(store, "MULTI_BILLING_ACCOUNTS", True)


@pytest.fixture
def retries(monkeypatch):
    """``dunning.retry_now`` recorded instead of charging Stripe."""
    from billing.services import dunning

    calls = []

    def _retry(user_id, entity_id=None, *, group_id=None, expect_invoice=None):
        calls.append((str(user_id), str(group_id)))
        return {"status": "paid", "attempts": 1, "invoice": "in_1", "reason": None}

    monkeypatch.setattr(dunning, "retry_now", _retry)
    return calls


def _payer():
    return _user(None, "one-card@payer.test")


def _shelf(group_id):
    from billing.services import store

    return {r.stripe_payment_method_id: r.is_default for r in store.cards_in_group(group_id)}


def _confirm(payer, pm_id):
    from billing.services import payment_methods

    return payment_methods._account_for_confirm(payer.id, pm_id, None, None, None)


def test_a_new_card_replaces_the_old_one(app, wallet, retries):  # noqa: F811
    from billing.services import store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old", billing_company="Acme Ltd")
    wallet["methods"] = [_card("pm_old"), _card("pm_new", last4="0341")]
    wallet["default"] = "pm_old"

    result = _confirm(payer, "pm_new")

    assert result.id == account.id
    assert result.stripe_payment_method_id == "pm_new"
    assert _shelf(account.id) == {"pm_new": True}
    assert wallet["default"] == "pm_new"
    assert wallet["detached"] == ["pm_old"]
    # Nothing owed, so nothing is charged.
    assert retries == []
    assert result.retry is None


def test_a_loose_card_on_the_customer_is_detached_too(app, wallet, retries):  # noqa: F811
    """A card on no account (saved before accounts existed) is still a card Minty could be
    told to charge; one card means none of those either."""
    from billing.services import store

    payer = _payer()
    store.create_billing_account(payer.id, "pm_old")
    wallet["methods"] = [_card("pm_old"), _card("pm_loose"), _card("pm_new")]

    _confirm(payer, "pm_new")

    assert sorted(wallet["detached"]) == ["pm_loose", "pm_old"]


def test_the_first_card_opens_the_account_and_detaches_nothing(app, wallet, retries):  # noqa: F811
    from billing.services import payment_methods, store

    payer = _payer()
    wallet["methods"] = [_card("pm_first")]

    account = payment_methods._account_for_confirm(
        payer.id, "pm_first", None, "ap@acme.test", "Acme Ltd"
    )

    assert [g.id for g in store.billing_groups_for_payer(payer.id)] == [account.id]
    assert _shelf(account.id) == {"pm_first": True}
    assert wallet["detached"] == []


def test_naming_the_account_replaces_its_card_too(app, wallet, retries):  # noqa: F811
    """The billing page's card form names the account; it is still a change of card."""
    from billing.services import payment_methods, store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    wallet["methods"] = [_card("pm_old"), _card("pm_new")]

    result = payment_methods._account_for_confirm(payer.id, "pm_new", str(account.id), None, None)

    assert result.stripe_payment_method_id == "pm_new"
    assert _shelf(account.id) == {"pm_new": True}
    assert wallet["detached"] == ["pm_old"]


def test_a_card_another_accounts_companies_still_renew_on_is_kept(app, wallet, retries):  # noqa: F811
    """A payer who held several accounts before the rule and was not merged yet: detaching
    the card the OTHER account's companies renew on would fail every one of those renewals."""
    from datetime import UTC, datetime, timedelta

    from billing.services import store

    payer = _payer()
    oldest = store.create_billing_account(payer.id, "pm_old")
    oldest.created_at = datetime.now(UTC) - timedelta(days=3)
    oldest.save(update_fields=["created_at"])
    other = store.create_billing_account(payer.id, "pm_other")
    entity = _entity(None, "Other Ltd")
    store.upsert_module_row(entity.id, "PETTY_CASH", payer.id, phase="active")
    store.nominate_group_for_entity(entity.id, payer.id, other.id, source="chosen")
    wallet["methods"] = [_card("pm_old"), _card("pm_other"), _card("pm_new")]

    _confirm(payer, "pm_new")

    assert wallet["detached"] == ["pm_old"]


def test_changing_the_card_while_past_due_charges_it_at_once(app, wallet, retries):  # noqa: F811
    from billing.services import store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    store.begin_group_dunning(account.id, datetime_now())
    wallet["methods"] = [_card("pm_old"), _card("pm_new")]

    result = _confirm(payer, "pm_new")

    assert retries == [(str(payer.id), str(account.id))]
    assert result.retry["status"] == "paid"


def test_changing_the_card_in_a_silent_grace_charges_it_too(app, wallet, retries):  # noqa: F811
    """Held past due while the processor was failing: no dunning stamp, but the companies
    are past due all the same, and the new card is how they come back."""
    from billing.services import store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    entity = _entity(None)
    store.upsert_module_row(entity.id, "PETTY_CASH", payer.id, phase="past_due")
    store.nominate_group_for_entity(entity.id, payer.id, account.id, source="chosen")
    wallet["methods"] = [_card("pm_old"), _card("pm_new")]

    _confirm(payer, "pm_new")

    assert retries == [(str(payer.id), str(account.id))]


def test_removing_a_card_is_refused(app, wallet):  # noqa: F811
    from billing.services import store
    from billing.services.payment_methods import PaymentMethodError, remove

    payer = _payer()
    store.create_billing_account(payer.id, "pm_old")
    wallet["methods"] = [_card("pm_old")]

    with pytest.raises(PaymentMethodError) as caught:
        remove(payer.id, "pm_old")

    assert caught.value.status == 409
    assert wallet["detached"] == []


def test_onboarding_with_an_account_replaces_its_card(client, app, wallet, retries, monkeypatch):  # noqa: F811
    from billing.services import payment_methods, store
    from billing.tests.api.conftest import bearer, post_json

    monkeypatch.setattr(payment_methods, "_owned", lambda _uid, _pm: None)
    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    wallet["methods"] = [_card("pm_old"), _card("pm_new")]

    res = post_json(
        client, "/api/onboarding/billing/accounts", {"payment_method": "pm_new"}, **bearer(payer),
    )

    assert res.status_code == 200
    assert res.json()["default_id"] == "pm_new"
    assert _shelf(account.id) == {"pm_new": True}
    assert wallet["detached"] == ["pm_old"]


def test_bill_to_is_the_cardholder_name(app, wallet):  # noqa: F811
    from billing.services import portal, store

    payer = _payer()
    store.create_billing_account(payer.id, "pm_a", billing_company="Success")
    wallet["methods"] = [_card("pm_a", name="Jane Cardholder")]

    account = portal.build_billing_accounts(payer.id)["accounts"][0]

    assert account["bill_to_name"] == "Jane Cardholder"


def test_bill_to_falls_back_to_the_payer_without_a_cardholder(app, wallet):  # noqa: F811
    from billing.services import portal, store

    payer = _payer()
    store.create_billing_account(payer.id, "pm_a", billing_company="Success")
    wallet["methods"] = [_card("pm_a", name=None)]

    result = portal.build_billing_accounts(payer.id)

    assert result["accounts"][0]["bill_to_name"] == result["payer"]["name"]
    assert result["payer"]["name"] not in ("", "Success")


# --- the switch on: today's multi-card behaviour -------------------------------------


def test_with_multi_accounts_a_new_card_is_a_spare(app, wallet, retries, multi):  # noqa: F811
    from billing.services import payment_methods, store

    payer = _payer()
    account = store.create_billing_account(payer.id, "pm_old")
    wallet["methods"] = [_card("pm_old"), _card("pm_new")]

    payment_methods._account_for_confirm(payer.id, "pm_new", str(account.id), None, None)

    assert _shelf(account.id) == {"pm_old": True, "pm_new": False}
    assert wallet["detached"] == []


def datetime_now():
    from datetime import UTC, datetime

    return datetime.now(UTC)
