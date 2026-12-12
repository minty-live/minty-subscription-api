"""Charge only what was used, then start again (the owner, 2026-12-12).

A paid module whose past-due window ran out was terminated and its failed renewal left OPEN for
good: "Due Immediately" in the portal for a month nobody got, the past-due days never charged,
and no way to start the module again. Now:

* at termination the failed renewal is VOIDED and each company's unpaid days - from the failed
  period's start to the termination, per module - are recorded as owed (``arrears.py``);
* reactivating charges ONE invoice: a) those unpaid days, b) the new period from now to the next
  billing date, both prorated; the anchor does not move (``reactivation.py``).

The figures are the owner's worked example: billing on the 15th, Petty Cash HKD 280, the renewal
of 15 Jan fails, the 15-day window ends 30 Jan, the customer comes back on 2 Feb.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

pytestmark = pytest.mark.django_db

ANCHOR = datetime(2026, 12, 15, tzinfo=UTC)
FAILED = datetime(2027, 1, 15, tzinfo=UTC)        # the failed period: 15 Jan - 15 Feb (31 days)
PERIOD_END = datetime(2027, 2, 15, tzinfo=UTC)
TERMINATED = datetime(2027, 1, 30, tzinfo=UTC)    # 15 Jan + the 15-day window
SWEEP = TERMINATED + timedelta(hours=1)
RESTART = datetime(2027, 2, 2, tzinfo=UTC)
CARD = "pm_card"


# --- the world ----------------------------------------------------------------------------------


class _Gateway:
    """The processor, as the engine meets it: voids, and the reactivation charge."""

    def __init__(self, monkeypatch, *, decline=False):
        from billing.services import billing_gateway, changes, checkout

        self.voided: list[str] = []
        self.issued: list = []
        self.decline = decline
        monkeypatch.setattr(billing_gateway, "void_invoice", self._void)
        monkeypatch.setattr(billing_gateway, "issue_invoice", self._issue)
        monkeypatch.setattr(changes, "_next_attempt", lambda cid, payer, base: (f"{base}-1", None))
        monkeypatch.setattr(checkout, "_resolve_customer_id", lambda uid: "cus_payer")
        monkeypatch.setattr(checkout, "_preview_card_display", lambda uid, eid=None: "Visa 4242")
        self.access: list = []
        monkeypatch.setattr(
            checkout, "_set_module_access", lambda eid, code, on: self.access.append((str(eid), code, on))
        )

    def _void(self, external_id):
        from billing.services import store

        self.voided.append(external_id)
        record = store.invoice_for_external_id(external_id)
        if record is not None:
            store.settle_invoice(record.id, status="void")
        return "voided"

    def _issue(self, customer_id, invoice, **kwargs):
        from minty_db.models import SubscriptionInvoice

        from billing.services.billing_gateway import BillingError

        external = f"in_new_{len(self.issued) + 1}"
        self.issued.append((invoice, kwargs))
        SubscriptionInvoice.objects.create(
            id=uuid.uuid4(), payer_user_id=kwargs["payer_user_id"],
            billing_group_id=kwargs["billing_group_id"], external_id=external,
            period_start=invoice.period.start, period_end=invoice.period.end,
            currency=invoice.currency.upper(), total=invoice.total,
            status="open" if self.decline else "paid", idempotency_key=kwargs["idempotency_key"],
        )
        if self.decline:
            raise BillingError("card_declined", invoice_id=external)
        return {"id": external, "status": "paid"}


def _clock(monkeypatch, when):
    from billing.services import clock

    monkeypatch.setattr(clock, "now", lambda: when)


def _world(factories, companies=(("Acme", ("PETTY_CASH",)),), *, phase="past_due"):
    """One payer, one card, the companies on it - each with its modules - and the failed renewal
    of 15 Jan covering them all."""
    from minty_db.models import SubscriptionInvoice, SubscriptionInvoiceLine, UserStripeCustomer

    from billing.services import store

    hkd = factories.seed_currency("HKD")
    factories.seed_plans()
    factories.seed_policy()
    factories.seed_modules()
    payer = factories.make_user("payer@arrears.test")
    UserStripeCustomer.objects.create(
        id=uuid.uuid4(), user_id=payer.id, stripe_customer_id="cus_payer",
        anchor_at=ANCHOR, currency="HKD",
    )
    group = store.create_billing_account(payer.id, CARD)
    store.set_group_paid_through(group.id, FAILED)

    entities = []
    lines = []
    for name, codes in companies:
        entity = factories.make_entity(payer, name=name, currency=hkd, modules=codes)
        store.nominate_group_for_entity(entity.id, payer.id, group.id, source="chosen")
        for code in codes:
            store.upsert_module_row(
                entity.id, code, payer.id, phase=phase,
                first_billed_at=ANCHOR,
            )
        plan = store.billing_plan_for_codes(codes)
        lines.append((entity, plan))
        entities.append(entity)

    invoice = SubscriptionInvoice.objects.create(
        id=uuid.uuid4(), payer_user_id=payer.id, billing_group_id=group.id,
        external_id="in_failed", period_start=FAILED, period_end=PERIOD_END, currency="HKD",
        total=sum(int(p.amount) for _e, p in lines), status="open",
        idempotency_key=f"renewal-{payer.id}-{FAILED:%Y%m%d}-{group.id}",
    )
    for entity, plan in lines:
        SubscriptionInvoiceLine.objects.create(
            id=uuid.uuid4(), invoice_id=invoice.id, entity_id=entity.id, entity_name=entity.name,
            product_name=plan.display_name, amount=plan.amount, kind="full",
            period_start=FAILED, period_end=PERIOD_END, unit_amount=plan.amount,
        )
    return payer, group, entities, invoice


def _terminate(monkeypatch):
    """The access sweep after the window: terminates the past-due rows, writes the renewal off."""
    from billing.services.access_sweep import sweep_expired_module_access

    _clock(monkeypatch, SWEEP)
    return sweep_expired_module_access()


def _owed(entity_id=None):
    from minty_db.models import SubscriptionArrears

    rows = SubscriptionArrears.objects.all()
    if entity_id is not None:
        rows = rows.filter(entity_id=entity_id)
    return {(str(r.entity_id), r.function_code): (r.amount, r.state) for r in rows}


def _phase(entity_id, code):
    from billing.services import store

    return store.module_row(entity_id, code).phase


# --- at termination -----------------------------------------------------------------------------


def test_paying_during_the_window_charges_the_renewal_in_full_and_records_nothing(factories, monkeypatch):
    """The renewal paid on day 10 of the window: nothing is voided and nothing is owed."""
    from billing.services import arrears, store

    gateway = _Gateway(monkeypatch)
    payer, group, (acme,), invoice = _world(factories)
    store.settle_invoice(invoice.id, status="paid")

    arrears.write_off_abandoned(SWEEP, payer_user_id=payer.id)

    invoice.refresh_from_db()
    assert invoice.status == "paid" and invoice.total == 28000
    assert gateway.voided == [] and _owed() == {}


def test_termination_voids_the_failed_renewal_and_records_the_days_used(factories, monkeypatch):
    """15 Jan - 30 Jan of a 31-day period: 280 x 15/31 = 135.48 owed; the renewal is void, so the
    portal no longer shows it as due and offers no Retry."""
    from billing.services import portal

    gateway = _Gateway(monkeypatch)
    payer, group, (acme,), invoice = _world(factories)

    _terminate(monkeypatch)

    assert _phase(acme.id, "PETTY_CASH") == "cancelled"
    invoice.refresh_from_db()
    assert invoice.status == "void" and gateway.voided == ["in_failed"]
    assert _owed() == {(str(acme.id), "PETTY_CASH"): (13548, "owed")}
    assert portal.failed_bills_by_account(payer.id, [str(group.id)]) == {}
    assert str(invoice.id) not in portal.retryable_invoice_ids(payer.id)


def test_the_debt_is_recorded_once_however_often_the_sweep_runs(factories, monkeypatch):
    from billing.services import arrears

    _Gateway(monkeypatch)
    payer, _group, (acme,), invoice = _world(factories)
    _terminate(monkeypatch)
    # Even with the invoice somehow still open, a second pass adds no second row.
    invoice.status = "open"
    invoice.save(update_fields=["status"])

    _terminate(monkeypatch)
    arrears.write_off_abandoned(SWEEP + timedelta(days=1), payer_user_id=payer.id)

    assert _owed() == {(str(acme.id), "PETTY_CASH"): (13548, "owed")}


def test_a_bundle_splits_by_the_marginal_rule_and_adds_up_to_the_line(factories, monkeypatch):
    """400 x 15/31 = 193.55 for the company: Payment Request (sorting first) its 280 share,
    Petty Cash the rest, so restarting both charges exactly 193.55."""
    _Gateway(monkeypatch)
    _payer, _group, (acme,), _invoice = _world(
        factories, (("Acme", ("PETTY_CASH", "PAYMENT_REQUEST")),)
    )

    _terminate(monkeypatch)

    owed = _owed()
    assert owed == {
        (str(acme.id), "PAYMENT_REQUEST"): (13549, "owed"),
        (str(acme.id), "PETTY_CASH"): (5806, "owed"),
    }
    assert sum(amount for amount, _s in owed.values()) == 19355


def test_a_company_still_past_due_holds_the_shared_invoice_open(factories, monkeypatch):
    """Two companies on one failed invoice: it is voided only once both are terminated."""
    from billing.services import arrears

    gateway = _Gateway(monkeypatch)
    payer, _group, (acme, beta), invoice = _world(
        factories, (("Acme", ("PETTY_CASH",)), ("Beta", ("PETTY_CASH",)))
    )
    from billing.services import store

    store.upsert_module_row(acme.id, "PETTY_CASH", payer.id, phase="cancelled")

    arrears.write_off_abandoned(SWEEP, payer_user_id=payer.id)
    assert gateway.voided == [] and _owed() == {}

    store.upsert_module_row(beta.id, "PETTY_CASH", payer.id, phase="cancelled")
    arrears.write_off_abandoned(SWEEP, payer_user_id=payer.id)

    invoice.refresh_from_db()
    assert invoice.status == "void"
    assert _owed() == {
        (str(acme.id), "PETTY_CASH"): (13548, "owed"),
        (str(beta.id), "PETTY_CASH"): (13548, "owed"),
    }


def test_the_dry_run_plans_without_writing(factories, monkeypatch):
    from billing.services import arrears

    gateway = _Gateway(monkeypatch)
    payer, _group, (acme,), invoice = _world(factories, phase="cancelled")

    plans = arrears.write_off_abandoned(SWEEP, payer_user_id=payer.id, apply=False)

    assert [(s.entity_id, s.code, s.amount) for p in plans for s in p.shares] == [
        (str(acme.id), "PETTY_CASH", 13548)
    ]
    invoice.refresh_from_db()
    assert invoice.status == "open" and gateway.voided == [] and _owed() == {}


def test_a_module_cancelled_during_the_window_owes_its_share_and_its_extension(factories, monkeypatch):
    """Payment Request cancelled while past due (riding out its extension): the renewal is still
    written off at the window's end - its share of the line and its extension line are owed."""
    from minty_db.models import SubscriptionInvoiceLine

    from billing.services import arrears, store

    gateway = _Gateway(monkeypatch)
    payer, _group, (acme,), invoice = _world(factories, (("Acme", ("PETTY_CASH", "PAYMENT_REQUEST")),))
    store.upsert_module_row(acme.id, "PETTY_CASH", payer.id, phase="cancelled")
    store.upsert_module_row(acme.id, "PAYMENT_REQUEST", payer.id, phase="scheduled_cancel")
    SubscriptionInvoiceLine.objects.create(
        id=uuid.uuid4(), invoice_id=invoice.id, entity_id=acme.id, entity_name="Acme",
        product_name="Payment Request (access after cancellation)", amount=1867, kind="full",
        period_start=FAILED, period_end=FAILED + timedelta(days=2), unit_amount=28000,
    )

    arrears.write_off_abandoned(SWEEP, payer_user_id=payer.id)

    assert gateway.voided == ["in_failed"]
    from minty_db.models import SubscriptionArrears

    rows = sorted(
        (r.function_code, r.amount) for r in SubscriptionArrears.objects.filter(entity_id=acme.id)
    )
    # The extension is its own row per (invoice, company, module) - so it is ADDED to the
    # module's share, never a second row.
    assert rows == [("PAYMENT_REQUEST", 13549 + 1867), ("PETTY_CASH", 5806)]


