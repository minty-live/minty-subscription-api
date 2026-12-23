"""A card changed while something is suspended charges what is due at once (the owner, 2026-12-21).

Making a card the default, adding one, or correcting the default's details - once the payer
confirmed "the total amount due (HKD X) will be charged to this card" - charges a past-due
account's invoices as before (``dunning.settle_account``) AND every suspended company on the
account by the reactivation rules (``reactivation.settle_suspended``): rule 3 the failed invoice
itself, rule 4 the failed month + a new month. Success brings them back to active; a decline
changes nothing and the amount stays due. The account's ``past_due`` and ``failed_bill`` say so
first, so the confirm shows the same total as the charge.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from billing.tests.engine.test_billing_payment_methods import _card, wallet  # noqa: F401
from billing.tests.engine.test_suspended import (
    AFTER_NEXT,
    ANCHOR,
    BEFORE_NEXT,
    NEXT,
    _clock,
    _Gateway,
    _phase,
    _suspend,
    _world,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def owned(monkeypatch):
    """Every ``pm_...`` is the payer's (``_owned`` reads Stripe's customer on the card)."""
    from billing.services import billing_accounts, payment_methods

    def _own(_uid, pm_id):
        return "cus_payer", {"id": pm_id, "card": {"exp_month": 12, "exp_year": 2099}}

    monkeypatch.setattr(payment_methods, "_owned", _own)
    monkeypatch.setattr(billing_accounts, "_owned", _own)


def _suspended_world(factories, monkeypatch, wallet, when, *, decline=False):  # noqa: F811
    from billing.services import store

    gateway = _Gateway(monkeypatch, decline=decline)
    payer, group, (acme,), invoice = _world(factories)
    wallet["customer_id"] = "cus_payer"
    wallet["methods"] = [_card("pm_card", customer="cus_payer"), _card("pm_new", customer="cus_payer")]
    wallet["default"] = "pm_card"
    store.add_card_to_group(group.id, "pm_new")
    _suspend(monkeypatch)
    _clock(monkeypatch, when)
    return gateway, payer, group, acme, invoice


def _account(payer, group_id):
    from billing.services import portal

    return next(a for a in portal.build_billing_accounts(payer.id)["accounts"] if a["id"] == str(group_id))


def test_the_account_says_it_owes_the_failed_month_before_the_next_billing_date(
    factories, monkeypatch, wallet, owned  # noqa: F811
):
    _g, payer, group, acme, _inv = _suspended_world(factories, monkeypatch, wallet, BEFORE_NEXT)

    account = _account(payer, group.id)

    assert account["past_due"] is True
    assert account["failed_bill"]["amount_minor"] == 28000
    assert [c["suspended"] for c in account["companies"]] == [True]


def test_after_the_next_billing_date_the_amount_due_adds_the_new_month(
    factories, monkeypatch, wallet, owned  # noqa: F811
):
    _g, payer, group, _acme, _inv = _suspended_world(factories, monkeypatch, wallet, AFTER_NEXT)

    assert _account(payer, group.id)["failed_bill"]["amount_minor"] == 56000


def test_a_new_default_card_charges_the_failed_invoice_and_brings_it_back(
    factories, monkeypatch, wallet, owned  # noqa: F811
):
    from billing.services import billing_accounts, store

    gateway, payer, group, acme, invoice = _suspended_world(factories, monkeypatch, wallet, BEFORE_NEXT)

    answer = billing_accounts.set_default_card(payer.id, str(group.id), "pm_new")

    assert answer["retry"]["status"] == "paid"
    assert gateway.retried == [("in_failed", "pm_new")]
    invoice.refresh_from_db()
    assert invoice.status == "paid"
    assert _phase(acme.id) == "active"
    assert store.billing_group(group.id).paid_through == NEXT


def test_after_the_next_billing_date_the_new_default_card_pays_the_month_and_a_new_one(
    factories, monkeypatch, wallet, owned  # noqa: F811
):
    from billing.services import billing_accounts, store

    gateway, payer, group, acme, invoice = _suspended_world(factories, monkeypatch, wallet, AFTER_NEXT)

    answer = billing_accounts.set_default_card(payer.id, str(group.id), "pm_new")

    assert answer["retry"]["status"] == "paid"
    (issued, kwargs), = gateway.issued
    assert issued.total == 56000 and kwargs["payment_method"] == "pm_new"
    assert _phase(acme.id) == "active"
    assert store.customer_mapping_for_user(payer.id).anchor_at == AFTER_NEXT
    invoice.refresh_from_db()
    assert invoice.status == "void"


def test_a_declined_new_card_leaves_the_company_suspended_and_the_amount_due(
    factories, monkeypatch, wallet, owned  # noqa: F811
):
    from billing.services import billing_accounts, store

    gateway, payer, group, acme, invoice = _suspended_world(
        factories, monkeypatch, wallet, BEFORE_NEXT, decline=True
    )

    answer = billing_accounts.set_default_card(payer.id, str(group.id), "pm_new")

    assert answer["retry"]["status"] == "failed"
    invoice.refresh_from_db()
    assert invoice.status == "open"
    assert _phase(acme.id) == "suspended"
    assert store.customer_mapping_for_user(payer.id).anchor_at == ANCHOR


def test_adding_a_card_while_suspended_makes_it_the_default_and_charges_it(
    factories, monkeypatch, wallet, owned  # noqa: F811
):
    """The current default still works - before 2026-12-21 the added card was only saved."""
    from billing.services import payment_methods

    gateway, payer, group, acme, _invoice = _suspended_world(factories, monkeypatch, wallet, BEFORE_NEXT)

    account = payment_methods._account_for_confirm(payer.id, "pm_new", str(group.id), None, None)

    assert account.stripe_payment_method_id == "pm_new"
    assert account.retry["status"] == "paid"
    assert gateway.retried == [("in_failed", "pm_new")]
    assert _phase(acme.id) == "active"


def test_a_failed_invoice_shared_by_two_suspended_companies_is_charged_whole_on_the_card(
    factories, monkeypatch, wallet, owned  # noqa: F811
):
    """The account's card pays the account's invoice: both companies on it come back (rule 3)."""
    from billing.services import billing_accounts, store

    gateway = _Gateway(monkeypatch)
    payer, group, (acme, beta), invoice = _world(
        factories, (("Acme", ("PETTY_CASH",)), ("Beta", ("PETTY_CASH",)))
    )
    wallet["customer_id"] = "cus_payer"
    wallet["methods"] = [_card("pm_card", customer="cus_payer"), _card("pm_new", customer="cus_payer")]
    wallet["default"] = "pm_card"
    store.add_card_to_group(group.id, "pm_new")
    _suspend(monkeypatch)
    _clock(monkeypatch, datetime(2027, 1, 20, tzinfo=UTC))

    answer = billing_accounts.set_default_card(payer.id, str(group.id), "pm_new")

    assert answer["retry"]["status"] == "paid"
    assert gateway.retried == [("in_failed", "pm_new")]
    assert (_phase(acme.id), _phase(beta.id)) == ("active", "active")