# --- reactivating -------------------------------------------------------------------------------


def _reactivate(acme, payer, codes=("PETTY_CASH",), *, confirmed=True):
    from billing.services import reactivation

    return reactivation.reactivate(acme, payer, list(codes), confirmed=confirmed)


def test_terminated_then_restarted_charges_unpaid_days_and_the_new_period(factories, monkeypatch):
    """2 Feb: a) 15 Jan - 30 Jan 135.48 + b) 2 Feb - 15 Feb 117.42 = 252.90, one invoice. The
    3 days the module was terminated are not charged; the anchor stays, paid to 15 Feb."""
    from minty_db.models import EntityBillingConsent, SubscriptionAuditLog

    from billing.services import store

    gateway = _Gateway(monkeypatch)
    payer, group, (acme,), invoice = _world(factories)
    _terminate(monkeypatch)
    _clock(monkeypatch, RESTART)

    charged = _reactivate(acme, payer)

    (issued, kwargs), = gateway.issued
    assert [(ln.kind, ln.amount) for ln in issued.lines] == [("arrears", 13548), ("remaining", 11742)]
    assert issued.total == 25290 and charged["total"] == 25290
    assert [line["kind"] for line in charged["lines"]] == ["unpaid_days", "new_period"]
    assert issued.lines[0].period_start == FAILED and issued.lines[0].period_end == TERMINATED
    assert issued.lines[1].period_start == RESTART and issued.lines[1].period_end == PERIOD_END
    assert kwargs["payment_method"] == CARD and kwargs["billing_group_id"] == group.id

    assert _phase(acme.id, "PETTY_CASH") == "active"
    assert _owed() == {(str(acme.id), "PETTY_CASH"): (13548, "settled")}
    assert store.billing_group(group.id).paid_through == PERIOD_END
    assert store.customer_mapping_for_user(payer.id).anchor_at == ANCHOR
    invoice.refresh_from_db()
    assert invoice.status == "void"
    consent = EntityBillingConsent.objects.filter(entity_id=acme.id, function_code="PETTY_CASH")
    assert [c.action for c in consent] == ["activate"]
    assert SubscriptionAuditLog.objects.filter(
        entity_id=acme.id, action="reactivate", phase_before="cancelled", phase_after="active"
    ).count() == 1
    assert (str(acme.id), "PETTY_CASH", True) in gateway.access


def test_a_bundle_restarted_whole_charges_the_bundle_both_ways(factories, monkeypatch):
    """400: a) 193.55 + b) 167.74 = 361.29."""
    gateway = _Gateway(monkeypatch)
    payer, _group, (acme,), _invoice = _world(
        factories, (("Acme", ("PETTY_CASH", "PAYMENT_REQUEST")),)
    )
    _terminate(monkeypatch)
    _clock(monkeypatch, RESTART)

    _reactivate(acme, payer, ("PETTY_CASH", "PAYMENT_REQUEST"))

    (issued, _kw), = gateway.issued
    assert [(ln.kind, ln.product_name, ln.amount) for ln in issued.lines] == [
        ("arrears", "Super Minty", 19355), ("remaining", "Super Minty", 16774),
    ]
    assert issued.total == 36129


def test_a_restart_after_the_next_billing_date_prices_the_new_period_it_falls_in(factories, monkeypatch):
    """20 Feb: a) unchanged 135.48; b) 20 Feb - 15 Mar of the 28-day period, 280 x 23/28 = 230.00;
    365.48, paid to 15 Mar."""
    from billing.services import store

    gateway = _Gateway(monkeypatch)
    payer, group, (acme,), _invoice = _world(factories)
    _terminate(monkeypatch)
    _clock(monkeypatch, datetime(2027, 2, 20, tzinfo=UTC))

    _reactivate(acme, payer)

    (issued, _kw), = gateway.issued
    assert [ln.amount for ln in issued.lines] == [13548, 23000]
    assert issued.total == 36548
    assert store.billing_group(group.id).paid_through == datetime(2027, 3, 15, tzinfo=UTC)


def test_one_of_two_companies_restarting_pays_only_its_own_share(factories, monkeypatch):
    gateway = _Gateway(monkeypatch)
    payer, _group, (acme, beta), _invoice = _world(
        factories, (("Acme", ("PETTY_CASH",)), ("Beta", ("PETTY_CASH",)))
    )
    _terminate(monkeypatch)
    _clock(monkeypatch, RESTART)

    _reactivate(acme, payer)

    (issued, _kw), = gateway.issued
    assert {ln.entity_id for ln in issued.lines} == {str(acme.id)}
    assert [ln.amount for ln in issued.lines] == [13548, 11742]
    assert _owed(beta.id) == {(str(beta.id), "PETTY_CASH"): (13548, "owed")}
    assert _phase(beta.id, "PETTY_CASH") == "cancelled"


def test_a_declined_restart_restores_nothing_and_owes_nothing_twice(factories, monkeypatch):
    from minty_db.models import EntityBillingConsent

    from billing.services import checkout

    gateway = _Gateway(monkeypatch, decline=True)
    payer, _group, (acme,), _invoice = _world(factories)
    _terminate(monkeypatch)
    _clock(monkeypatch, RESTART)

    with pytest.raises(checkout.CheckoutError) as refused:
        _reactivate(acme, payer)

    assert refused.value.status == 402
    assert _phase(acme.id, "PETTY_CASH") == "cancelled"
    assert _owed() == {(str(acme.id), "PETTY_CASH"): (13548, "owed")}
    assert not EntityBillingConsent.objects.filter(entity_id=acme.id, function_code="PETTY_CASH").exists()
    assert gateway.voided == ["in_failed", "in_new_1"]   # the attempt's invoice withdrawn too
    assert gateway.access == []


def test_restarting_one_module_of_a_bundle_charges_its_marginal_share(factories, monkeypatch):
    """Petty Cash alone, back beside nothing: its own unpaid share (58.06) and a full single
    price for the new period (280 x 13/31 = 117.42)."""
    gateway = _Gateway(monkeypatch)
    payer, _group, (acme,), _invoice = _world(
        factories, (("Acme", ("PETTY_CASH", "PAYMENT_REQUEST")),)
    )
    _terminate(monkeypatch)
    _clock(monkeypatch, RESTART)

    _reactivate(acme, payer, ("PETTY_CASH",))

    (issued, _kw), = gateway.issued
    assert [(ln.kind, ln.amount) for ln in issued.lines] == [("arrears", 5806), ("remaining", 11742)]
    assert _owed() == {
        (str(acme.id), "PAYMENT_REQUEST"): (13549, "owed"),
        (str(acme.id), "PETTY_CASH"): (5806, "settled"),
    }


def test_a_plain_cancellation_restarts_with_the_new_period_only(factories, monkeypatch):
    """A module its customer cancelled owes nothing: one line, the new period."""
    from billing.services import store

    gateway = _Gateway(monkeypatch)
    payer, _group, (acme,), invoice = _world(factories, phase="cancelled")
    store.settle_invoice(invoice.id, status="paid")
    _clock(monkeypatch, RESTART)

    _reactivate(acme, payer)

    (issued, _kw), = gateway.issued
    assert [(ln.kind, ln.amount) for ln in issued.lines] == [("remaining", 11742)]


def test_an_unconfirmed_restart_answers_with_the_quote_first(factories, monkeypatch):
    from billing.services import checkout

    gateway = _Gateway(monkeypatch)
    payer, _group, (acme,), _invoice = _world(factories)
    _terminate(monkeypatch)
    _clock(monkeypatch, RESTART)

    with pytest.raises(checkout.ConfirmationNeeded) as asked:
        _reactivate(acme, payer, confirmed=False)

    quote = asked.value.quote
    assert [(ln["kind"], ln["amount"]) for ln in quote["lines"]] == [
        ("unpaid_days", 13548), ("new_period", 11742),
    ]
    assert quote["total"] == 25290 and quote["total_formatted"] == "252.90"
    assert quote["next_billing_date"] == PERIOD_END.isoformat()
    assert gateway.issued == [] and _phase(acme.id, "PETTY_CASH") == "cancelled"


def test_the_quote_includes_a_renewal_the_sweep_has_not_written_off_yet(factories, monkeypatch):
    """A read: priced as it will be, nothing written."""
    from billing.services import reactivation

    gateway = _Gateway(monkeypatch)
    payer, _group, (acme,), invoice = _world(factories, phase="cancelled")
    _clock(monkeypatch, RESTART)

    quote = reactivation.quote(acme, payer, ["PETTY_CASH"])

    assert [ln["amount"] for ln in quote["lines"]] == [13548, 11742]
    invoice.refresh_from_db()
    assert invoice.status == "open" and gateway.voided == [] and _owed() == {}


def test_only_an_ended_paid_module_can_be_reactivated(factories, monkeypatch):
    from billing.services import checkout, store

    _Gateway(monkeypatch)
    payer, _group, (acme,), _invoice = _world(factories, phase="active")
    _clock(monkeypatch, RESTART)

    with pytest.raises(checkout.CheckoutError) as refused:
        _reactivate(acme, payer)
    assert refused.value.status == 422

    store.upsert_module_row(acme.id, "PETTY_CASH", payer.id, phase="cancelled", first_billed_at=None)
    from minty_db.models import EntityModuleSubscription

    EntityModuleSubscription.objects.filter(entity_id=acme.id).update(first_billed_at=None)
    with pytest.raises(checkout.CheckoutError) as trial:
        _reactivate(acme, payer)
    assert trial.value.status == 422


def test_a_company_with_no_card_is_refused_not_billed_elsewhere(factories, monkeypatch):
    from billing.services import checkout

    gateway = _Gateway(monkeypatch)
    payer, group, (acme,), _invoice = _world(factories)
    _terminate(monkeypatch)
    # No payment method nominated for the company (the card column itself is NOT NULL).
    from billing.services import store

    monkeypatch.setattr(store, "billing_group_for_entity", lambda eid, payer=None: None)
    _clock(monkeypatch, RESTART)

    with pytest.raises(checkout.CheckoutError) as refused:
        _reactivate(acme, payer)

    assert refused.value.status == 402 and gateway.issued == []
    assert refused.value.message.startswith("Choose a card")
